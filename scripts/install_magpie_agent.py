"""Install a per-user launchd job from a reviewed copy, independent of git checkouts."""

import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

from .magpie_snapshot import check_https

LABEL = "cn.6yfz.github-profile.magpie"
HOME = Path.home()
ROOT = HOME / "Library/Application Support/github-readme-build"
PLIST = HOME / "Library/LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--webdav-config", type=Path, default=HOME / ".config/magpie/sync.json")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.uninstall:
        subprocess.run(["launchctl", "bootout", DOMAIN + "/" + LABEL], check=False)
        PLIST.unlink(missing_ok=True)
        return
    config = args.webdav_config.resolve()
    url = json.loads(config.read_bytes())["url"].rstrip("/") + "/"
    check_https(url)
    (ROOT / "scripts").mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(exist_ok=True)
    for name in ("__init__.py", "activity.py", "magpie_snapshot.py", "export_magpie.py"):
        dest = ROOT / "scripts" / name
        tmp = dest.with_suffix(".new")
        shutil.copyfile(Path(__file__).with_name(name), tmp)
        os.replace(tmp, dest)
    pin = ROOT / "webdav-root"
    pin.write_text(url)
    log = str(ROOT / "export.log")
    job = {
        "Label": LABEL,
        "WorkingDirectory": str(ROOT),
        "ProgramArguments": [sys.executable, "-E", "-s", "-m", "scripts.export_magpie",
                             "--output-dir", str(ROOT / "state"), "--webdav-config", str(config),
                             "--pinned-root", str(pin)],
        "EnvironmentVariables": {"SSL_CERT_FILE": "/etc/ssl/cert.pem"},
        "RunAtLoad": True,
        "StartCalendarInterval": {"Minute": 8},
        "ProcessType": "Background",
        "StandardOutPath": log, "StandardErrorPath": log,
    }
    if PLIST.exists():
        subprocess.run(["launchctl", "bootout", DOMAIN + "/" + LABEL], check=False)
    PLIST.write_bytes(plistlib.dumps(job))
    subprocess.run(["launchctl", "bootstrap", DOMAIN, str(PLIST)], check=True)


if __name__ == "__main__":
    main()
