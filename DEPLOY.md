# Deploying the agent-based Clouseau (Heroku)

Checklist for standing up a fresh Heroku app running the evidence agent.

**"Nightly-only, observe-only" is out of date and has been for weeks.** The deployment this
document describes runs **nightly, beta AND release** triage (`AGENT_CHANNELS="nightly beta
release"`) and **files bugs unattended on all three** (`AUTOFILE_BUGS=1`). **Every
`daily_cap` is `null` = unbounded since 2026-09-17** (the knob is kept; a number re-arms it) --
the caps below are what each channel shipped with: nightly at
`daily_cap` 10 with `comment_on_existing: "comment"` (measured at 2.68 filings/day over 30
days); beta at cap 3 with `skip`, held from 2026-08-26 and **armed 2026-09-07** after a
fortnight of 40 held runs, 0 filed and 2 at the rung (both the QuotaManager spike a human had
already filed as bug 2069097); release at cap 2 with `skip`, the `[new in release]` title and a
tracking nomination, held 08-31 and armed 09-07 (`plans/20-release-channel-support.md`). The
**ESR channel** is declared on release's model since 2026-09-07 as one channel label for the
current ESR line (`esr153`; esr115 and esr140 ran for two hours that day and were retired), with
the family's filing policy (`channels.esr`: `skip`, cap 2, `[new in esr]`,
`cf_tracking_firefox_esr<major>` nominated) -- **and only runs where the two env vars name it**
(see "Turning the ESR channel on"). A
channel can still be held with `agent.autofile.channels.<ch>.enabled: false`, which beats the
global arm. Fenix uses the same `nightly`, `beta` and `release` channel labels, with its own
product filing policy (`agent.autofile.products.Fenix`): skip existing bugs, no daily cap.
See "Turning Fenix on" and "Fenix beta and release" below for configuration.

Several things are automated by the repo now; the rest are one-time app setup.

## Automated by the repo (no action needed)
- **DB schema** — the `release:` phase runs `bin/release.py` on every deploy
  (`models.create()` is idempotent and adds any enum value the long-lived DB is missing: the
  `lead` verdict, the ESR channel label on `CHANNEL_TYPE`, the `Fenix` product label on
  `PRODUCT_TYPE` -- `models._ENUM_ADDITIONS`; no ingestion is run).
  Until 2026-09-07 that ALTER had never actually run (it re-used a connection already in a
  transaction and the failure was logged, not raised); the first deploy carrying the ESR labels
  is the first time it matters. The same phase widens `builds.version` from VARCHAR(10) to 24
  (`153.10.0esr` will be 11 characters; `models._WIDENED_COLUMNS`). Check the release log for
  `enum CHANNEL_TYPE: added value 'esr153'` / `enum PRODUCT_TYPE: added value 'Fenix'` and
  `widened builds.version`, or `psql` for
  `SELECT enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname =
  'CHANNEL_TYPE'` (or `'PRODUCT_TYPE'`) and `\d builds`, before setting `INGEST_CHANNELS`. A
  Postgres enum label is never dropped again: adding one is the irreversible half of a switch-on.
- **`searchfox-cli`** — `bin/post_compile` fetches the pinned static-musl binary at
  build time and exports `$SEARCHFOX_CLI` via `.profile.d` (the agent needs it for
  call-graph grounding; it queries searchfox.org over the network).
- **Agent isolation** — the Procfile runs a dedicated `agentworker` (queue `agent`) so
  ~20-min triage runs never block the ingestion `worker` (queues `high default low`).
- **Cost controls** — the analysed channels (`agent.channels`, overridable per deploy-free
  env var `AGENT_CHANNELS`), one run per proto-signature cluster **per channel** (dedup),
  a per-channel `autofile.daily_cap` (all `null` = no cap since 2026-09-17: at 2 on release it
  dropped a culprit at 85 behind two lesser filings, and a capped finding is never retried; a
  number re-arms it), and a **sonnet** principal tier are all in
  `config/global.json`.
- **Ignored signatures** — `ignored_signatures` in `config/global.json`: deliberate test
  crashes (about:crashparent / about:crashcontent both sign as
  `CrashChannel::OpenContentStream`) are never selected, never rate-picked, never escalated
  and never run, whatever their numbers. The selection log records them as `ignored`.
  `ignored_signature_patterns` beside it holds start-anchored regexes for a test crash whose
  exact signature moves per build: Fenix's debug-drawer `ArithmeticException` signs with an
  R8 lambda index and line that took three spellings in 90 days, so one pattern on its
  `org.mozilla.fenix.debugsettings.crashtools.` package covers every spelling. Both lists are
  for deliberate crashes only, never a denylist for a noisy real signature.

## One-time app setup (required)
1. **Add-ons:** Heroku Postgres + Heroku Redis. (`DATABASE_URL`/`REDIS_URL` are set
   automatically; the worker handles the `rediss://` SSL params.)
