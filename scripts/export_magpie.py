"""Mac-only exporter. No raw CSV, account data or arbitrary model labels leave the process."""

import argparse
import base64
import csv
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from .activity import DISPLAY_TIMEZONE
from .magpie_snapshot import LIMIT, NoRedirect, SnapshotError, check_https, decode, parse

MAGPIE = "/Applications/magpie.app/Contents/MacOS/magpie"
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
FLAGS = ("error", "rejected", "handed_on")
REQUIRED = {*TOKENS, *FLAGS, "time", "served_model", "model", "source", "caller_key_id", "caller_key_name"}
PATTERNS = (
    r"gpt-\d+(?:\.\d+)?-(astra|sol|terra|luna)",
    r"gemini-\d+(?:\.\d+)?-(carbon|neon|argon)",
    r"claude-(opus|sonnet)(?:-\d+)*(?:-low|-medium|-high|-max)?",
)


def family_of(name):
    for pattern in PATTERNS:
        match = re.fullmatch(pattern, name.lower())
        if match:
            return match[1]
    if re.fullmatch(r"deepseek-v\d+(?:\.\d+)?-flash", name.lower()):
        return "deepseek-flash"
    return "other"


def collect(stream, now):
    now = now.astimezone(DISPLAY_TIMEZONE)
    today = now.date()
    days = {(today - timedelta(days=n)).isoformat(): {"calls": 0, "tokens": 0}
            for n in range(120, 0, -1)}
    families = {}
    reader = csv.DictReader(stream, strict=True)
    columns = reader.fieldnames or []
    if len(set(columns)) != len(columns) or not REQUIRED.issubset(columns):
        raise SnapshotError("csv")
    for row in reader:
        if None in row or None in row.values() or any(row[f] not in ("true", "false") for f in FLAGS):
            raise SnapshotError("csv")
        stamp = datetime.fromisoformat(row["time"])
        if stamp.tzinfo is None:
            raise SnapshotError("csv")
        day = stamp.astimezone(DISPLAY_TIMEZONE).date()
        age = (today - day).days
        if not 1 <= age <= 120 or any(row[f] == "true" for f in FLAGS):
            continue
        # This is a personal installation. Fail closed if named gateway clients appear.
        if row["caller_key_id"] or row["caller_key_name"] or row["source"] not in ("", "log"):
            raise SnapshotError("scope")
        if any(not re.fullmatch("[0-9]{1,16}", row[k]) for k in TOKENS):
            raise SnapshotError("csv")
        total = sum(int(row[k]) for k in TOKENS)
        if not total:
            continue
        buckets = [days[day.isoformat()]]
        if age <= 30:
            family = family_of(row["served_model"] or row["model"])
            buckets.append(families.setdefault(family, {"calls": 0, "tokens": 0}))
        for bucket in buckets:
            bucket["calls"] += 1
            bucket["tokens"] += total
    history = [dict(date=k, **v) for k, v in days.items()]
    data = dict(schema_version=1, timezone="Asia/Shanghai", generated_at=now.isoformat(timespec="seconds"),
                through=history[-1]["date"], days=history[-90:], families_30d=families)
    parse(data, now)
    return data, history


def capture(now):
    with subprocess.Popen([MAGPIE, "usage", "--csv", "--days", "121"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as process:
        try:
            result = collect(process.stdout, now)
            if process.wait() != 0:
                raise SnapshotError("magpie")
            return result
        except BaseException:
            process.kill()
            raise


def encode(obj):
    return (json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n").encode()


def save(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(raw)
    os.replace(tmp.name, path)


def guard_history(previous, history):
    # Shared ledgers can expire day 90 because today counts toward retention.
    # Reuse a verified day at that boundary. Newer losses need investigation.
    if type(previous) is not list or len(previous) != 120:
        raise SnapshotError("history")
    last = datetime.fromisoformat(previous[-1]["date"]).date()
    for i, d in enumerate(previous):
        if (set(d) != {"date", "calls", "tokens"}
                or d["date"] != (last - timedelta(days=119-i)).isoformat()
                or any(type(d[k]) is not int or d[k] < 0 for k in ("calls", "tokens"))):
            raise SnapshotError("history")
    if previous[-1]["date"] > history[-1]["date"]:
        raise SnapshotError("history")
    old = {d["date"]: d for d in previous}
    for i, day in enumerate(history):
        prior = old.get(day["date"])
        if prior and any(day[k] < prior[k] for k in ("calls", "tokens")):
            if i <= 30 and all(day[k] <= prior[k] for k in ("calls", "tokens")):
                history[i] = prior
            else:
                raise SnapshotError("history")


class WebDAV:
    def __init__(self, config):
        self.root = config["url"].rstrip("/") + "/"
        check_https(self.root)
        if not config["user"] or not config["password"] or ":" in config["user"]:
            raise SnapshotError("configuration")
        pair = (config["user"] + ":" + config["password"]).encode()
        self.auth = "Basic " + base64.b64encode(pair).decode()
        self.client = build_opener(NoRedirect())

    def request(self, method, name, data=None, **headers):
        headers.update({"Authorization": self.auth, "Cache-Control": "no-cache"})
        req = Request(self.root + name, method=method, data=data, headers=headers)
        with self.client.open(req, timeout=25) as reply:
            if reply.status not in (200, 201, 204):
                raise SnapshotError("webdav")
            return reply.read(LIMIT + 1)

    def read(self, name):
        try:
            return self.request("GET", name)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            return None

    def replace(self, name, raw):
        tmp = name + "." + secrets.token_hex(12) + ".tmp"
        self.request("PUT", tmp, raw, **{"Content-Type": "application/json"})
        try:
            if self.read(tmp) != raw:
                raise SnapshotError("verify")
            self.request("MOVE", tmp, Destination=self.root + name, Overwrite="T")
        except Exception:
            self.request("DELETE", tmp)
            raise
        if self.read(name) != raw:
            raise SnapshotError("verify")


def export(directory, dav=None):
    now = datetime.now(DISPLAY_TIMEZONE)
    data, history = capture(now)
    archive = directory / "history.json"
    if archive.exists():
        guard_history(decode(archive.read_bytes()), history)
    if dav:
        history_name = "github-profile-history/history.json"
        old = dav.read(history_name)
        if old is not None:
            guard_history(decode(old), history)
    data["days"] = history[-90:]
    parse(data, now)
    raw = encode(data)
    if dav:
        if old != encode(history):
            dav.replace(history_name, encode(history))
        name = "github-profile/ai-usage.json"
        old = dav.read(name)
        # Preserve the first successful generation timestamp on identical reruns.
        if old is not None and dict(decode(old), generated_at=data["generated_at"]) == data:
            parse(decode(old), now)
            raw = old
        else:
            dav.replace(name, raw)
    save(archive, encode(history))
    save(directory / "ai-usage.json", raw)


def _timeout(*_):
    raise SnapshotError("timeout")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--webdav-config", type=Path)
    parser.add_argument("--pinned-root", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    now = datetime.now(DISPLAY_TIMEZONE).isoformat(timespec="seconds")
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(300)
    try:
        dav = WebDAV(json.loads(args.webdav_config.read_bytes())) if args.webdav_config else None
        if args.pinned_root and (not dav or dav.root != args.pinned_root.read_text().strip()):
            raise SnapshotError("configuration")
        export(args.output_dir, dav)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, SnapshotError) else "export"
        print(now, "magpie:", reason, file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    print(now, "magpie: verified upload" if dav else "magpie: local snapshot")
    return 0


if __name__ == "__main__":
    sys.exit(main())
