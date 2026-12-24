import csv
from datetime import datetime, timedelta
from email.message import Message
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from scripts import activity, export_magpie as exporter, generate_magpie_activity as generator
from scripts.magpie_snapshot import LIMIT, SnapshotError, decode, parse
from scripts.validate_homelab_status import validate_card

NOW = datetime.fromisoformat("2026-12-24T11:23:00+08:00")
SAMPLE = dict(time="2026-12-23T15:59:59Z", source="log", status="0", error="false",
              rejected="false", handed_on="false", caller_key_id="", caller_key_name="",
              served_model="gemini-4-neon", model="gpt-6-astra", input_tokens="20",
              output_tokens="10", cache_read_tokens="60", cache_write_tokens="5",
              reasoning_tokens="8", cache_write_5m_tokens="5", session="secret,\nnotes",
              provider_account="private@example.org", host="example.org")
URL = "https://dav.example/dav/ai-usage.json"


def collect(*changes):
    stream = StringIO()
    writer = csv.DictWriter(stream, fieldnames=SAMPLE.keys())
    writer.writeheader()
    for change in changes:
        writer.writerow({**SAMPLE, **change})
    stream.seek(0)
    return exporter.collect(stream, NOW)


class MagpieTests(unittest.TestCase):
    def test_midnight_and_rolling_windows(self):
        data, history = collect({}, {"time": "2026-12-23T16:00:00Z"},
                                {"time": "2026-09-24T16:00:00Z"},
                                {"time": "2026-09-24T15:59:59Z"})
        result = parse(data, NOW)
        self.assertEqual(len(history), 120)
        self.assertEqual((result.total_requests, result.total_tokens), (2, 190))
        self.assertEqual(result.ranking, (("gemini-4-neon", 1, 95),))
        self.assertEqual(history[29]["calls"], 1)
        self.assertEqual(result.points[0].requests, 1)
        self.assertEqual(result.points[-1].requests, 1)

    def test_log_zero_status_allowed_errors_and_retries_ignored(self):
        data, _ = collect({}, {"error": "true"}, {"rejected": "true"}, {"handed_on": "true"},
                          {k: "0" for k in exporter.TOKENS})
        self.assertEqual(parse(data, NOW).total_requests, 1)

    def test_original_served_models_and_ledger_fallback_are_distinct(self):
        data, _ = collect({"served_model": "gpt-6.2-astra"}, {"served_model": "gpt-6.3-astra"},
                          {"served_model": ""}, {"served_model": 'demo/gpt-6-astra'},
                          {"served_model": '<script>unsafe</script>'})
        result = parse(data, NOW)
        self.assertEqual(result.ranking, (
            ("gpt-6-astra", 1, 95), ("gpt-6.2-astra", 1, 95), ("gpt-6.3-astra", 1, 95),
            ("Other", 2, 190),
        ))
        for text in ("example.org", "unsafe", "secret", "demo", "script"):
            self.assertNotIn(text, json.dumps(data))

    def test_top_six_other_and_svg_validation(self):
        values = ["gpt-6-astra", "gemini-4-carbon", "gpt-6-sol", "deepseek-v4.1-flash",
                  "gemini-4-neon", "claude-opus-5-5-medium", "custom/private"]
        data, _ = collect(*[{"served_model": v} for i, v in enumerate(values) for _ in range(7-i)])
        result = parse(data, NOW)
        self.assertEqual(len(result.ranking), 7)
        self.assertEqual(result.ranking[-1], ("Other", 1, 95))
        self.assertEqual(sum(r[1] for r in result.ranking), 28)
        with tempfile.TemporaryDirectory() as folder:
            cards = activity.build_cards(result, generated_at=NOW)
            activity.write_cards_atomically(cards, Path(folder))
            for filename, svg in cards.items():
                self.assertIn("gpt-6-astra", svg)
                self.assertIn("gemini-4-neon", svg)
                self.assertNotIn("custom", svg)
                self.assertNotIn("Sub2API", svg)
                validate_card(Path(folder) / filename, ())

    def test_model_ids_preserve_versions_and_reject_private_labels(self):
        for label in ("gpt-7.4-future", "gemini-4-neon", "claude-opus-5-5-medium", "Qwen3.5-Plus"):
            self.assertEqual(exporter.public_model(label), label)
        for label in ("", "private-123", "foo@example.org", "gpt-6-user-123", "gpt-6-abc/path",
                      "gpt-6-" + "a"*32, "gpt-6\n", "gpt-6<unsafe>", "gpt-6-internal"):
            self.assertEqual(exporter.public_model(label), "Other")

    def test_empty_month_is_allowed_but_empty_ledger_is_not(self):
        data, _ = collect({"time": "2026-10-02T10:00:00Z"})
        self.assertEqual(parse(data, NOW).ranking, ())
        with self.assertRaises(SnapshotError):
            collect()

    def test_invalid_csv_and_scope_fail_closed(self):
        for change in [{"error": ""}, {"caller_key_id": "external"}, {"source": "unknown"},
                       {"time": "2026-12-22"}, {"input_tokens": "-2"}, {"output_tokens": ""}]:
            with self.subTest(change=change), self.assertRaises(SnapshotError):
                collect({}, change)
        with self.assertRaises(SnapshotError):
            exporter.collect(StringIO("time,status\ninvalid,0"), NOW)

    def test_duplicate_fields_and_large_responses(self):
        for raw in (b'{"days":[],"days":[]}', b"!" * (LIMIT + 1), b"\xff"):
            with self.assertRaises(SnapshotError):
                decode(raw)

    def test_strict_snapshot_contract(self):
        for mutation in (
            lambda d: d.update(email="leak"),
            lambda d: d.update(schema_version=True),
            lambda d: d.update(timezone="UTC"),
            lambda d: d.update(through="2026-12-22"),
            lambda d: d.update(generated_at=(NOW + timedelta(minutes=7)).isoformat()),
            lambda d: d["days"].pop(),
            lambda d: d["days"][1].update(date=d["days"][0]["date"]),
            lambda d: d["days"][2].update(extra="private"),
            lambda d: d["days"][-1].update(calls=True),
            lambda d: d["days"][-1].update(tokens=-1),
            lambda d: d["models_30d"].update(private={"calls": 1, "tokens": 2}),
            lambda d: d["models_30d"]["gemini-4-neon"].update(tokens=999),
        ):
            data, _ = collect({})
            mutation(data)
            with self.assertRaises(SnapshotError):
                parse(data, NOW)
        with self.assertRaisesRegex(SnapshotError, "stale"):
            parse(collect({})[0], NOW + timedelta(days=1))

    def test_history_cannot_be_silently_truncated(self):
        old = collect({}, {})[1]
        current = collect({})[1]
        with self.assertRaisesRegex(SnapshotError, "history"):
            exporter.guard_history(old, current)
        old[-1] = current[-1]
        old[0].update(calls=2, tokens=87)
        exporter.guard_history(old, current)
        self.assertEqual(current[0]["tokens"], 87)

    def test_recover_oldest_completed_day_from_verified_history(self):
        old = collect({}, {"time": "2026-09-25T00:00:02+08:00"})[1]
        current = collect({})[1]
        exporter.guard_history(old, current)
        self.assertEqual(current[-90]["tokens"], 95)

    def test_repeated_upload_uses_one_snapshot(self):
        remote = {}
        dav = MagicMock()
        dav.read.side_effect = remote.get
        dav.replace.side_effect = remote.__setitem__
        with tempfile.TemporaryDirectory() as folder, patch.object(exporter, "capture", return_value=collect({})), \
                patch.object(exporter, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            exporter.export(Path(folder), dav)
            exporter.export(Path(folder), dav)
            self.assertEqual(dav.replace.call_count, 2)
            self.assertEqual(set(remote), {"github-profile/ai-usage.json", "github-profile-history/history.json"})

    def test_failed_staged_upload_does_not_replace_destination(self):
        dav = exporter.WebDAV({"url": "https://example.org/dav/", "user": "writer", "password": "pw"})
        with patch.object(dav, "request", return_value=b"partial") as request:
            with self.assertRaisesRegex(SnapshotError, "verify"):
                dav.replace("ai-usage.json", b"complete")
            self.assertEqual([c.args[0] for c in request.call_args_list], ["PUT", "GET", "DELETE"])

    def test_no_creds_in_url_or_redirects(self):
        client = MagicMock()
        for url in ("http://example.org/a", "https://u:p@example.org/a", URL + "?secret", URL + "#frag"):
            with self.assertRaises(SnapshotError):
                generator.fetch(url, "a" * 32, opener=client)
        client.open.assert_not_called()
        handler = exporter.NoRedirect()
        handler.add_parent(client)
        self.assertIsNone(handler.http_error_302(generator.Request(URL), MagicMock(), 302, "redirect",
                                                  {"location": "https://elsewhere.example/"}))
        client.open.assert_not_called()
        client.open.side_effect = HTTPError(URL, 302, "redirect", {}, None)
        with self.assertRaisesRegex(SnapshotError, "redirect"):
            generator.fetch(URL, "a" * 32, opener=client)
        client.open.assert_called_once()

    def test_read_failures_have_safe_distinct_categories(self):
        for code, category in ((403, "forbidden"), (401, "authentication"), (404, "missing")):
            client = MagicMock()
            client.open.side_effect = HTTPError(URL, code, "private server details", {}, None)
            with self.assertRaisesRegex(SnapshotError, "^" + category + "$"):
                generator.fetch(URL, "a" * 32, opener=client)
            client.open.assert_called_once()

    def test_basic_and_bearer_auth_retry(self):
        for user in ("", "reader"):
            client = MagicMock()
            response = MagicMock()
            response.__enter__.return_value = response
            response.status = 200
            response.headers = Message()
            response.headers["Content-Type"] = "application/json"
            response.read.return_value = b"{}"
            client.open.side_effect = [HTTPError(URL, 503, "error", {}, None), response]
            with patch.object(generator.time, "sleep"):
                self.assertEqual(generator.fetch(URL, "a" * 32, user, opener=client), b"{}")
            req = client.open.call_args.args[0]
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.full_url, URL)
            self.assertTrue(req.get_header("Authorization").startswith("Basic " if user else "Bearer "))
            self.assertEqual(client.open.call_count, 2)
