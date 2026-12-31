# Profile card maintenance

The profile embeds static light/dark SVG images. GitHub README images cannot run
JavaScript, switch chart windows, or display interactive chart tooltips. The AI
card therefore shows 7D, 30D, and 90D together. The publisher retains exactly six
SVG files in a single-root-commit branch, with no raw response or JSON artifact.

## Native Magpie usage on GitHub Actions

Set the repository variable `AI_ACTIVITY_SOURCE` to `magpie-webdav` for direct
collection. Manual target `ai` refreshes the configured source. The scheduled
run starts at 03:23 UTC (11:23 in Shanghai). All sources use the same SVG
filenames. Only one source contributes to a given window.

1. Enable Magpie usage sync to the same private WebDAV location with the same
   passphrase on every personal computer. Keep separate device IDs. Do not
   clone the data directory. Each device uploads its own calls. No exporter
   or additional scheduled job is needed. Review the other sync categories
   separately before adding devices.
2. Give a dedicated WebDAV user read-only access rooted at the native
   `magpie/usage` folder. Only Depth 1 PROPFIND and GET are needed. Keep
   configuration backups inaccessible. The folder may also contain quota and
   agent files, which the reader skips.
3. Create the GitHub environment `magpie-sync` with an explicit branch rule
   allowing only `master`. Set four environment secrets, `MAGPIE_DAV_URL`
   (HTTPS collection ending in / as seen by the restricted user),
   `MAGPIE_DAV_USER`, `MAGPIE_DAV_PASSWORD` and `MAGPIE_SYNC_PASSPHRASE`.
   The passphrase can also decrypt configuration backups. Restrict who can
   change default-branch code or workflow definitions. Keep the original
   WebDAV writer credentials off GitHub.
4. Run `magpie-preview` on master to validate without publishing. Compare
   against a synced Magpie ledger before switching sources and running `ai`.
   On macOS stop a previous exporter with
   `python3 -m scripts.install_magpie_agent --uninstall` after verification.

The reader uses Ubuntu's system Python with python3-cryptography. It verifies
each Magpie v1 envelope and device/date pair in memory. The workflow saves
no history or raw files. Corrupt files or unreadable usage stop publication.
The 7, 30 and 90-day windows end yesterday in UTC+8. Missing days count as
zero. Native retention includes today, so the oldest completed day may be
absent. Offline devices contribute after upload and the next run.

If the daily Magpie directory request (Depth 1 PROPFIND) returns HTTP 403
and expenses succeeded with no other sources requested, the first job leaves
the published cards untouched. The `retry_daily` job waits 60 seconds, then
repeats the daily refresh once with the same access settings. It reads the
published branch again and validates the full set before publishing. A second
denial fails the run. File download denials, HTTP 401, manual runs and pushes
do not trigger this recovery.

For repeated denials, match the UTC time of the listing warning to the
reverse proxy and WebDAV access logs. Check which service returned 403 and
whether the read-only account can list the usage collection. The response
type (HTML, XML, JSON or other) is a hint only. The workflow never prints
the server address, response body, raw headers or device filenames.

Reported plugin calls with the same request ID count once, preferring a
gateway record where available. Ordinary calls on different computers count
independently. Ranking keeps full public served model IDs, with a fallback to
the logged model. It shows the top six by call count plus Other, including
input, output, cache reads and cache writes. Enable local session access for
`antigravity` and/or `agy` in Magpie. The card counts recorded usage and
cannot establish a paying Google account or remaining quota.

### Optional legacy snapshot exporter on macOS

The old `magpie` source requires a fresh aggregate from one exporter. Leave
it disabled when using native WebDAV. An unset source defaults to `sub2api`.

Use one trusted personal Magpie installation. Its ledger can already include
other computers. Enable local session reading for the desired apps, including
`antigravity` for desktop and `agy` for the CLI. Keep Google sign-in inside the
official clients. No Google credentials or model proxy are required. Local logs
do not reliably identify the paying account or measure subscription quota.

