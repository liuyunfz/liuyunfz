"""Render a verified aggregate from a local file or a read-only HTTPS endpoint."""

import argparse
import base64
from datetime import datetime
from http.client import HTTPException
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .activity import DISPLAY_TIMEZONE, build_cards, write_cards_atomically
from .magpie_snapshot import LIMIT, NoRedirect, SnapshotError, check_https, decode, parse


def fetch(url, token, user="", *, opener=None):
    check_https(url)
    if not token or re.search(r"[\x00-\x1f\x7f]", token + user) or ":" in user:
        raise SnapshotError("configuration")
    if user:
        auth = "Basic " + base64.b64encode((user + ":" + token).encode()).decode()
    else:
        if not re.fullmatch(r"[A-Za-z0-9._~-]{24,256}", token):
            raise SnapshotError("configuration")
        auth = "Bearer " + token
    client = opener or build_opener(NoRedirect())
    req = Request(url, headers={"Authorization": auth, "Cache-Control": "no-cache",
                                "Accept": "application/json, application/octet-stream",
                                "User-Agent": "magpie-activity-card/1.0"})
    for attempt in range(3):
        try:
            with client.open(req, timeout=25) as response:
                if response.status != 200:
                    raise SnapshotError("response")
                if response.headers.get_content_type() not in (
                        "application/json", "application/octet-stream"):
                    raise SnapshotError("content_type")
                return response.read(LIMIT + 1)
        except HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504):
                # Static labels only. Do not emit arbitrary server text or headers.
                category = {401: "authentication", 403: "forbidden", 404: "missing",
                            405: "method", 451: "unavailable"}.get(exc.code, "response")
                if 300 <= exc.code < 400:
                    category = "redirect"
                raise SnapshotError(category) from None
        except (URLError, HTTPException, TimeoutError, ConnectionError):
            pass
        if attempt < 2:
            time.sleep(2 ** (attempt + 1))
    raise SnapshotError("network")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.input:
            with args.input.open("rb") as f:
                raw = f.read(LIMIT + 1)
        else:
            raw = fetch(os.getenv("MAGPIE_USAGE_URL", ""), os.getenv("MAGPIE_USAGE_TOKEN", ""),
                        os.getenv("MAGPIE_USAGE_USER", ""))
        now = datetime.now(DISPLAY_TIMEZONE)
        snapshot = parse(decode(raw), now)
        write_cards_atomically(build_cards(snapshot, generated_at=now), args.output_dir)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, SnapshotError) else "generation"
        print("magpie:", reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
