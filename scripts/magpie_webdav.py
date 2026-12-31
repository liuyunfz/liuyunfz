"""Read Magpie's native encrypted SharedDay files from a usage-only DAV root."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import lru_cache
import gzip
import hashlib
from http.client import HTTPException
import io
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, build_opener
from xml.etree import ElementTree

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .activity import DISPLAY_TIMEZONE, build_cards, write_cards_atomically
from .magpie_snapshot import NoRedirect, SnapshotError, _unique, check_https, parse, public_model

USAGE = re.compile(r"([a-f0-9]{8,64})-([0-9]{4}-[0-9]{2}-[0-9]{2})\.magpie-usage")
MAX_FILE = 16 * 1024 * 1024
MAX_DAY = 64 * 1024 * 1024
# Include temporary DAV locks and gateway errors returned by reverse proxies.
RETRYABLE_HTTP = {408, 423, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
# Only the scheduler may defer this specific failure to a later job.
LISTING_FORBIDDEN_EXIT = 43


class ListingForbidden(SnapshotError):
    """PROPFIND was denied before any files were downloaded."""

    def __init__(self, headers):
        super().__init__("listing (HTTP 403)")
        # Useful for correlating proxy and DAV logs. Never log raw header values.
        mime = (headers or {}).get("Content-Type", "").split(";", 1)[0].strip().lower()
        self.response_kind = {"text/html": "HTML", "application/xml": "XML",
                              "text/xml": "XML", "application/json": "JSON"}.get(mime, "other")


def filenames(xml, root, today):
    if b"<!DOCTYPE" in xml or b"\0" in xml:
        raise SnapshotError("listing XML validation")
    try:
        listing = ElementTree.fromstring(xml)
    except (ElementTree.ParseError, ValueError, LookupError):
        raise SnapshotError("listing XML validation") from None
    directory = urlsplit(root).path
    names = set()
    for href in listing.findall("{DAV:}response/{DAV:}href"):
        if not href.text:
            raise SnapshotError("listing path validation")
        try:
            path = urlsplit(href.text).path
        except ValueError:
            raise SnapshotError("listing path validation") from None
        name = unquote(path.rsplit("/", 1)[-1])
        if not name.endswith(".magpie-usage"):
            continue
        match = USAGE.fullmatch(name)
        if not match or path.rpartition("/")[0] + "/" != directory:
            raise SnapshotError("listing path validation")
        # File dates are local to each computer. Bucket the actual instants later.
        try:
            file_date = date.fromisoformat(match[2])
        except ValueError:
            raise SnapshotError("listing date validation") from None
        if -1 <= (today - file_date).days <= 91:
            names.add(name)
    if not 0 < len(names) <= 4096:
        raise SnapshotError("coverage")
    return sorted(names)


class Reader:
    def __init__(self, root, user, password, passphrase):
        check_https(root)
        if (not root.endswith("/") or not user or not password or not passphrase
                or ":" in user or re.search(r"[\x00-\x1f\x7f]", user + password)):
            raise SnapshotError("configuration")
        self.root = root
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

        @lru_cache(maxsize=32)
        def cipher(salt, iterations):
            return AESGCM(hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, iterations, 32))

        self.cipher = cipher

    def request(self, name=""):
        if name and not USAGE.fullmatch(name):
            raise SnapshotError("filename")
        headers = {"Authorization": self.auth, "User-Agent": "magpie-activity-card/1.0",
                   "Cache-Control": "no-cache", "Accept": "*/*"}
        if not name:
            headers["Depth"] = "1"
        req = Request(self.root + name, headers=headers, method="GET" if name else "PROPFIND")
        client = build_opener(NoRedirect())
        stage = "download" if name else "listing"
        # Allow the collection time to recover without slowing every file retry.
        delays = (2, 4) if name else (10, 30)
        for attempt in range(len(delays) + 1):
            try:
                with client.open(req, timeout=25) as response:
                    if response.status != (200 if name else 207):
                        raise SnapshotError(f"{stage} (unexpected HTTP {response.status})")
                    raw = response.read(MAX_FILE + 1)
                    if not 0 < len(raw) <= MAX_FILE:
                        raise SnapshotError(f"{stage} size validation")
                    return raw
            except HTTPError as exc:
                exc.close()
                if not name and exc.code == 403:
                    raise ListingForbidden(exc.headers) from None
                # Never include the exception text, URL, response body or filename.
                reason = f"{stage} (HTTP {exc.code})"
                if exc.code not in RETRYABLE_HTTP:
                    raise SnapshotError(reason) from None
            except (URLError, HTTPException, TimeoutError, ConnectionError):
                reason = f"{stage} (network)"
            if attempt == len(delays):
                raise SnapshotError(reason)
            if not name:
                print(f"::warning::Magpie {reason} failed. Retrying in {delays[attempt]} seconds.")
            time.sleep(delays[attempt])

    def unpack(self, name, raw):
        # Magpie backup.OpenData v1, including its authenticated envelope header.
        env = json.loads(raw, object_pairs_hook=_unique)
        rounds = env["iterations"]
        if (env["format"] != "magpie-data" or env["version"] != 1 or env["kdf"] != "pbkdf2-sha256"
                or type(rounds) is not int or not 100_000 <= rounds <= 10_000_000):
            raise SnapshotError("format")
        salt, nonce, data = (base64.b64decode(env[k], validate=True) for k in ("salt", "nonce", "data"))
        if not 16 <= len(salt) <= 64 or len(nonce) != 12:
            raise SnapshotError("format")
        header = f"magpie-data/1/pbkdf2-sha256/{rounds}/{salt.hex()}".encode()
        compressed = self.cipher(salt, rounds).decrypt(nonce, data, header)
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
            plain = stream.read(MAX_DAY + 1)
        if len(plain) > MAX_DAY:
            raise SnapshotError("size")
        day = json.loads(plain, object_pairs_hook=_unique)
        if (day["computer"], day["day"]) != USAGE.fullmatch(name).groups():
            raise SnapshotError("identity")
        return day

    def days(self, today):
        names = filenames(self.request(), self.root, today)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for i in range(0, len(names), 4):
                batch = names[i:i+4]
                for name, raw in zip(batch, pool.map(self.request, batch)):
                    yield self.unpack(name, raw)


def usage(row):
    status = row.get("status", 0)
    canceled = status == 499 and (row.get("err_type") == "agent_canceled"
                                  or row.get("err") == "the agent canceled the request")
    if (row.get("via") or row.get("rejected") or row.get("handed_on")
            or (status >= 400 and not row.get("provider"))
            or ((status >= 400 or row.get("err")) and not canceled)):
        return 0
    if (row.get("callerKeyId") or row.get("callerKeyName")
            or row.get("source", "") not in ("", "log", "reported")):
        raise SnapshotError("scope")
    counts = [row[k] for k in ("in", "out", "cache_read", "cache_write")]
    if any(type(n) is not int or n < 0 for n in counts):
        raise SnapshotError("counters")
    return sum(counts)


def collect(files, now):
    now = now.astimezone(DISPLAY_TIMEZONE)
    today = now.date()
    days = {(today - timedelta(days=i)).isoformat(): {"calls": 0, "tokens": 0}
            for i in range(90, 0, -1)}
    models, reported, served = {}, {}, set()

    def count(day, model, tokens):
        buckets = [days[day.isoformat()]]
        if (today - day).days <= 30:
            buckets.append(models.setdefault(model, {"calls": 0, "tokens": 0}))
        for bucket in buckets:
            bucket["calls"] += 1
            bucket["tokens"] += tokens

    for file in files:
        served.update(file.get("served") or [])
        for row in file["calls"] or []:
            stamp = datetime.fromisoformat(row["t"])
            if stamp.tzinfo is None:
                raise SnapshotError("timestamp")
            day = stamp.astimezone(DISPLAY_TIMEZONE).date()
            if day.isoformat() not in days:
                continue
            tokens = usage(row)
            if not tokens:
                continue
            model = public_model(row.get("served") or row["model"])
            # A plugin can report the same account listing on several computers.
            # Ordinary local calls remain independent even at the same instant.
            rid = row.get("rid")
            if row.get("source") == "reported" and rid:
                rank = (-(row.get("cost") or 0), -tokens, file["computer"])
                if rid not in reported or rank < reported[rid][0]:
                    reported[rid] = (rank, day, model, tokens)
            else:
                count(day, model, tokens)
    for rid, (_, day, model, tokens) in reported.items():
        if rid not in served:
            count(day, model, tokens)

    result = dict(schema_version=2, timezone="Asia/Shanghai", generated_at=now.isoformat(timespec="seconds"),
                  through=(today - timedelta(days=1)).isoformat(),
                  days=[dict(date=k, **v) for k, v in days.items()], models_30d=models)
    return parse(result, now)


def main():
    try:
        reader = Reader(*(os.environ["MAGPIE_" + name] for name in
                          ("DAV_URL", "DAV_USER", "DAV_PASSWORD", "SYNC_PASSPHRASE")))
        now = datetime.now(DISPLAY_TIMEZONE)
        snapshot = collect(reader.days(now.date()), now)
        write_cards_atomically(build_cards(snapshot, generated_at=now), Path(os.environ["OUTPUT_DIR"]))
    except ListingForbidden as exc:
        print(f"::warning::Magpie {exc} failed ({exc.response_kind} response). "
              "Check proxy and DAV access logs for PROPFIND at this UTC time.")
        return LISTING_FORBIDDEN_EXIT
    except Exception as exc:
        # Never log a URL, DAV response, device identifier, or decrypted input.
        reason = str(exc) if isinstance(exc, SnapshotError) else "decryption or processing"
        print(f"::error::Magpie {reason} failed. The published cards were left unchanged.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