From the repository root with Python 3.11+ and Magpie installed in Applications,
preview the output without contacting the NAS.

```sh
python3 -m scripts.export_magpie --output-dir tmp/magpie-state
python3 -m scripts.generate_magpie_activity --input tmp/magpie-state/ai-usage.json --output-dir tmp/magpie-preview
```

The exporter reads 121 rolling days of CSV in memory to cover 120 complete UTC+8
days. One successful call with nonzero input, output, cache reads or cache writes
counts once. Rejects, failed attempts and forwarded rows are excluded. Log rows
can carry status 0. Reasoning and cache subcounts are already included.
A named gateway caller or unexpected source stops export for review. Unnamed
callers cannot be distinguished from personal use. Check the installation's
scope before enabling publication.

Snapshot schema 2 includes `models_30d`. The key is the exact served model
ID or, when absent, the ledger model ID. Versions and suffixes stay distinct.
The reader in Actions ranks the top six by calls, with tokens and ID as tie
breakers. Other covers lower-ranked models and IDs outside the permitted
format. Per-model totals must reconcile with the last 30 complete days.
The format filter excludes paths and unknown prefixes. Public-looking aliases
can still be displayed, so keep private names out of model IDs. Neither raw
CSV nor account fields, project folders or session text belong in the snapshot.

Create two sibling collections under the writer's WebDAV root.

- `github-profile/ai-usage.json` contains 90 daily totals and 30-day model totals.
- `github-profile-history/history.json` holds 120 days of totals, private to the writer.

Use a dedicated writer where available. The installer defaults to the Mac's
existing Magpie WebDAV config. It reads only the URL, username and password for
WebDAV and pins the destination at installation. It never sends the sync
passphrase. A separate private JSON file with keys `url`, `user` and `password`
can be passed with `--webdav-config`. Keep it outside the repository with mode
0600. Use HTTPS with a trusted certificate, authenticated GET, PUT, MOVE with
overwrite, and DELETE of failed staging files. No redirects are followed.

```sh
python3 -m scripts.install_magpie_agent --webdav-config "$HOME/.config/magpie/profile-writer.json"
launchctl print "gui/$(id -u)/cn.6yfz.github-profile.magpie"
tail -n 5 "$HOME/Library/Application Support/github-readme-build/export.log"
```

The user LaunchAgent runs at login and eight minutes past every hour. Sleep
can delay export. Reinstall after reviewing collector changes or changing the
destination. The installed copy is independent of branch changes. To stop
scheduling, run `python3 -m scripts.install_magpie_agent --uninstall`. The state
and log remain in Application Support.

Each file is staged, verified, moved into place and read back. Identical reruns
are skipped. The collector recovers the oldest day from its archive if Magpie's
shared retention rolls it off. Unexpected losses on newer days, a malformed
ledger or an empty 90-day window stop export. A calendar row with zero calls
means no usage was recorded. Missing history before initial collection cannot
be reconstructed. Check native synchronization separately after offline periods.

1. Provide a separate read-only HTTPS endpoint for the one snapshot. Keep guest
   access disabled. For direct WebDAV, restrict a separate reader to the
   snapshot collection with WebDAV read permission only. Confirm it cannot
   reach the history or native Magpie folders. Use an exact-path GET proxy
   if folder listing or access to temporary files must also be blocked.
2. Configure Actions secrets `MAGPIE_USAGE_URL` (full HTTPS file URL, no query
   or credentials) and `MAGPIE_USAGE_TOKEN` (read-only bearer token). For Basic
   authentication, also set `MAGPIE_USAGE_USER` and use the reader's password
   as the token. Keep the writer credentials local.
3. To roll back, restart the exporter first and confirm the snapshot was
   generated today in UTC+8. Set `AI_ACTIVITY_SOURCE` to `magpie` and run
   `ai`. For the original gateway source, choose `sub2api` while its
   credentials remain available.

