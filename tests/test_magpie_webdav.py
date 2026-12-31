import base64
from datetime import datetime
import gzip
import hashlib
from io import StringIO
import json
import unittest
from unittest.mock import MagicMock, call, patch
from urllib.error import HTTPError

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    raise unittest.SkipTest("native DAV tests require python3-cryptography")

from scripts.magpie_webdav import Reader, SnapshotError, collect, filenames, main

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
            with self.assertRaisesRegex(SnapshotError, "^listing path validation$"):
                listing(path)
        with self.assertRaisesRegex(SnapshotError, "^listing date validation$"):
            listing("abcdef12-2026-02-31.magpie-usage")
        for xml in (b"<!DOCTYPE secret>", b"<broken>"):
            with self.assertRaisesRegex(SnapshotError, "^listing XML validation$"):
                filenames(xml, URL, NOW.date())
        with self.assertRaises(SnapshotError):
            Reader(URL, "reader", "pw", "pass").request("../other")

    @patch("scripts.magpie_webdav.time.sleep")
    @patch("scripts.magpie_webdav.build_opener")
    def test_listing_recovers_from_lock_and_gateway_error(self, opener, sleep):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 207
        response.read.return_value = b'<multistatus xmlns="DAV:"/>'
        client = opener.return_value
        client.open.side_effect = [HTTPError(URL, code, "private details", {}, None)
                                   for code in (423, 522)] + [response]
        with patch("sys.stdout", new_callable=StringIO) as log:
            raw = Reader(URL, "reader", "pw", "pass").request()
        self.assertEqual(raw, response.read.return_value)
        self.assertEqual(sleep.call_args_list, [call(10), call(30)])
        self.assertEqual(client.open.call_count, 3)
        request = client.open.call_args.args[0]
        self.assertEqual((request.get_method(), request.get_header("Depth")), ("PROPFIND", "1"))
        self.assertIn("listing (HTTP 423)", log.getvalue())
        self.assertIn("listing (HTTP 522)", log.getvalue())
        self.assertNotIn("private", log.getvalue())
        self.assertNotIn(URL, log.getvalue())

    @patch("scripts.magpie_webdav.time.sleep")
    def test_listing_stops_after_three_attempts_and_preserves_last_failure(self, sleep):
        with patch("scripts.magpie_webdav.build_opener") as opener, patch("sys.stdout", new_callable=StringIO):
            client = opener.return_value
            client.open.side_effect = [TimeoutError(), ConnectionError(),
                                       HTTPError(URL, 503, "private details", {}, None)]
            with self.assertRaisesRegex(SnapshotError, r"^listing \(HTTP 503\)$"):
                Reader(URL, "reader", "pw", "pass").request()
        self.assertEqual(client.open.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch("scripts.magpie_webdav.time.sleep")
    def test_dav_denials_are_sanitized_and_not_retried_in_place(self, sleep):
        for name, code in (("", 302), ("", 401), ("", 403), ("", 405), (NAME, 403), (NAME, 404)):
            with self.subTest(code=code), patch("scripts.magpie_webdav.build_opener") as opener:
                client = opener.return_value
                client.open.side_effect = HTTPError(URL + name, code, "private details", {}, None)
                with self.assertRaises(SnapshotError) as error:
                    Reader(URL, "reader", "pw", "pass").request(name)
                stage = "download" if name else "listing"
                self.assertEqual(str(error.exception), f"{stage} (HTTP {code})")
                client.open.assert_called_once()
        sleep.assert_not_called()

    @patch.dict("os.environ", MAGPIE_DAV_URL=URL, MAGPIE_DAV_USER="reader",
                MAGPIE_DAV_PASSWORD="pw", MAGPIE_SYNC_PASSPHRASE="pass")
    @patch("scripts.magpie_webdav.write_cards_atomically")
    def test_only_listing_403_signals_recovery_without_exposing_server_data(self, write):
        for name, code, content_type, result in (
            ("", 403, "text/html; charset=private", 43),
            ("", 403, "application/xml", 43),
            ("", 403, "private", 43),
            ("", 401, "text/html", 1),
            (NAME, 403, "text/html", 1),
        ):
            with self.subTest(name=name, code=code, content_type=content_type), \
                    patch("scripts.magpie_webdav.build_opener") as opener, \
                    patch("sys.stdout", new_callable=StringIO) as log:
                error = HTTPError(URL + name, code, "private", {"Content-Type": content_type}, None)
                if name:
                    listing = MagicMock()
                    response = listing.__enter__.return_value
                    response.status = 207
                    response.read.return_value = (
                        f'<multistatus xmlns="DAV:"><response><href>/dav/{NAME}</href></response></multistatus>'
                    ).encode()
                    opener.return_value.open.side_effect = [listing, error]
                else:
                    opener.return_value.open.side_effect = error
                with patch("scripts.magpie_webdav.datetime") as clock:
                    clock.now.return_value = NOW
                    self.assertEqual(main(), result)
                self.assertIn(f"HTTP {code}", log.getvalue())
                if result == 43:
                    kind = {"text/html; charset=private": "HTML", "application/xml": "XML"}.get(content_type, "other")
                    self.assertIn(f"({kind} response)", log.getvalue())
                for secret in ("private", URL, NAME):
                    self.assertNotIn(secret, log.getvalue())
        write.assert_not_called()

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
