import base64
from datetime import datetime
import gzip
import hashlib
import json
import unittest

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    raise unittest.SkipTest("native DAV tests require python3-cryptography")

from scripts.magpie_webdav import Reader, SnapshotError, collect, filenames

NOW = datetime.fromisoformat("2026-12-24T11:23:00+08:00")
URL = "https://dav.example/dav/"
NAME = "abcdef12-2026-12-23.magpie-usage"
CALL = {"t": "2026-12-23T15:59:59Z", "model": "gpt-6.2-astra", "source": "log",
        "in": 1, "out": 2, "cache_read": 3, "cache_write": 4, "reasoning": 5}


def device(*rows, computer="abcdef12", served=()):
    return dict(day="2026-12-23", computer=computer, calls=list(rows), served=list(served))


class NativeTests(unittest.TestCase):
    def test_listing_is_deduplicated_and_limited_to_usage_files(self):
        def listing(*names):
            items = "".join(f"<response><href>/dav/{n}</href></response>" for n in names)
            return filenames(f'<multistatus xmlns="DAV:">{items}</multistatus>'.encode(), URL, NOW.date())

        self.assertEqual(listing(NAME, NAME, "x.magpie-agents", "x.magpie-quotas",
                                 "abcdef12-2025-01-01.magpie-usage"), [NAME])
        for path in ("../" + NAME, "%2F" + NAME, "bad.magpie-usage"):
            with self.assertRaises(SnapshotError):
                listing(path)
        with self.assertRaises(SnapshotError):
            Reader(URL, "reader", "pw", "pass").request("../other")

    def test_envelope_authentication_and_day_binding(self):
        salt, nonce = bytes(range(16)), bytes(range(12))
        key = hashlib.pbkdf2_hmac("sha256", b"pass", salt, 100000, 32)
        data = AESGCM(key).encrypt(nonce, gzip.compress(json.dumps(device(CALL)).encode()),
                                   f"magpie-data/1/pbkdf2-sha256/100000/{salt.hex()}".encode())
        raw = json.dumps(dict(format="magpie-data", version=1, kdf="pbkdf2-sha256", iterations=100000,
                              salt=base64.b64encode(salt).decode(), nonce=base64.b64encode(nonce).decode(),
                              data=base64.b64encode(data).decode())).encode()
        reader = Reader(URL, "user", "pw", "pass")
        self.assertEqual(reader.unpack(NAME, raw), device(CALL))
        with self.assertRaises(InvalidTag):
            Reader(URL, "user", "pw", "wrong").unpack(NAME, raw)
        with self.assertRaises(SnapshotError):
            reader.unpack(NAME.replace("23.", "22."), raw)

    def test_simultaneous_calls_and_exact_served_versions(self):
        data = collect([device(CALL), device(CALL, dict(CALL, served="gpt-6.3-astra"),
                                              computer="abcdef13")], NOW)
        self.assertEqual(data.ranking, (("gpt-6.2-astra", 2, 20), ("gpt-6.3-astra", 1, 10)))
        self.assertNotIn("abcdef", repr(data))

    def test_shared_plugin_records_count_once_and_gateway_wins(self):
        report = dict(CALL, rid="a", source="reported", cost=0.2)
        first = device(report, dict(report, rid="b"), dict(report, rid="c"))
        second = device(dict(report, out=100, cost=0.1), dict(report, rid="c", out=3),
                        CALL, served=["b"], computer="abcdef13")
        for files in ([first, second], [second, first]):
            data = collect(files, NOW)
            self.assertEqual((data.total_requests, data.total_tokens), (3, 31))

    def test_partial_day_errors_and_forwarding(self):
        rows = [dict(CALL, **change) for change in ({"status": 500}, {"via": "abc"}, {"err": "x"},
                {"handed_on": True}, {"rejected": True}, {"t": "2026-12-23T16:00:00Z"})]
        self.assertEqual(collect([device(CALL, *rows)], NOW).total_requests, 1)
        with self.assertRaises(SnapshotError):
            collect([device(dict(CALL, callerKeyId="other"))], NOW)