## Sub2API data windows

All cards display update timestamps in UTC+8. The Sub2API collector requests
90 completed Asia/Shanghai (UTC+8) calendar days, excluding today, with the
explicit `timezone=Asia/Shanghai` query parameter. Each
window's totals are derived from daily trend rows, not the dashboard's lifetime
stats. Missing dates are treated as no recorded usage. 7D and 30D show daily
values; 90D shows consecutive weekly daily averages (the final bin has six days).
Each chart has an independent vertical scale. Values only cover data retained
by Sub2API; deleted history cannot be recovered by the card.

Set the Actions secret `SUB2API_USER_ID` to the positive numeric ID of the one
user whose activity you own (from Sub2API user management, not an upstream
account ID). Every live snapshot request must include this `user_id` filter.
Missing or invalid IDs stop generation before any network request; there is no
fallback to site-wide statistics. The email and ID are not rendered into cards.
Keep `include_stats=false`: the dashboard lifetime stats are site-wide even
when a user filter is present. Cards show requests and tokens, not balance or
remaining monetary credit. Re-run both cards after setting the secret.

## ESA WAF rule

Set the Actions secret `SUB2API_WAF_BYPASS_TOKEN` to a separate random value
(recommended: 32 random bytes encoded as 64 hexadecimal characters). Do not
reuse the administrator API key. Valid values use 32-256 ASCII letters, digits,
underscores or hyphens. The request uses this exact User-Agent:

```text
sub2api-activity-card/1.0 profile/<SUB2API_WAF_BYPASS_TOKEN>
```

In ESA, match all available conditions together:

- Hostname equals the Sub2API hostname.
- URI path equals `/api/v1/admin/dashboard/snapshot-v2`.
- User Agent equals the full string above, with the actual token substituted.
- HTTP method equals `GET`, if supported by the rule editor.

If the editor only offers the full URI rather than URI path, the request includes
date query parameters: use a path-aware condition or a prefix ending in
`/api/v1/admin/dashboard/snapshot-v2?`, not an exact full-URI match without them.
Skip only the rule or protection that causes the rejection, where ESA allows
that scope. Put the exception before the rejecting rule and verify its event
log. Do not disable the entire WAF or broadly allow overseas traffic.

For rollout only, an unset secret retains `sub2api-activity-card/1.0 profile`.
Configure the secret before tightening ESA. Remove the old prefix-only
exception, otherwise it also allows requests without the secret. User-Agent
can be copied and can appear in access logs; the suffix is a WAF marker, not
an authentication replacement. Sub2API still checks the independent
administrator key in `x-api-key`. No legacy custom token header is sent.

After configuring the exception, run **Refresh privacy-bounded profile cards**
with target `sub2api` or `both`. Matching code push events refresh both cards;
Sub2API also has its daily schedule. A failed generation leaves the previous published cards
unchanged. Rotate any administrator key previously shared in a conversation.

## Safe troubleshooting

The Sub2API step publishes allowlisted `card-diag` lines: attempt number,
category, HTTP status (0 means unavailable), elapsed milliseconds and whether
another attempt will follow. Categories distinguish timeout, DNS, TLS, network,
HTTP, non-JSON content type, JSON decoding, size and validation failures.
The workflow includes the last allowlisted AI gateway diagnostic in the run's
error annotations. It uses a 60-second socket timeout and at most 3 attempts
with 2s/4s backoff for temporary network failures or HTTP 408/429/500/502/503/504.
The timeout is per socket operation, not a total request deadline; the workflow
also limits each job to 12 minutes. Sub2API authentication, WAF denial, TLS,
invalid data and rendering failures are not retried. No Retry-After header,
redirect target, raw exception, response body, URL, email, ID, key or UA token
is printed. Private logs are still cleared and never uploaded as artifacts.
The run summary shows actual stage outcomes because `continue-on-error` can
otherwise make a failed generator's step badge look successful. Failure still
preserves the last published cards. Homelab errors get coarse allowlisted
categories. See the native Magpie section for its separate recovery policy.

