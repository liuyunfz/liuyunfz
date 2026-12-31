from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "homelab-status.yml"


class ProfileWorkflowTests(unittest.TestCase):
    def test_safe_diagnostics_and_actual_outcome_summary(self) -> None:
        self.assertIn('--timeout-seconds 60', self.text)
        self.assertIn('python scripts/report_card_diagnostics.py "$generator_log" --failed --annotate', self.text)
        self.assertIn('python scripts/report_card_diagnostics.py "$generator_log" --failed', self.text)
        self.assertIn('python scripts/report_card_diagnostics.py "$generator_log"\n', self.text)
        self.assertIn('python scripts/report_card_diagnostics.py "$validator_log" --failed', self.text)
        self.assertIn('name: Summarize card stage outcomes\n        if: ${{ always() }}', self.text)
        self.assertIn('steps.publish_cards.outcome', self.text)
        self.assertIn('GITHUB_STEP_SUMMARY', self.text)

    @classmethod
    def setUpClass(cls) -> None:
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_has_separate_schedules_and_manual_targets(self) -> None:
        self.assertRegex(
            self.text,
            r"(?s)push:\s*\n\s*branches:\s*\n\s*- master.*?scripts/\*\*.*?tests/\*\*",
        )
        self.assertIn('- cron: "17,47 * * * *"', self.text)
        self.assertIn('- cron: "23 3 * * *"', self.text)
        self.assertRegex(
            self.text,
            r"(?s)workflow_dispatch:.*?options:\s*\n"
            r"\s*- both\s*\n\s*- homelab\s*\n\s*- sub2api",
        )
        self.assertIn('"17,47 * * * *") refresh_homelab=true', self.text)
        self.assertIn('"23 3 * * *") refresh_ai=true', self.text)
        self.assertRegex(
            self.text,
            r'(?s)\[\[ "\$EVENT_NAME" == "push" \]\].*?refresh_homelab=true\s+refresh_ai=true\s+refresh_expenses=true\s+else',
        )

    def test_magpie_is_opt_in_and_preview_never_publishes(self):
        self.assertIn("vars.AI_ACTIVITY_SOURCE || 'sub2api'", self.text)
        self.assertIn("steps.plan.outputs.ai_source == 'magpie'", self.text)
        self.assertIn("steps.plan.outputs.ai_source == 'sub2api'", self.text)
        self.assertIn("steps.generate_magpie.outcome == 'failure'", self.text)
        self.assertIn("steps.generate_magpie.outcome == 'success'", self.text)
        self.assertIn("steps.validate.outcome == 'success' && inputs.target != 'magpie-preview'", self.text)
        job = self.text.split("id: generate_magpie")[1].split("      - name:")[0]
        self.assertIn("python -m scripts.generate_magpie_activity", job)
        self.assertNotIn("SUB2API_ADMIN_API_KEY", job)
        for name in ("MAGPIE_USAGE_TOKEN", "MAGPIE_USAGE_USER", "MAGPIE_USAGE_URL"):
            self.assertIn("secrets." + name, job)
        self.assertNotIn("webdav-config", self.text)

    def test_native_magpie_only_decrypts_in_one_step(self):
        self.assertIn("name: magpie-sync", self.text)
        self.assertIn("AI_SOURCE=magpie-webdav", self.text)
        native = self.text.split("id: native_magpie")[1].split("      - name:")[0]
        self.assertIn("steps.plan.outputs.refresh_ai == 'true'", native)
        self.assertIn("python3 -m scripts.magpie_webdav", native)
        for name in ("DAV_URL", "DAV_USER", "DAV_PASSWORD", "SYNC_PASSPHRASE"):
            secret = "secrets.MAGPIE_" + name
            self.assertEqual(self.text.count(secret), 1)
            self.assertIn(secret, native)
        self.assertNotIn("actions/cache", self.text)
        self.assertIn("steps.native_magpie.outcome == 'failure'", self.text)
        self.assertIn("steps.native_magpie.outcome == 'skipped'", self.text)

    def test_only_an_isolated_daily_listing_denial_can_defer_publication_once(self):
        native = self.text.split("id: native_magpie")[1].split("      - name:")[0]
        self.assertIn('if [[ "$result" == 43 ]]', native)
        self.assertIn('echo "listing_forbidden=true" >>"$GITHUB_OUTPUT"', native)
        self.assertIn('exit "$result"', native)
        report = self.text.split("id: report")[1].split("      - name:")[0]
        for gate in ("github.job == 'publish'", "github.event_name == 'schedule'",
                     "github.event.schedule == '23 3 * * *'", "steps.native_magpie.outcome == 'failure'",
                     "steps.native_magpie.outputs.listing_forbidden == 'true'",
                     "steps.generate_expenses.outcome == 'success'", "steps.generate_homelab.outcome == 'skipped'"):
            self.assertIn(gate, report)
        self.assertIn('echo "retry_daily=true" >>"$GITHUB_OUTPUT"', report)
        self.assertTrue(report.strip().endswith("exit 1"))
        self.assertIn("retry_daily: ${{ steps.report.outputs.retry_daily }}", self.text)
        recovery = self.text.split("\n  retry_daily:\n")[1]
        for guard in ("needs: publish", "needs.publish.outputs.retry_daily == 'true'",
                      "github.event.repository.default_branch", "name: magpie-sync", "steps: *refresh_steps"):
            self.assertIn(guard, recovery)
        self.assertIn("steps: &refresh_steps", self.text)
        self.assertIn("github.job == 'retry_daily' }}\n        run: sleep 60", self.text)

    def test_generates_and_publishes_exactly_six_named_cards(self) -> None:
        self.assertIn("scripts/generate_homelab_status.py", self.text)
        self.assertIn("scripts/generate_sub2api_activity.py", self.text)
        for filename in (
            "homelab-status-dark.svg",
            "homelab-status-light.svg",
            "sub2api-activity-dark.svg",
            "sub2api-activity-light.svg",
            "internet-costs-dark.svg",
            "internet-costs-light.svg",
        ):
            self.assertIn(filename, self.text)
        self.assertIn('"${#published_paths[@]}" -ne 6', self.text)
        self.assertIn("validate_homelab_status.py", self.text)

    def test_preserves_previous_cards_until_the_new_set_is_valid(self) -> None:
        seed_index = self.text.index(
            "Select cards and seed the last successful versions"
        )
        homelab_index = self.text.index("Generate homelab cards")
        sub2api_index = self.text.index("Generate AI gateway activity cards")
        validate_index = self.text.index("Validate all publishable output")
        publish_index = self.text.index(
            "Publish the one-commit status-card branch"
        )
        self.assertLess(seed_index, homelab_index)
        self.assertLess(homelab_index, sub2api_index)
        self.assertLess(sub2api_index, validate_index)
        self.assertLess(validate_index, publish_index)
        self.assertIn("git show \"$fetched_sha:$expected_file\"", self.text)
        self.assertIn("refresh_homelab=true", self.text)
        self.assertIn("refresh_ai=true", self.text)
        self.assertGreaterEqual(
            self.text.count("the published cards were left unchanged"), 3
        )

    def test_both_sources_are_checked_before_any_failed_run_is_reported(self) -> None:
        self.assertRegex(
            self.text,
            r"(?s)name: Generate homelab cards.*?"
            r"id: generate_homelab.*?continue-on-error: true",
        )
        self.assertRegex(
            self.text,
            r"(?s)name: Generate AI gateway activity cards.*?"
            r"id: generate_sub2api.*?continue-on-error: true",
        )
        self.assertIn("id: validate", self.text)
        self.assertIn("steps.generate_homelab.outcome == 'success'", self.text)
        self.assertIn("steps.generate_homelab.outcome == 'skipped'", self.text)
        self.assertIn("steps.generate_sub2api.outcome == 'success'", self.text)
        self.assertIn("steps.generate_sub2api.outcome == 'skipped'", self.text)
        self.assertIn("steps.validate.outcome == 'success'", self.text)
        self.assertIn("name: Report a failed card source", self.text)
        self.assertIn("!cancelled()", self.text)
        self.assertIn("steps.generate_homelab.outcome == 'failure'", self.text)
        self.assertIn("steps.generate_sub2api.outcome == 'failure'", self.text)

    def test_secret_preflight_messages_do_not_echo_secret_values(self) -> None:
        self.assertIn(
            "HOMELAB_ALIAS_SALT must contain at least 16 bytes.", self.text
        )
        self.assertIn(
            "KOMARI_STATUS_URL must be an HTTPS root URL or endpoint", self.text
        )
        self.assertIn(
            "Check SUB2API_SNAPSHOT_URL (HTTPS root or endpoint without query)", self.text
        )
        self.assertIn("SUB2API_USER_ID: ${{ secrets.SUB2API_USER_ID }}", self.text)
        self.assertIn(
            "SUB2API_ADMIN_API_KEY does not match the generated administrator-key format",
            self.text,
        )
        self.assertIn(
            "Sub2API received x-api-key but reported INVALID_ADMIN_KEY.", self.text
        )
        self.assertNotIn("cat \"$generator_log\"", self.text)

    def test_publish_is_a_guarded_single_root_commit(self) -> None:
        self.assertIn("init --initial-branch=status-card", self.text)
        self.assertIn('if [[ "$local_parent_count" -ne 0 ]]', self.text)
        self.assertIn('if [[ "$remote_parent_count" -ne 0 ]]', self.text)
        self.assertIn(
            'if [[ "$current_remote_sha" != "$EXPECTED_REMOTE_SHA" ]]',
            self.text,
        )
        self.assertIn(
            '"--force-with-lease=refs/heads/status-card:${EXPECTED_REMOTE_SHA}"',
            self.text,
        )

    def test_secrets_are_scoped_and_generator_logs_are_suppressed(self) -> None:
        for secret in (
            "KOMARI_STATUS_URL",
            "HOMELAB_ALIAS_SALT",
            "KOMARI_BEARER_TOKEN",
            "SUB2API_SNAPSHOT_URL",
            "SUB2API_ADMIN_API_KEY",
            "SUB2API_WAF_BYPASS_TOKEN",
        ):
            self.assertIn("${{ secrets." + secret + " }}", self.text)
        self.assertNotRegex(
            self.text,
            r"(?m)^\s{4}env:\s*$",
            "secrets must not be placed at job scope",
        )
        self.assertGreaterEqual(self.text.count("set +x"), 5)
        self.assertIn('>"$generator_log" 2>&1', self.text)
        self.assertIn('>"$validator_log" 2>&1', self.text)
        self.assertNotIn("toJson(secrets)", self.text)
        self.assertNotIn("ACTIONS_STEP_DEBUG", self.text)

    def test_actions_are_pinned_and_checkout_does_not_persist_credentials(self) -> None:
        uses = re.findall(r"(?m)^\s*-?\s*uses:\s*([^\s#]+)", self.text)
        self.assertTrue(uses)
        for action in uses:
            self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$")
        self.assertIn("persist-credentials: false", self.text)
        self.assertRegex(self.text, r"(?m)^permissions: \{\}\s*$")
        self.assertRegex(
            self.text,
            r"(?m)^\s{4}permissions:\s*\n\s{6}contents: write\s*$",
        )


if __name__ == "__main__":
    unittest.main()