2. **Config vars:**
   - `heroku config:set ANTHROPIC_API_KEY=…` — **required**; the SDK reads it from the
     env and nothing in code sets it. Without it every agent run errors (silently, since
     runs are failure-isolated) and crashstack panels stay empty.
   - `heroku config:set SOCORRO_TOKEN=…` — **required for reports.html to populate**; the
     scoring/ingestion path needs a crash-stats token. Copy it from the existing app.
     **It does NOT carry protected-data scope**, whatever this line used to claim. Measured
     2026-08-26 against the live API with the prod token: SuperSearch returns byte-identical
     columns with and without the header, and every `protected` field is *omitted* rather
     than nulled — asked for `moz_crash_reason_raw` on two crashes whose PUBLIC
     `moz_crash_reason` was populated, and it came back absent both times.
     `SuperSearchUnredacted` answers `403 … requires the 'View Personal Identifiable
     Information' permission`. So `remote_type`, `url`, `user_comments` and the `phc_*`
     fields are all unreadable here. That matters beyond provisioning: `remote_type` is the
     only field that tells a WebExtensions process from a web content process (`process_type`
     is `content` for both, and has no `extension` value), which is how bug 2066201 was
     filed against an extension API for a `webIsolated` crash. Tracked in bug 2066600.
   - `heroku config:set GITHUB_TOKEN=…` — **optional, recommended with Fenix**: a read-only
     personal token for the one GitHub request per new Fenix build that indexes
     `mobile/android/**.{kt,java}` (`java.refresh_file_index`, the tree of
     `mozilla-firefox/firefox` at the build's git sha). Unauthenticated the limit is 60 requests
     an hour PER ORIGINATING IP, and Heroku dynos share egress IPs, so the budget may be spent by
     other tenants; a token gets 5,000 an hour of its own. Without it a 403 is retried on the
     next 20-minute tick (3 requests an hour at worst) and the Kotlin frames of a Java crash keep
     resolving through the paths the pushlog already recorded (~500 `.kt` files over 8 days).
     **Lifetime at most 366 days**: Mozilla's GitHub enterprise refuses a fine-grained token
     with a longer (or no) expiry on every endpoint with a 403 that names the rule, while
     `/rate_limit` still answers 5,000 -- measured 2026-09-15 on the first token set here. A
     refused token is logged with GitHub's message and the request is retried anonymously, so
     a bad token is never worse than none; the fix is the token's expiry on GitHub's side.
   - `heroku config:set LIBMOZDATA_CFG_BUGZILLA_TOKEN=…` (or `BUGZILLA_TOKEN`) — the filer's
     API key (`clouseau-bot`). Read from the environment first because libmozdata cannot
     (`config.get_bugzilla_token`). Without it every Bugzilla write hard-fails safe and Clouseau
     is read-only whatever `AUTOFILE_BUGS` says; with it AND `AUTOFILE_BUGS=1` it files
     unattended as the header describes. "Do NOT set a Bugzilla token (observe-only)" stood here
     until 2026-09-15 and had been false since the first filing; the product-level way to
     observe without writing is a per-product hold (Fenix, below), not a missing token.
     The account is in `canconfirm` (granted 2026-09-17), so a bug it files is created `NEW`
     / ever-confirmed instead of waiting on BugBot's crash-signature rule (5 h to 3 days).
     Should the group ever be lost nothing fails: BMO silently files UNCONFIRMED and BugBot
     confirms later, as before.
3. **Scale every dyno** (only `web` auto-starts; the rest default to 0):
   ```
   heroku ps:scale web=1 worker=1 agentworker=1 clock=1
   ```
   Keep exactly **one** `clock` (multiple would double-enqueue ingestion). Both `worker`
   and `agentworker` are needed — `worker` alone never runs agent jobs; `agentworker`
   alone never ingests.
4. **First ingestion:** the clock's first tick fires ~20 min after it starts. For an
   immediate kick, run once: `heroku run python bin/init.py` (creates schema if needed +
   runs one ingestion pass).

## Mozilla sign-in (2026-09-30)

Mozilla Google sign-in unlocks withheld analyses in crashstack, codeview, bug.html and
`/api/evidence`. `tasks.html`, `dashboard.html` and `/api/spikes` require it: anonymous
viewers are redirected to sign-in, `API_WRITE_TOKEN` does not open them, and they answer 403
when sign-in is not configured. Validated ID tokens must have `hd=mozilla.com` and a verified
`@mozilla.com` email. Access expires 7 days after sign-in, regardless of cookie refreshes.
Retrigger, trigger and apply still require `API_WRITE_TOKEN`.

1. In a Google Cloud project, create an OAuth client ID of type "Web application" with the
   authorized redirect URI `https://<app host>/login/callback` (add
   `http://localhost:5000/login/callback` for local runs). An
   [Internal audience](https://developers.google.com/workspace/guides/configure-oauth-consent)
   restricts Google's authorization to the project's organization; the app also checks `hd`.
2. Set all three variables to enable sign-in:
   ```
   heroku config:set SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))') \
       GOOGLE_CLIENT_ID=… GOOGLE_CLIENT_SECRET=…
   ```
   Changing `SECRET_KEY` invalidates existing sign-in cookies. Unsetting either Google
   credential disables sign-in and session access; restoring it can re-enable unexpired sessions.

Google documents the [ID-token claims and validation rules](https://developers.google.com/identity/openid-connect/openid-connect#validatinganidtoken).

## Turning the beta channel on (plan #18)

Beta support is in the code and wired in `config/global.json` (`agent.channels` includes
`beta`; `agent.autofile.channels.beta` sets `comment_on_existing: "skip"` and a
`daily_cap` of 3). **Nothing beta happens until `INGEST_CHANNELS` says so**, and that is
one env var, no deploy, effective on the next 20-minute tick:

```sh
# ingest-only canary: beta rows appear, nothing is analysed and nothing is filed
heroku config:set INGEST_CHANNELS="nightly beta" AGENT_CHANNELS=nightly

# then, when the free output looks right: analyse beta too
heroku config:set AGENT_CHANNELS="nightly beta"
```

**Set `INGEST_CHANNELS` and `AGENT_CHANNELS` explicitly, at app creation, BEFORE the first
`bin/init.py`.** Both now FAIL CLOSED — absent or empty means *nothing*, and each logs a
warning saying so — but the ordering still matters, because `bin/init.py` calls
`update.update_all()` directly and does not wait for the clock.

This used to be the most dangerous pair of variables in the deployment, and one of them fired.
`update_all` read `os.getenv("INGEST_CHANNELS", "").split() or config.get_channels()`, so
*clearing* it — or never having set it — meant every configured channel, **including
release**. On 2026-07-06 the app was created at 10:19 UTC, deployed at 12:27:47, and
`INGEST_CHANNELS` was set at 12:45:03; the `release` `lastdate.maxdate` is 12:36:38, inside
that 17-minute gap. It cost 7,267 `nodes` rows, 20,320 `changesets` rows (61% of the table)
and 2,628 `releases/mozilla-release` patch fetches for a channel nothing could read. See
`plans/20-release-channel-support.md` §1.8. `AGENT_CHANNELS=""` was the same shape on the
money switch: it meant "no filter", i.e. triage every channel at ~$1-3 a crash, on the one
variable an operator reaches for to stop spending.

To restore the config-file value, **unset** `AGENT_CHANNELS`; do not empty it.

The two levers are different kinds of thing, which is why they are separate:

| lever | what it costs | how to change it |
|---|---|---|
| `INGEST_CHANNELS` | free (Socorro + hg reads) | env var, next tick. Absent or empty = **ingest nothing** (logged) |
| `AGENT_CHANNELS` | ~$1-3 per crash | env var, next tick (it used to need a deploy, and a deploy kills in-flight runs at ~$3 each). Absent = the config file's value; **empty = triage nothing** (logged) |
| `INGEST_PRODUCTS` | free | env var, next tick. Absent = the config's `ingest_products` (`Firefox Fenix`); **set-but-empty = ingest nothing** (logged). See "Turning Fenix on" for why it does not fail closed |
| `AGENT_PRODUCTS` | ~$1-3 per crash | env var, next tick. Absent = `agent.products` (`Firefox Fenix`); **set-but-empty = triage nothing** (logged). `AGENT_PRODUCTS=Firefox` stops the Fenix spend without a deploy |
| `AUTOFILE_BUGS` | Bugzilla writes, **global** | env var, immediate |

`AUTOFILE_BUGS` is global on purpose (a kill switch that only stops one channel is not a
kill switch). To stop beta *without* stopping nightly, drop it from `AGENT_CHANNELS`:
beta then costs nothing and files nothing.

### What to watch on the first beta days
- `tasks.html` now has a channel column — beta runs should be a small minority
  (projected ~4-6 dossiers/day against nightly's 85-120).
- `selection.html`: a new `dropped_no_users` outcome appears around each merge. That is
  the merge-day `N.0b1` build being kept out of the baseline, not a lost signature.
- The worker log at each cycle merge: `merge push at <date>: keeping N node(s),
  extracting 0 patches` (N ≈ 5,000-7,000). If that line is *absent* on a merge day, the
  merge push was patch-extracted after all — expect 3-4 hours of queue and check
  `pushlog.is_merge_push`.
- Beta filings carry `comment_on_existing: skip`, so a beta crash whose signature already
  has an open bug files **nothing** and logs `open bug N exists`. That is the requested
  behaviour ("only crashes without a bug in Bugzilla"), and it suppresses roughly 58-59%
  of beta signatures — the alternative, `file_new`, is measured at ~2.4x the volume.

## Turning the ESR channel on (plan #23)

Socorro has ONE `esr` channel; Mozilla ships several ESR lines at once (115, 140 and 153 on
2026-09-07), each from its own repository, searchfox tree and build lineage. **Only the current
line is a channel**: `esr153`, a label of its own exactly the way `release` is one label for one
repo, with the policy shared by the family `esr` (`config.channel_family`). All three lines were
switched on that evening; esr115 (Windows 7, 32-bit, security-only uplifts) spent its first tick
on 17 runs of one `OOM | large` signature and the two older lines were retired within two hours.
**Nothing ESR happens where the env vars do not name the line**:

```sh
# 1. deploy first: the release phase adds the enum label to the long-lived DB (above)
# 2. ingest-only canary: pushlog + builds + selection rows appear, nothing analysed or filed
heroku config:set INGEST_CHANNELS="nightly beta release esr153"
# 3. then analyse (and, with AUTOFILE_BUGS=1 already live, FILE)
heroku config:set AGENT_CHANNELS="nightly beta release esr153"
```

Two guards make the variables authoritative even for work already queued: `update.update`
ignores a job for a channel the deployment does not ingest, and `run_evidence_agent` does not
start a non-forced run for a channel `AGENT_CHANNELS` no longer names (both 2026-09-07, after
dropping esr115/esr140 left 36 of their jobs in the `agent` queue). Selection knobs are release's
(installs 50, protos 20, floor 50, rate path off); filing is `channels.esr`: `enabled: true`,
`skip`, `daily_cap: 2`, `[new in esr] Crash in [@ ...]`, and the crash's own line nominated for
tracking (`cf_tracking_firefox_esr153 = ?`, its own best-effort PUT). To hold it:
`channels.esr.enabled: false`.

**Rotating to the next ESR line** (153 -> 166, mid-2027): add `esr166` to `config.channels` and a
`searchfox.Repo` member, deploy, add it to both env vars. **Retiring a line**: drop it from both
env vars (the two guards above turn its queued jobs into no-ops), purge its rows, then drop the
label from `config.channels`. A Postgres enum label cannot be dropped and stays in the type; a
stored label the config no longer lists still READS (`models.CHANNEL_TYPE` is lenient on the way
out), so the order is for tidiness, not survival. The purge is one command -- a dry run without
`--yes`; it refuses a label either env var still names -- and one transaction (`builds`,
`changesets`, `uuids`, `crashstack`, `dossiers` and `verdicts` cascade from `nodes`):

```sh
heroku run -a crash-clouseau-augmented -- python bin/retire_channel.py esr115 esr140        # report
heroku run -a crash-clouseau-augmented -- python bin/retire_channel.py esr115 esr140 --yes  # delete
```

The same thing by hand, if `heroku run` is not at hand:

```sql
BEGIN;
DELETE FROM selection WHERE channel IN ('esr115', 'esr140');
DELETE FROM lastdate  WHERE channel::text IN ('esr115', 'esr140');
DELETE FROM nodes     WHERE channel::text IN ('esr115', 'esr140');
COMMIT;
```

What to watch on the first ESR days:
- `selection.html?channel=esr153`: the window is the line's own two or three builds; the first
  tick after switch-on carries the two builds of the last 30 days.
- The worker log: `Get pushlog data for esr153` against `releases/mozilla-esr153` (small: an ESR
  repo takes a handful of uplifts a cycle), one `Update builds for esr153/Firefox`.
- `tasks.html`: runs labelled `esr153` should be rare -- release-sized thresholds on a channel
  ~3% of release's volume (4k reports a week on 2026-09-07). `filed_bug` rows with
  `channel = 'esr153'`.
- ESR has no measured population rates (`sigage._POPULATION_RATES`), like release: prompts drop
  the hardware comparison. `sigtrend` refuses it, like release (rate path off).

## Turning Fenix on (plan #16)

Fenix (Firefox for Android) is included in `products`, `ingest_products` and `agent.products`.
`product_channels.Fenix` enables nightly, beta and release. Builds come from the TaskCluster
index through `buildsource` and `tcindex`. Java/Kotlin stacks use `java.packages` and ignore
reported line numbers by default (step 5); native stacks use the existing path. The Fenix
filing policy is enabled with `skip` and no daily cap, subject to `AUTOFILE_BUGS` (step 3).

1. **Deploy first, and check the enum.** The release phase runs
   `ALTER TYPE "PRODUCT_TYPE" ADD VALUE IF NOT EXISTS 'Fenix'` (`models._ENUM_ADDITIONS`);
   without it the first Fenix write (`Build.put_data`, or `ChannelDaily.upsert` from
   `sigtrend.backfill`, which runs first in `put_crashes`) raises `invalid input value for
   enum`. Look for `enum PRODUCT_TYPE: added value 'Fenix'` in the release log, or run
   `SELECT enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname =
   'PRODUCT_TYPE';`. **The label is irreversible** (Postgres never drops an enum value), and
   **`config.products` is NOT a kill switch**: that list DEFINES the enum, and editing it is a
   deploy that leaves the label and every Fenix row in place. The switches are the two env vars
   in step 2, effective on the next tick with nothing deployed.

2. **The two product levers.** Both default to the config's two-entry list; the channel
   variables fail closed. The difference is deliberate: `INGEST_CHANNELS` bought its fail-closed
   rule with the 2026-07-06 release incident above, where "absent" meant "every channel including
   one nobody could read". Here the list is `Firefox Fenix` and the danger runs the other way: a
   deploy that introduces a lever must not stop DESKTOP ingestion or triage for a tick because
   nobody set a new variable first. Set-but-empty still means NOTHING, with a warning, so each is
   a real kill switch:

   ```sh
   heroku config:set AGENT_PRODUCTS=Firefox       # stop the Fenix SPEND: next tick, no deploy
   heroku config:set INGEST_PRODUCTS=Firefox      # stop Fenix INGESTION too (builds, uuids, selection)
   heroku config:unset AGENT_PRODUCTS INGEST_PRODUCTS   # back to the config's "Firefox Fenix"
   ```

   As with the channel variables, `run_evidence_agent` re-checks the product before a non-forced
   run and `update.update` refuses a (channel, product) pair the deployment does not ingest, so
   dropping Fenix from a variable turns its already-queued jobs into no-ops.

3. **Filing: ARMED at `skip`, cap 2** (`agent.autofile.products.Fenix`, a per-product overlay on
   nightly's policy; `AUTOFILE_BUGS` stays the global switch). It shipped HELD
   (`enabled: false`) on 2026-09-15 afternoon -- plans/16 §11.4: ~40% of Fenix changeset authors
   cannot be needinfo'd and Clouseau would out-file the organic `Firefox for Android` rate ~15x
   -- and Calixte armed it the same evening, when the first tick's first culprit
   (35e32be2, `nsTSubstring<T>::Truncate | gfxPlatform::ReportTelemetry`, 85, second opinion
   corroborated) declined with `autofile held for product 'Fenix' (triage-only)`. To hold it
   again: `enabled: false` in that entry and a deploy. A product hold binds the ordinary filer,
   the spike filer (the sweep SKIPS a held product -- an escalation exists to file) AND `POST
   /api/tasks/trigger` with `file_bug: true`, and its declines are recorded on the dossier with
   the product, so they can be counted. KNOWN VENUE GAP, desktop's too: `resolve_product_component`
   adopts the regressor bug's own component first, so that first culprit's preview reads
   `Data Platform and Tools :: Monitoring & Alerting` (bug 1879888 is a telemetry-metric bug)
   where `Core :: Graphics` is meant; the `moz.build` `BUG_COMPONENT` rung is the fix (memory
   `filer-component-unresolved-out-of-retention-candidate`).

4. **What to watch on the first Fenix days.**
   - `tasks.html`: a Fenix run shows `N` with `fenix` under it in the Ch. column and the tooltip
     leads with the product; Firefox stays the bare letter. Projected ~11-12 native pairs a day
     plus a few Java ones (`thresholds.protos` 5 for Fenix; the proto-cluster dedup is per
     product, so a signature both products crash on costs one run per product).
   - `selection.html?product=Fenix` (the page has a product select) and `/api/spikes?product=Fenix`.
     Two outcomes are new for every product: `no_stack` (an `EMPTY: *` signature, declined before
     the spike test) and `no_protos` (a kept pair that yielded no proto/uuid).
   - The worker log: `Update builds for nightly/Fenix`, the `firefox-ci-tc.services.mozilla.com`
     index requests (one namespace POST per day, a GET per leaf) and, for a build whose task gave
     no revision, hg-edge `json-pushes` in a two-second window. A cold `builds` table pays the
     30-day lookback once (~30 POST + ~150 GET); after that, from the newest Fenix build minus a
     day. A 404 leaf is "not a CI APK" and no row, not an error.
   - The "N% worth investigating" badge is BLANK on a Fenix verdict
     (`agent.calibration.products.Fenix: {}`): the table was fit on desktop nightly and says
     nothing about Android. A number there is a bug.
   - `uv run python bin/audit_products.py`, once: CHECK 2 lists Fenix as `ours
     (config.products)` and only Focus/ReferenceBrowser (MozillaVPN at `--days 180`) as unmapped.
   - Expected, not a stall: `lastdate` is keyed by channel only, so Firefox nightly and Fenix
     nightly share one ingestion clock row; `cpu_info` is `unknown` on 40% of Fenix reports, so
     the hardware-noise prong says nothing there; `sigage` has no Fenix population rates.

5. **Java stacks and the line-number pref.** Fenix's JVM crashes carry a `java_stack_trace`
   whose line numbers went through R8's obfuscation map: `Keystore.kt:269` of the motivating
   crash is a KDoc comment line. `java.trust_line_numbers` in `config/global.json` (a top-level
   `java` block, because `java.py` runs on the INGESTION path) is `false`: frames carry
   `line_trusted: false`, scoring falls back to file/method matches (`Changeset._fuzzy_score`:
   new file 10, method 8, file 5), the stack hash uses file + function instead of the line, the
   prompts say the lines are R8-remapped, and `crashstack.html` shows the line as `~269` with the
   reason on hover and links the FILE (no `#l` anchor, no `&line=` on the codeview link). `true`
   restores line-proximity scoring, line citations and the anchors everywhere -- a config edit
   and a deploy; the flag is derived at read time, so history is relabelled consistently. Our
   packages are `java.packages` (`org.mozilla.`, `mozilla.components.`, `mozilla.appservices.`,
   `mozilla.telemetry.`). Without a `json_dump`, Java stacks with no frames in these packages
   are retained only when off-stack analysis is enabled.

## Fenix beta and release (2026-10-20)

`product_channels.Fenix` includes `nightly`, `beta` and `release`. `tcindex` reads the
`mobile.fenix-beta` and `mobile.fenix-release` leaves on `mozilla-beta` and `mozilla-release`.

- **Selector.** Beta uses Fenix nightly's settings except `min_build_installs: 3`.
  Release sets `installs`, `floor`, `real_installs` and `protos` to 20, `history_days` to 42,
  and `min_build_installs` to 15.
- **Rate.** `sigtrend` collects beta, but excludes release. Rate-based selection is disabled
  on both (`rising_per_day: 0`).
- **Filing.** The Fenix overlay sets `comment_on_existing: skip` on both channels.
  Release inherits `[new in release]` and tracking nomination; actionable filings omit both.
  Filing requires `AUTOFILE_BUGS=1`.
- **Index scans.** A cold builds table uses the configured 30-day lookback. Later ticks start
  at the later of that bound and one day before the newest stored build.
- **Controls.** `AGENT_PRODUCTS=Firefox` excludes Fenix from automatic triage and spike sweeps.
  Remove beta or release from `product_channels.Fenix` and deploy to stop new ingestion for
  that Fenix channel.

Watch the worker log for `Update builds for beta/Fenix` and `release/Fenix`, and
`selection.html?product=Fenix` for beta and release rows.

## Actionable filings (a crash worth filing, no regressor claimed; 2026-09-17)

The principal has a third positive verdict, **`actionable`**: what fails and where is ESTABLISHED
(a cited source line and the condition that fires it) in code that is ours, the code's owner is
known, and NO changeset is claimed as the cause. Its `candidate` is the failing code's ORIGIN by
blame -- how the owner and the product::component are found -- and is accused of nothing. Born
from crash `0015b3bf` (release 155.0.1, `CheckLogMessage::~CheckLogMessage`, 75-day-old
signature, 110 installations): two runs on the same evidence said culprit 85 then abstain 25,
because neither box fit. Schema `agent/schema.py::Decision.actionable`; DB enum value added at
startup by `_ensure_enum_values` (`_ENUM_ADDITIONS`).

**What it files** (`report_bug.build_actionable_comment`): `Crash in [@ sig]` with no `[new in
release]` prefix and no tracking nomination (both say "new regression"), keyword `crash` only, no
`regressed_by`; the crash link, reason, frames, volume, "This signature has been reported since
build X (date), N days before the build above.", then **"This bug looks actionable because:"** +
the verdict's mechanism statement, whole, + "The failing code comes from <changeset> (bug N) by
:nick." (the consistency claim stays in the dossier for audit; age and volume already have
deterministic lines in the bug), the mechanism's code references,
":nick, can you have a look please?" (the origin's author, verified account) and the provenance
footer. Nothing about what the crash is NOT: no skeptic block, no "Starting point", no "% worth
investigating".

**Gates of its own** in `bugzilla_apply.autofile_bug`, besides the ordinary ones (`min_confidence`
70 = `probable`, `verdicts`, `already_filed_for_signature` as a full stop, fixed-after-build,
known-on-train, security venue):
- a real POPULATION: distinct installations on the analysed build and later >=
  `spike.real_installs` (nightly 3, beta 6, release/ESR 50; Fenix nightly 3) -- the spike path's own
  bar for filing on volume alone, read off the same Socorro aggregation the bug's volume sentence
  quotes. Measured on the last 21 days of cited-mechanism `pre_existing` abstains: nightly median
  ONE installation (6 of 62 clear 3), release all >=50 -- the floor bites on nightly and is free
  on release;
- NO open same-application, non-meta bug on the signature, whatever `comment_on_existing` says:
  an open bug means someone can already act. Decline reads `open bug N exists; an actionable
  crash is filed only where no bug is`. A stale open bug may get a comment instead (see
  "Stale open bugs and the actionable decline").
Upstream, the age gate flips sign for it: an origin that landed AFTER the signature was first
seen is not the origin -> `pre_existing` abstain (`actionable_origin_postdates_signature`). The
blind second opinion is not bought for it (`skipped_actionable`); no calibrated probability is
published (the badge shows the rung).

**To hold it**: take `"actionable"` out of `agent.autofile.verdicts` (a channel or product overlay
may narrow the list on its own); the verdict still shows on crashstack.html as ACTIONABLE with the
decline reason. **Expected stream**: ~2/week on nightly, <=1-2/day on release before the open-bug
rule (83 runs / 48 signatures in 21 days). Read the first week with `verdicts.verdict =
'actionable'`, `filed_bug`, and `filing_declined.skipped` LIKE `'%actionable floor%'` /
`'%filed only where no bug is%'`. `Feedback.classify` scores these `unknown` / `crash_invalid`
only (no regressor claim to confirm); a resolution-based "useful" bucket is a follow-up.

## Bucket filings on a signature a [meta] tracker holds (2026-09-18)

A signature an open `[meta]` bug carries in `cf_crash_signature` is a CATCH-ALL: for a shutdown
hang it is the main thread's wait, and every cause under it -- a different pool thread's work in
each report -- shares it. The people who own those (bug 1866944 for `nsThreadPool::
ShutdownWithTimeout`, 1633342 for necko) bucket the reports by the awaited thread's stack and file
one bug per bucket that BLOCKS the tracker, WITHOUT the signature (:jstutte, bugs 2073349 c1 and
2069191 c5). The filer used to see the tracker, call it "not a venue", and file a new
signature-titled bug beside it. Now, on such a signature:

- the analysis is handed the AWAITED WORK: the thread the spin-loop stack names, with its frames
  (`hang.awaited_summary`, prompt fact `AWAITED WORK`, dossier key `hang_awaited_work`), and an
  `actionable` verdict whose cited mechanism is only the wait code becomes a `pre_existing`
  abstain (`hang_wait_not_actionable`);
- an `actionable` verdict on such a hang is ROUTED BY THE AWAITED WORK: its `candidate` is the
  blame of the awaited thread's work frame (`hang.awaited_origin`, seed key `hang_awaited_origin`,
  one to three hg annotates), whatever changeset the model named (kept as `hang_model_origin`);
  the bug's component and the needinfo follow from it -- Suggest lands in Application Services ::
  General on adw, CUPS in Toolkit :: Printing on emcdonough, as :jstutte routed by hand. The age
  gate's actionable flip is waived for it (`hang_bucket_age_waived`): the signature's first-seen
  is the catch-all's clock, not the bucket's. The bug says "was last changed by", because blame on
  vendored code is the vendor bump;
- a NEW bug is a BUCKET bug or nothing: titled from the awaited thread as `<work> blocks <pool>
  shutdown inside <call>`, never from model-authored `verdict.title` or claim prose; no
  `cf_crash_signature`, `blocks` the tracker(s) and `clouseau`, opening with "Bucket of bug N,
  filed without the signature"; with nothing deterministic to name the bucket the filer declines
  (`skipped: signature is held by [meta] bug N; the verdict names no bucket`);
- one bug per BUCKET, not per signature: a prior filing of ours stops a new one only when its
  recorded `bucket` (the awaited thread's key: `<work> | <call>`, the same on every platform) is
  the same or unknown. ONLY THE KEY IS AN IDENTITY: a bucket with no key (a non-hang) is one bug
  per signature, because its title is the model's sentence and two runs write two of them; the
  title only decides whether our own bucket bug is the venue for a same-titled spike;
- the spike filer does the same with a grounded analysis, and posts a spike it cannot name as a
  comment on the tracker (mode `spike_comment`, `venue_kind: meta`, no needinfo): the volume is
  signature-level information and the signature lives there.

Check after a deploy: the first bucket filing's `filed_bug` carries `bucket_title`, `meta_bugs`
and (on a hang) `bucket`; the created bug has an empty crash-signature field and the tracker in
its blocks list.

BEFORE THAT, THE BACKFILL. The three filings made before bucket bugs existed have no identity,
and an unknown identity matches every bucket -- so 2073349 (pool-shutdown family), the spike
filing behind 2071528 and 2069191 (necko's family) stop every new bucket on the two families
that matter most, the unfiled Linux CUPS bucket included. `bin/backfill_bucket.py` re-reads the
one report that CREATED each bug and writes its key and title to every ledger row for that bug;
comments never define another identity (2071528 later received an incorrectly routed
`nsSegmentedBuffer` spike comment). 2069191's socket thread was idle, so it gets the bug's own
summary as title and no key:

```
heroku run -a crash-clouseau-augmented -- python bin/backfill_bucket.py --bug 2073349 --bug 2071528 \
  --bug 2069191 --title "2069191=Socket thread priority event queue (TRR events) could starve regular even processing during shutdown"
# read the report, then the same line with --apply
```

Cleanup owed on BMO from before: 2069191 still carries the signature and the `topcrash` keyword
BugBot added for it (Jens moves both to the tracker, as on 2071528).

### Two more hang shapes: an exited awaited thread, a running main thread (2026-09-21)

Bugs 2073276 and 2074041 exposed two missing shapes:

- On Windows, `_PR_NativeRunThread` at the report's `pruthr.c:435`, without a run-loop frame, is
  the post-`startFunc` join-wait path. It is recorded as `exited_thread`, not an idle worker. This
  inference does not apply to pthread `_pt_root`.
- When no awaited thread is named, `hang.main_work` records the sampled main-thread prefix above
  recognized shutdown control flow. Generated IPDL dispatch glue is excluded. The title describes
  where the sample occurred; it does not claim that one sample proves the cause of the timeout.

Both shapes route by blame of the sampled main-thread work when available. The wait gate now
recognizes more shutdown-control-flow paths and uses line proximity when work and control flow
share a file. Awaited work under a broad path such as `ipc/glue/` remains eligible.

Nothing to configure. The `shutdown-hang` archetype row gains two sentences and its previous
fingerprint is in `_SUPERSEDED`, so `bin/release.py`'s seed upgrades an untouched prod row.
After deploy, verify an applicable dossier contains `hang_awaited_work.main` or `exited_thread`.

## A fresh origin waives the actionable installation floor (2026-09-22)

An `actionable` verdict can now pass the `spike.real_installs` floor on recent origin timing.
`agent.autofile.fresh_origin_days` defaults to 14; `0` or `null` disables the waiver. This is a
policy default, not a calibrated cutoff.

The age gate records `corroborations.actionable_origin_age` =
`{landed, days_before_build, predates_signature}` when it reaches the actionable timing check
and has a landing date, crash build date, and at least one parseable first-seen build. Earlier
returns still apply, including a disabled age gate and the awaited-work hang exemption.

`report_bug.fresh_origin_days` requires the recorded age (rounded to 0.1 days) to lie in
`[0, fresh_origin_days]`, `predates_signature` to be true, and neither
`signature_novelty_unreliable` nor `signature_rename_suspected` to be set. The first-seen
comparison uses all parseable values from the gate's windowed/family history,
`SignatureFirstDate`, and the unfloored all-channel history. It compares build timestamps,
not report dates, and does not prove the candidate introduced the crash.

The filer and bug comment share this eligibility check. Unknown installation counts still
decline, and all other filing gates remain in force. The page displays the timing facts;
its supporting chip alone does not establish waiver eligibility.

After deployment, inspect `actionable_origin_age` and the `actionable floor ... waived` log
entries. The behavior is covered in `tests/test_actionable_verdict.py`.

## Confirmed actionable floor waiver (2026-10-08)

An eligible `actionable` crash gets `floor_waiver="pending"` in the filing dry run so it
can reach confirmation below `spike.real_installs`. A kept confirmation records the comparison
in `publish_confirmation.floor_waiver`. Two `actionable` passes can agree on the origin node
(`agreed`, first 12 characters ignoring case) or cite nearby lines in the same file
(`same_line`). All other outcomes record `disagreed`.

Agreement alone cannot waive the floor when all three conditions hold (bug 2107930).

- The final verdict does not establish how the failing state arose (`state_origin` differs
  from `reachable`).
- The failing code is older than `unexplained_origin_min_days` (365 days).
- Across at least `scattered_address_min_reports` (5) reports, the most common fault address
  accounts for less than `scattered_address_max_share` (50%).

Setting any threshold to `0` or `null` disables the rule. Missing data or incomplete counts
across related signatures preserve the waiver. For a single signature, the most common
address must stay below the threshold even if every omitted report belongs to it.

Replay 2026-12-19 on the 28 unreachable new bugs since 2026-11-13: all three positives were
filed only by agreement and stay filed, by recent origin (2101870 at 29 d, 2107093 at 14.5 d)
or one dominant address (2096331, 10/10 at `0x8`). Refusing the waiver for every unreachable
state would have lost all three. Blocked: 2107930, 2095356 (INCOMPLETE), 2099562 (silent),
2101692, 2106912 (called fake) and 2107065 (DUPLICATE).

Hangs, OOMs and stack overflows are excluded from this waiver, including Java
`OutOfMemoryError` and `StackOverflowError` in the signature's exception class or exception
chain. Skipped or failed confirmations grant no confirmation waiver. The existing fresh-origin
waiver and recent-channel fallback remain available; other filing gates still apply.

Tests: `tests/test_actionable_population.py`, `tests/test_autofile.py` and
`tests/test_orchestrator.py`.

## Confirming verdicts below the filing threshold (2026-10-08)

When `agent.llm.publish_effort` is set and differs from the principal's effort, eligible
verdicts in `[agent.autofile.confirm_min_confidence, min_confidence)` (default `[50, 70)`)
are planned at `min_confidence`. Confirmation still requires a publishable dry run and
enough job time. Filing uses the resulting verdict's actual confidence.

Verdicts lowered by gates are excluded from this increase. A decline planned at higher
confidence is retried at the actual confidence to preserve incomplete-fix filing.
`publish_confirmation.planned_confidence` records the temporary value.
Set `confirm_min_confidence` to `null` or `min_confidence` to disable the increase.

Tests: `tests/test_orchestrator.py`, `tests/test_second_opinion_fold.py` and
`tests/test_corroboration_registry.py`.

## Stale open bugs and the actionable decline (2026-10-04)

`agent.autofile.wake_stale` controls comments on open bugs for `actionable` crashes:
`off` declines (code default), `shadow` records a preview, and `comment` posts (shipped).
The normal filing gates still apply; this setting overrides `comment_on_existing`, including
`skip`, only on the actionable path.

`bugzilla_apply._wake_stale_bug` targets the most discussed open same-application, non-meta bug
when:

- all such bugs pass the `wake_stale_days` threshold (default 15). Activity is the last
  anonymously visible comment whose creator does not match `_is_automation` (`bot@` or a
  `.tld` suffix), falling back to comment 0;
- none has a comment with `clouseau` in the creator login or the repository URL in its text;
- no memory-safety signal is recorded, the origin bug is public if its ID is known, and
  disclosure screening leaves no recognized nonpublic bug reference in the comment;
- the target component's triage owner passes the account check, including verification.

The comment includes the activity date, actionable analysis, and triage-owner ask, without
requests to resolve the bug. When `needinfo` is enabled, pending flags must be readable; an
existing request to the owner is preserved. A new flag, when needed, shares the comment's PUT.

The wake tries the assignee first, then the origin author, then the triage owner. The author
must pass the activity checks, and the changeset must have landed no more than
`agent.autofile.wake_author_days` days before the crash build (90 by default).
`0` or `null` disables the age check.

Every wake requires a positive `agent.comment_novelty` verdict, including when adding needinfo.
A confirmed rate or build-day spike bypasses the check, which excludes crash statistics,
and is recorded as `wake_stale.spike`. An unavailable spike lookup falls back to the novelty
check; a failed novelty check declines the wake.

Success records `filed_bug` with `mode: comment_on_existing` and `wake_stale` for deduplication.
Eligibility failures and shadow previews appear in `filing_declined.wake_stale` and on
crashstack.html; write failures record `filing_error`. Set `wake_stale` to `off` or `shadow`
to stop posting.

## Recent counts on every channel and the triage-owner ask (2026-10-05)

An `actionable` crash below the installation floor, without a fresh-origin waiver, can pass
on recent counts: any channel of its product must meet its own `spike.real_installs`.
`agent.autofile.population_days` defaults to 30; the window starts at UTC midnight that many
days ago. Beta/aurora and ESR labels are merged by summing counts and installation estimates.
A failed read declines. Other filing gates, including `wake_stale` eligibility, still apply.
Comments include these counts when they add another channel or exceed the existing counts
(which cover builds at or after the crash build on its channel).

For an origin older than `agent.autofile.author_active_days` (365) at build time, or of unknown
age, an absent author account or no recent public component comment permits routing to the
triage owner. Failed activity/owner reads or no verified, askable, different owner keep the
current requestee. The comment retains author attribution; restricted bugs CC the requestee.

Both windows are policy defaults; `0` or `null` disables the respective rule.
Tests: `tests/test_actionable_population.py`. After deploy, check `passed on ...` logs and
the resulting filings.

## Actionable filings on a channel-wide rise (2026-11-03)

`agent.autofile.onset` can waive the actionable installation floor when a channel has at
least 5 reports from 5 installations in 24 hours and 5 times its busiest earlier UTC day
in a 28-day baseline. Counts span builds and end at the start of the current UTC hour.
These thresholds are configurable; `null` disables the rule. Recent population counts
must be readable and contain enough installations to attempt the onset lookup.

Failed lookups do not waive the floor. Bug comments include the rising channel's counts.
Tests: `tests/test_actionable_population.py`. Check `passed on a sudden rise` logs.

## OOM aborts and the `actionable` verdict (2026-09-21)

Bug 2073760 filed a `Zone::New` OOM-unsafe abort as actionable. :iain closed it WONTFIX and noted
that the report did not identify useful work beyond the OOM. In contrast, bug 2071557's recorded
large request led to a patch four hours after filing, re-landed the same day and later uplifted to
beta and ESR153. On bug 2073879, :jstutte verified a local `BigBuffer::TryAlloc` change and audited
its eight callers; :nika agreed that switching the caller looked reasonable.

`orchestrator._apply_oom_gate` now changes only `actionable` verdicts to
`resource_exhaustion` when any of these holds:

- the signature class is `OOM | unknown` or `OOM | small`;
- `moz_crash_reason` starts with `[unhandlable oom]`;
- the class is `OOM | large`, no allocation size was recorded, and
  `JSLargeAllocationFailure` is `Reporting`;
- the class is `OOM | large` and the `NS_ABORT_OOM` caller is listed in
  `utils.OOM_SIZE_NOT_REQUEST`.

Socorro checks `Reporting` before `OOMAllocationSize`, so `large` need not imply a recorded size.
The listed caller, `IPC::ParamTraits<JSStructuredCloneData>::Read`, passes `length - read`
to `NS_ABORT_OOM`: unread payload bytes. Its `BufferList` segments are 4,096 bytes
([source at the crash revision](https://github.com/mozilla-firefox/firefox/blob/7a5e8543fe65f07ff596d5b26c77419ded8f8fdd/ipc/glue/SerializedStructuredCloneBuffer.cpp#L52-L60),
[bug 1843374 comment 1](https://bugzilla.mozilla.org/show_bug.cgi?id=1843374#c1)).
[Bug 2074622](https://bugzilla.mozilla.org/show_bug.cgi?id=2074622) was filed on this caller
and closed WONTFIX. Triage annotates its recorded size. The gate stores `{kind, reason, memory}`
in `corroborations.oom_not_actionable`, adding `site` when the caller rule triggers.
`tests/test_oom_gate.py` covers these rules; leads and strong-evidence verdicts are unchanged.

Ordinary triage and the spike report tool now expose the allocation-size and memory annotations.
`available_page_file` is described as available commit space; a small
`total_virtual_memory` value is reported without inferring process architecture.

For actionable filings, `report_bug.build_actionable_comment` publishes the cited mechanism but
not the consistency claim or its citations. Age and volume already have deterministic lines, and
the full dossier retains consistency for audit. Actionable bucket titles likewise come only from
the deterministic awaited-work title, not model-authored claim text.

The gate is unconditional. Monitor `oom_not_actionable` corroborations and the log message
`actionable verdict with unsupported OOM evidence` after deployment.

## Java OOMs and framework-only Java stacks (2026-10-20)

`OFFSTACK_ENABLED=1` retains Java stacks with no frame in `java.packages` when `json_dump` is
absent. Java prompts include class and method names; Java stack hashes include them even when
line numbers are trusted, since framework frames have no resolved filename.

`utils.is_oom_crash` recognizes Java `OutOfMemoryError` by signature or `java_exception`.
The Java OOM branch of `_apply_oom_gate` changes `actionable` to `abstain` /
`resource_exhaustion`, recording kind `unknown` in `oom_not_actionable`.

## Old signatures in engine code (2026-10-19)

The hot-engine gate suppresses a crash when:

- the first frame with a source file matches `agent.hot_engine.paths` (default `js/src/`);
- the signature predates the crash build by more than `sigage.NEW_SIGNATURE_DAYS`;
- the crash is not an OOM and `_frequency_regression_reasons` is empty;
- `sigtrend.rate_unchanged` returns true and `_spike_reopens` finds no spike.

Unknown rates or spike lookups leave the crash unsuppressed. Rate checks require channel
coverage; release and ESR are unsupported. At least `sigtrend.MIN_INSTALLS` installations
after a silent baseline count as a change.

Before triage, eligible crashes receive a zero-cost abstain unless an incomplete fix may file.
Forced runs bypass this shortcut; the same suppression predicate also runs after triage.
`hot_engine_suppressed` blocks filing and is excluded from cluster deduplication so later
crashes can recheck the rate. The verdict uses `abstain_kind: hardware` as a policy classification.

Set `HOT_ENGINE_GATE_ENABLED=0` to disable the gate. Pre-run decisions record
`decided_before_run: hot_engine_gate`.

### Hold-out and review (2026-10-20)

`agent.hot_engine.holdout_percent` (default 10, env `HOT_ENGINE_HOLDOUT_PERCENT`) selects a
UUID-hashed sample of pre-run suppressions for analysis. The brief explains the gate decision;
normal gates, confirmation eligibility and repeat cooldown still apply. Forced retriggers
are excluded from sampling.

Before filing, `hot_engine_holdout` saves the verdict summary and `would_publish` dry-run action
(`null` for declines or unavailable plans). The pre-run gate's abstain then replaces the verdict,
so hold-outs never file. Suppressions are recorded in `hot_engine_audit`, independently of dossier
retention. For a monthly report:

```
heroku run -a crash-clouseau-augmented -- python bin/hot_engine_audit.py --days 31
```

The report lists non-abstain hold-out verdicts in the window and bugs fixed or filed in the
window after their signature's first recorded suppression.

## Affected versions on a bug we file (2026-09-18)

Relman feedback, relayed by Calixte: "Could clouseau set the affected versions automatically?
That would help relman a lot to surface these bugs." Release management finds bugs through the
per-train status flags, and ours carried none until somebody set them by hand. Now every NEW bug
either filer creates -- culprit, lead, actionable, bucket, spike; every channel and product --
gets `cf_status_firefox<major> = affected` for:

- the crash's own version (the preview states it, `status_flags`; `cf_status_firefox_esr<major>`
  on an ESR line), and
- every other LIVE train Socorro shows the signature on (`sigage.affected_trains`: one version
  facet over 60 days, kept to the majors product-details says are on nightly/beta/release and the
  two ESR lines -- a stale 150.0 install reporting once is not a train). A bucket bug states its
  own train only: the catch-all signature says nothing about which trains have THAT cause.

`affected` only. BugBot's `regression_set_status_flags` derives other values from `regressed_by`
and leaves any value other than `---` unchanged. A comment on an existing bug touches no flag.

**In the create, since 2026-09-20.** Previously each train field used a separate PUT; bug
2073874's history shows the create followed by `blocks` and two status-field changes. Now
`_train_flags` adds the tracking and status fields to the create POST. BMO's TrackingFlags
create hooks remove known tracking fields before inserting the bug, then write only active
fields visible for its product and component. A known retired or invisible field is therefore
silently omitted. An unknown field name instead fails validation before insertion with HTTP 400,
code 53. `_create_bug_keeping_the_bug` retries a rejected create without train fields and, if
needed, without needinfo; `_put_train_flags` then attempts each removed field separately.

**Relations in the create (2026-09-20).** `blocks` and `regressed_by` now ride the create.
`Bugzilla::Bug::_check_relationship` keeps them on entry only for an account with `editbugs`.
Create also checks access to every related bug; update permits an `editbugs` account to add a
bug it cannot see. On a 4xx, the retry ladder removes `regressed_by`, then `blocks`, then train
fields, then needinfo. Callers restore removed relations by PUT. BMO logs create-time relations
only on the related bugs, not on the new bug.

Before creating a bug, `_can_create_relationships` reads `groups` from authenticated `GET
/rest/whoami` and caches the result per token. Without `editbugs`, or if the lookup fails, the
relations go by PUT instead. This avoids treating BMO's silent omission as success.

Check after a deploy: verify the actual fields on BMO. `filed_bug.status_flags` records fields
submitted in a successful create or fallback PUT, not a BMO readback. `status_flags_failed`
records fallback PUTs that raised. The bug history should have no separate post-create
per-train changes unless the combined fields invoked the fallback. `bug_end_of_create` inserts
create-time tracking flags without `LogActivityEntry`, so verify the field itself. For example,
bug 2073887 has `cf_status_firefox158 = affected` but no matching history entry.

## Claude Opus 5.5 configuration (2026-09-23)

`config/global.json` sets `claude-opus-5-5` at effort `medium` for the triage principal and five
roles, the second opinion when enabled, and the spike investigator. The investigator's configured
fallback remains `opus` (Opus 4.8). The previous config selected Sonnet 5 at `high` for the
principal, Haiku 4.5 for three roles, Sonnet 5 at `medium` for two roles, Opus 4.8 at `high` for
the second opinion, and Opus 5 at `xhigh` for the investigator.

The SDK requirement is 0.2.158, which [bundles Claude Code 2.1.280](https://github.com/anthropics/claude-agent-sdk-python/blob/v0.2.158/CHANGELOG.md).
The previous lock used SDK 0.2.134 (Claude Code 2.1.226). These versions establish what was
bundled, not the first CLI version to support the model. No one-off dyno transcript or crash
replay output is retained in this repository.

### Confirming pass before publishing (2026-10-06)

Before a confirming pass, the orchestrator checks local filing eligibility and calls
`autofile_bug(dry_run=True)`. The dry run performs filing checks up to a decline or the first
screened Bugzilla write, without writing to Bugzilla or recording filing results in the DB.
`publish_confirmation.plan` records its result; `would_publish` names the planned action.
A decline or planning error prevents filing for that run. Screening errors are recorded after
the analysis is persisted.

A publishable plan permits a second pass at `agent.llm.publish_effort` (currently `high`).
`null`, or an effort equal to the principal's, disables confirmation. A successful confirmation
replaces the first result and adds its reported usage; `publish_confirmation.first_pass` keeps
a summary of the first pass. A failed confirmation retains the first result.

Planning and confirmation each require at least half the running job's time to remain. If either
check fails, `publish_confirmation.skipped` records the reason and the first result is retained.
The configured job timeout is 3600 s; queued jobs retain their own RQ timeout. A caught RQ timeout
during planning or confirmation sets `publish_confirmation.withheld`. The caller persists the
result and declines filing when withheld or when less than 600 s remain. Otherwise, filing uses
the retained result unless planning already declined it. `max_cost_usd_per_crash` is checked
per triage pass, and exceeding it sets `over_budget`.

[Anthropic's model documentation](https://platform.claude.com/docs/en/models/opus-5-5/overview)
confirms the model ID, $4/$20 per million input/output tokens, always-on thinking, and the
restriction on forced tool use. Classifier declines can return
[`stop_reason: "refusal"`](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback);
CLI handling remains unverified here. After deploy, check errors, abstains, and per-run cost;
`max_cost_usd_per_crash` only logs a warning.

## Bug-comment facts in the triage brief (2026-10-04)

`agent.bug_comments.enabled` is off by default; `BUG_COMMENTS_ENABLED` overrides it.
After claiming a run, the reader downloads comments for at most `max_bugs + 2` of the
signature's open same-application, non-meta bugs, by most recent change. The existing
`_is_ours` and `_is_automation` heuristics filter comments; pulsebot is exempt from the latter.
Up to `max_bugs` bugs with a kept comment after comment 0 are selected by newest kept timestamp.

The reader is configured without built-in tools or explicit MCP servers. `included` prioritizes
comment 0 if kept, then the newest comments, within each bug's share of a 40,000-character
comment-block budget. The parser accepts only citations to included comments, retains at most
`max_facts` facts per bug, screens links with `links.screen` and caps fact text at 240 characters.
The triage brief labels these summaries as unverified. The second-opinion and spike prompts
do not include this section.

The dossier stores reader output and cost in `bug_comment_facts`; that cost is excluded from
the run's `cost_usd`. Reader errors are caught before triage.

## Fault addresses across reports in the triage brief (2026-10-19)

For memory-access reports without a MOZ_CRASH reason, seed building batches three SuperSearch
queries over the signature and its frame variants or spellings. Queries filter by product,
CPU architecture when known, and `agent.signature_family.days`, across all channels.

Separate queries count reports at the indexed address and below 0x10000; a facet lists up to
100 addresses per name. Both briefs show the split and up to 16 addresses, marking incomplete
facet counts as lower bounds. If the indexed and stackwalker addresses differ, both are shown.
The guidance asks what share of reports the mechanism explains; spread alone does not lower
confidence or require abstention.

Counts are diagnostic only, stored in `corroborations.fault_address_population`.
`SIGNATURE_FAMILY_ENABLED=0` disables these queries. Reports without a padded indexed address
or populations with fewer than two reports produce no brief section.
Tests: `tests/test_fault_address_population.py`.

## Links in Bugzilla writes (2026-10-04)

`bugzilla_apply._post_comment`, `_put_bug` and `_create_bug` screen links against
`links.ALLOWED_HOSTS` and `links.ALLOWED_GITHUB`. Matched disallowed bare URLs become
`(link removed)`; inline links keep their labels and reference definitions are dropped.
Screening includes code spans and blocks, but excludes bare email and mailto addresses.

For creates and updates, `links.screen_fields` screens strings in nested dictionaries and
lists, preserving `cf_crash_signature`. Nonempty `url` and `see_also` values must pass the
allowlist check; `remove` entries are exempt.

After any applicable disclosure check, comments and descriptions are checked using
`/rest/bug/comment/render`. BMO decodes entities and Markdown escapes that the text screen
leaves intact (confirmed with live render requests on 2026-10-04). Request failures, missing
HTML and disallowed rendered links refuse the write. The rendered-link check ignores mailto
links and targets without a scheme, `//` or `www.` prefix after backslash normalization.
Previews do not apply this screening.

## Spike escalation (a real spike files a bug, culprit or not; plan #22)

Since 2026-09-07 a REAL spike — not `0 → 1`: the channel's crash floor, several distinct
installations, 3x the loudest of the preceding build-days AND of the signature's own builds over
the 21 days before (`spike.history_days`, read from Socorro per judgement; unreadable = not a
spike — added 2026-09-08 after bug 2070317 was filed on a one-build zero baseline), and a Poisson
excess at the crash-spikes dashboard's `major` alert rate (`crashclouseau/spikes.py`) — that the
ordinary triage did not
file gets one **Claude Opus 5.5 run at effort medium** (`agent.spike_escalation`) and a bug on
**every triaged channel**, the per-channel culprit-filing hold notwithstanding. The bug leads
with the volume; the investigator's analysis follows only where it grounded its claims in tool
reads. An open bug on the signature gets it as a comment; so does a bug we filed ourselves that a
human restricted or that was resolved FIXED after the spiking build (the spike is on builds
without the fix), and anybody's bug fixed after the build; otherwise a new bug. An APPEARANCE (`...0, 0, 0 -> 50`, no earlier report on the channel) carries the channel's
title mark — `[new in release]` on release, `[new in esr]` on ESR; a rise of an old signature does not. Rows land in `spike_escalations` (created by `_ensure_tables` on the release phase);
`GET /api/spikes` lists them, and `tasks.html` has a "Spike escalations" section above the
triage runs (status, the spike in numbers, the investigator's assessment, the bug and how it was
filed: `new` / `cmt` / `triage` = the ordinary triage had already filed it). An ordinary run on a
crash or signature the spike path filed shows that bug in its Bug column marked `spike`; the
"bugs filed" tile stays the ordinary filer's count.

| lever | what it does |
|---|---|
| `SPIKE_ESCALATION_ENABLED=0` | stops the SPEND (no investigations enqueued), no deploy |
| `AUTOFILE_BUGS=0` | stops the WRITES, as for every filer |
| `AGENT_CHANNELS` | which channels are swept, as for triage |
| `agent.spike_escalation.breaker_runs_per_day` (20 per product/channel) | counts escalation rows last queued today (UTC); exhausted budget defers new escalations and logs an error. No spike filing cap |

**Release version steps (`agent.version_step`, `crashclouseau/versionstep.py`).** From day 3
through day 14 of a Firefox release major, the sweep compares each signature's share of
crash-reporting installations with its share during the previous major's release period
(z >= 3.62, >= 1.3x, >= 200 installations scaled to the period). A firing escalates as kind
`version_step` (`build_day` = the major's release day, one per signature and major), with the
signature's nightly and beta shares for both majors in the brief instead of the release build's
pushlog window. `OOM |` firings get a `done` row and no investigation. `VERSION_STEP_ENABLED=0`
stops the scan. Successful scans are cached for the UTC day.

**Raptor Lake spikes (`agent.spike_escalation.raptor_lake_share`, 0.9; `raptor_lake_min_reports`,
10).** Spikes meeting both thresholds skip the investigator and signature-wide hardware decline.
File a bug blocking meta bug 1975808 and resolve it INVALID, with no needinfo or train flags
(`filing.mode`: `raptor_lake_invalid`). Skip signatures already covered by our Raptor Lake
filings, meta blockers or open bugs; also skip reports with memory-safety signals, and retry
while the processed crash needed to check them is unavailable. Failed
links and closures get up to two retries; closure retries require NEW or UNCONFIRMED status.
All writes respect the global and product filing switches. Set `raptor_lake_share: null` to
disable this path.

**Analysed Raptor Lake spikes (`raptor_lake_external_share`, 0.5).** After a grounded run
assesses the cause as `external` or `environment`, the same path requires Raptor Lake to
account for at least that share of both the reports and the increase over baseline, as well
as `raptor_lake_min_reports` total reports. The filing includes the analysis when it can be published
(`payload.raptor_lake_from`: `analysis`). With memory-safety signals it falls back to the
ordinary, withheld filing. Rate spikes use the detector's reporting-installation exposure
over the same date windows. They use ordinary filing if that comparison is unavailable.
Set `raptor_lake_external_share: null` to disable it.

The investigator uses `agent.spike_escalation.model`; its prompt is
`crashclouseau/agent/prompts/spike.md`. `fallback_model` is `opus` (Opus 4.8).
`max_cost_usd`, when nonzero, is passed as `ClaudeAgentOptions.max_budget_usd`.
The investigator and second
opinion pass `tools=[]`; the triage principal passes `tools=["Agent", "Task"]`. All three configure
MCP servers separately. After deploy, check `payload->'usage'->'tools_used'` for built-in tool
calls, `▶ spawn` lines for triage roles, and the abstain rate. No saved probe establishes these
tool controls on the upgraded CLI.

## Before you deploy: check for live triage runs

A release restarts every dyno (SIGTERM, then SIGKILL ~30s later). A triage run takes
~20 minutes, so it cannot drain — the job is killed mid-analysis, the orphan reaper
re-enqueues it, and the whole run starts over at roughly $3 a time. Three deploys inside
one hour on 2026-07-28 produced 11 re-enqueues.

```sh
uv run python bin/predeploy.py && git push heroku master:main
uv run python bin/predeploy.py --wait   # ...or block until the queue drains (40min max)
```

Exit 0 means nothing alive would be lost; exit 1 lists the runs and prices the loss.
`--force` reports but never blocks. Runs already past `job_timeout` don't count — RQ has
killed those already.

## Verify after deploy
- `heroku run 'searchfox-cli --version'` → prints a version (build hook worked).
- Slug size in the build output — the `claude-agent-sdk` wheel bundles a large (~239 MB)
  `claude` CLI; confirm the slug is under Heroku's 500 MB limit.
- Outbound access to `searchfox.org` and `lando.moz.tools` (the latter is used by
  post-migration scoring to map git frame hashes → hg nodes).
- Tail the worker: `agent: <uuid> done (verdict=…)` lines (not repeated failures).
- `reports.html?channel=nightly` lists scored crashes; a `culprit`/`lead` tag appears on
  a UUID once its triage finishes.

## What you'll see
- **`reports.html`** fills with scored nightly crashes (ingestion — same as before the
  agent) and now **tags the UUIDs the agent found a culprit/lead for**, so the
  interesting ones are spottable from the index.
- **Full evidence** (mechanism, call path, area-experts, needinfo draft) is on
  `crashstack.html?uuid=…` per crash, or `GET /api/evidence?uuid=…` for the JSON.
- Agent evidence accumulates **slowly** (~20 min/run on the single agentworker), so
  early on most scored crashes won't be tagged yet.

## Impact dashboard (2026-10-12)

`dashboard.html` shows every bug Clouseau filed or commented on, and what happened to it next:
resolution, duplicates, needinfo outcomes, human reactions and landed patches. Filters are
`?channel=`, `?product=` and `?days=`.

The page reads the `impact` table, which is created at startup. The clock's `impact_job` fills
it when the clock starts and then every 6 hours. It combines our records (dossiers, spike
escalations, `feedback`) with Bugzilla searches for `clouseau-bot` as creator and commenter,
using the bot's token so restricted filings are readable. History and comments are re-read only
for bugs whose `last_change_time` changed. Rows are kept after the dossiers are pruned. The page
requires Mozilla sign-in (see above).

To fill it by hand: `heroku run -a crash-clouseau-augmented python -c "from crashclouseau import
impact; print(impact.refresh())"`. Tests: `tests/test_impact.py`.

## Analysing one crash by hand

`POST /api/tasks/trigger` analyses a crash the pipeline never selected (or re-runs one it did),
with the two decisions the pipeline otherwise makes: whether the run may write to Bugzilla and
whether it is listed on tasks.html. Both default to the cautious side (`file_bug: false`,
`show_in_tasks: true`) and are recorded on the dossier, so the reaper's re-run and a later
retrigger click honour them. A uuid we never ingested is fetched from Socorro and scored first;
its build must be inside the ingested window (`builds` table), or the reply says so. Up to 20
uuids per call, each a ~$1-3 run. Needs the write token in a header:

```
curl -s -X POST https://<app>.herokuapp.com/api/tasks/trigger \
  -H "X-Clouseau-Token: $API_WRITE_TOKEN" -H "Content-Type: application/json" \
  -d '{"uuids": ["2767868e-0d8d-4674-a1e6-c07c20260908"], "file_bug": false, "show_in_tasks": false}'
```

The result is on `crashstack.html?uuid=<uuid>` (and `/api/evidence?uuid=`) whatever
`show_in_tasks` says; a run with `file_bug: false` shows "Not filed: filing disabled for this
run" in the Bug column when it is listed. Each result names the crash's `product` and `channel`.
`file_bug: true` lets the run through the ordinary filing gates; it does NOT arm a product whose
filing is held (`agent.autofile.products.<product>.enabled: false`): that run is analysed and
declines with `autofile held for product '<product>' (triage-only)`. A Java-only crash
whose frames are all outside `java.packages` is refused as `no usable stack`, like a native crash
Socorro has no `json_dump` for.

## Two-channel onset selection (2026-11-03)

`onset_selection` adds a selection path for rises spread across builds. By default, one
channel must have 5 reports from 5 installations and 5 times its busiest baseline day;
a second must have 3 reports from 3 installations and 3 times its busiest baseline day.
The report window is 24 hours and the preceding baseline is 28 days. `null` disables it.

The leading channel picks a signature declined by the spike test, on its newest build
with an installation. Redis shares scan results by product and UTC hour for 3 hours;
callers skip a tick when another scan holds the lock. Without Redis, each call scans.
Failed scans are not cached.

`onset_picks` records pick times for the daily budget (2 per product/channel) and 7-day
onset deduplication across channels. Selections on recent build-days also exclude a
signature. Unrecorded picks are skipped. The release-phase `models.create()` adds the
table. The selection outcome is `cross_channel_onset`; its counts span builds.

Tests: `tests/test_onset.py`. Check `Onset for` / `onset:` logs and
`/api/selection?outcome=cross_channel_onset`.