## Refresh frequency

- Homelab: minute 17 and 47 of every hour (48 scheduled attempts per day).
- Selected AI source: 03:23 UTC daily (11:23 Asia/Shanghai).
- Expenses: 03:23 UTC daily, together with the selected AI source.
- All three card types: manual `both` runs and matching generator/workflow/data pushes.
- Expenses alone: manual `expenses` runs.

These are scheduled attempts, not an availability guarantee: GitHub can delay
or drop scheduled jobs under load, and inactive public repositories can have
schedules disabled after 60 days. Check Actions when the image timestamp is
stale; the last successful image is retained on fetch failure.

## Homelab privacy

The collector reads Komari's visible directory and latest status in a JSON-RPC
batch. Only configured names, online state, uptime, CPU core count and total RAM
reach the image. CPU count and RAM come from the visible node directory's
`cpu_cores` and `mem_total` fields (RAM is bytes, displayed in GiB or MiB).
These are OS-reported capacities, not inferred plan sizes or live utilization.
Missing/invalid specs display `—`; offline nodes retain their known specs. Hidden
nodes and nodes absent from the directory are omitted. Unsafe, missing or
duplicate names fall back to aliases derived using `HOMELAB_ALIAS_SALT` (at least
16 UTF-8 bytes). Names are XML-escaped and sized to fit the name column.

Configured names can themselves disclose a provider, purpose or machine size;
review those names in Komari. IPs, UUIDs, costs, regions and raw telemetry are
not copied as separate fields. The profile owner has requested a public link to `https://monitor.6yfz.cn/`.
The README wraps the Homelab picture in that link; its SVG has a
"View dashboard" hint. The dashboard exposes its own public details.

## Internet expense ledger

Edit `data/recurring-expenses.json` to maintain the public recurring charges.
`amount` is the original-currency charge **per subscription per payment cycle**,
`quantity` multiplies that charge, and `months` is 1 (monthly) or 12 (annual).
Plus is TRY 499.99 monthly. The two Team subscriptions are separate GBP 5.50
monthly entries. V6VPS costs USD 4.80 per month. Netcup is EUR 11.88 once a
year, equivalent to EUR 0.99 per month. Original charges and CNY monthly
equivalents are derived from these values.

Every expense generation fetches Frankfurter v1's latest ECB reference rates
for CNY, USD, TRY, GBP and CAD, all quoted against EUR for the same date. The
CNY conversion is EUR/CNY divided by EUR/source-currency; EUR uses EUR/CNY
directly. These are reference estimates, not bank settlement rates. Weekends
and holidays use the latest published business-day rates; the card displays
their date, conversion rates and generation time. Responses over seven days
old, future dates, missing currencies and nonpositive/nonfinite rates fail
rather than producing misleading totals. Temporary fetch errors get up to
three attempts. No API key or new secret is needed.

Monthly CNY equals amount × quantity × exchange rate ÷ cycle months.
Annualized CNY is the unrounded monthly total × 12, not historical spending.
Decimal arithmetic is used throughout; display values round half up to two
places, so individually rounded rows can differ from the total by a cent.
Currency conversion fees are excluded. The summary shows monthly and annualized CNY totals. Each single-line item
uses three columns: service, original charge with payment cycle (`/ mo` or
`/ yr`), and approximate monthly CNY. The monthly estimate uses smaller muted
text. Per-item annualized amounts are omitted to keep the ledger compact.

The publisher allows exactly six SVGs and no raw rate JSON. A requested-source
failure prevents publishing the whole set and preserves the previous cards
and their timestamps. The ledger allows public cost/billing wording while all
identifier, credential and active-SVG checks remain enabled.
