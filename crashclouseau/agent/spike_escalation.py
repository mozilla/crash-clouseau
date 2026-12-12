# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Investigate real spikes and file their volume with any grounded culprit.

THE RULE (Calixte, 2026-09-07). Whatever the channel, a real spike of crashes -- not 0 -> 1, but
a volume a human would call a spike (``spikes``) -- is a fact by itself and MUST reach Bugzilla,
with a culprit when we have one and without when we do not. After recorded spike analysis on a bug,
repeat comments require a new grounded culprit at medium confidence or higher. The ordinary
pipeline files only what it can defend at rung 70, so on a spike where it abstained, was refuted,
or never ran, this module takes over: it gives the spike brief to ``spike_agent`` (model and effort from
``agent.spike_escalation``) and files the volume with any grounded findings. The spike
predicate runs before the investigator.

THE LOOP, on the clock (``bin/schedule.py``), every few minutes:

1. ``sweep_real_spikes`` reads analysed pairs on build-days within ``lookback_days``,
   plus older pairs still selected by a run within that window. It merges lambda demanglings
   before calling ``spikes.judge_selection``. A real spike is escalated once per
   ``once_per_days`` per signature family,
   only after ``grace_s`` since it was first selected and only once no ordinary run on its
   build is still pending or running -- "the classic pushlog stuff failed" has to be true before
   it is acted on. A spike the ordinary path DID file is recorded and left alone.
   When the daily budget is exhausted, new escalations are recorded ``deferred``.
   Sweeps restart retryable errors before deferred rows, outside the selection lookback.
2. ``run_spike_escalation`` (an RQ job on the agent queue, its own timeout) builds the brief
   (``build_spike_brief``: the numbers, the signature's history, up to ``max_stacks`` distinct
   stacks, the ordinary runs' conclusions, the on-stack candidates and the spiking build's whole
   pushlog window), runs the investigator, validates what it said against what it was given
   (``validate_findings``: a culprit must be a real changeset that landed before the build; a
   claim with no source is dropped; a run that consulted no tool grounded nothing), then files
   (``file_spike_bug``).
3. Filing requires the global filing switch and a declared product without a filing hold.
   Per-channel holds do not apply, and there is no spike filing cap. In comment mode, open
   same-application non-meta bugs are considered as venues. Grounded culprits at medium
   confidence or higher use the ordinary filer's regression venue rules, including age and
   history exceptions. A venue created on or after the day before the spike's build-day
   gets no comment if it already names a regressor. ``_repeat_decline`` checks filings across
   signatures and channels: after an analysis, another comment requires a new grounded
   medium-or-higher culprit; after volume-only filings, it requires the first analysis.
   Unreadable filing history requests a retry. New-bug components fall back to source
   ownership and product defaults; see ``resolve_component``.
   New bugs note rejected venues. Memory-safety signals and nonpublic references remaining
   after list-item removal require a restricted venue; a missing security group prevents
   a new restricted filing.

   ``_fixed_before_spending`` skips investigation when no open same-application non-meta bug
   takes precedence and ``resolve_venue_below_public`` returns ``fixed``: a matching bug was
   resolved FIXED after the spiking build. Filing also checks this when no open venue is chosen.

   ``_culprit_backout`` skips filing when a grounded medium-or-higher culprit was backed out
   on the spike's branch after its build.

   ``_raptor_lake_before_spending`` skips investigation when the signature's Raptor Lake share
   meets the ordinary hardware gate's CPU threshold and sample floor, on the same product and
   channel. It ignores bit-flip rates and records hardware declines without spending run budget.

WHAT IS DELIBERATELY NOT HERE. No skeptic, no second opinion: the investigator's output is
validated mechanically and published as an offer under the volume facts, which stand on their own.
No stamping of ``Dossier.payload['filed_bug']``: that key is the ordinary filer's idempotence and
daily-cap key, and a spike bug is a different kind of bug with its own table
(``models.SpikeEscalation``). The two filers meet on Bugzilla, through
``_open_bugs_for_signature``, the way each meets a human's bug.
"""
from __future__ import annotations

import asyncio
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from functools import cache
from itertools import islice
from types import SimpleNamespace

from crashclouseau import (
    app, bugcomponents, bugzilla_apply, config, db, disclosure, models, net, pingrise, pushlog,
    r8, report_bug, samesite, sensitive, sigage, sigfamily, sigtrend, spike_report, spikes, tools,
    utils, versionstep, worker,
)
from crashclouseau.logger import logger

# Retry a failed investigation once; leave a second failure in `error`.
_MAX_ATTEMPTS = 2
# Extra time before reaping running or pending rows.
_STALE_BUFFER_S = 300
# At most three filing attempts, at least 15 minutes apart; reuse the investigation.
_FILING_RETRIES = 3
_FILING_RETRY_AFTER_S = 900
# Limit lock contention delays in the scheduled retry sweep.
_RETRY_LOCK_WAIT_S = 30
_RAW_HEAD, _RAW_TAIL = 2000, 8000
_HEX = frozenset("0123456789abcdef")
_MIN_NODE = 7

# Case-folded product name -> (Bugzilla name, active component descriptions).
_PRODUCT_COMPONENTS: dict[str, tuple[str, dict[str, str]]] = {}
# Products with more active components are not listed in a brief.
_MAX_COMPONENT_CHOICES = 80
# Overrides for the default Core :: General fallback.
_FALLBACK_COMPONENT = {"Fenix": ("Firefox for Android", "General")}
# Strip Searchfox/hg URL prefixes; extract paths without revision or line suffixes.
_SOURCE_URL = re.compile(r"https?://\S*?/(?:source|(?:rev|file|raw-file)/[0-9a-fA-F]+)/")
_SOURCE_PATH = re.compile(r"(?<![\w./+-])([A-Za-z_][\w.+-]*/(?:[\w.+-]+/)*[\w+-]+(?:\.[\w+-]+)+)")


# --------------------------------------------------------------------------- #
# The sweep
# --------------------------------------------------------------------------- #
def sweep_real_spikes():
    """The clock job: find the real spikes the ordinary pipeline did not file, and escalate them.
    Best-effort (never raises out); returns how many investigations were enqueued."""
    try:
        with app.app_context():
            cfg = config.get_agent_spike_escalation()
            if not cfg["enabled"]:
                return 0
            _reap_stale(cfg)
            _retry_filings(cfg)
            channels = config.get_agent_channels()
            room = cfg["max_per_tick"]
            enqueued = 0
            # Use the triage product list, filtered to each product's channels.
            for product in config.get_agent_products():
                if _filing_held(product):
                    continue
                for channel in channels or []:
                    if channel not in config.get_product_channels(product):
                        continue
                    if room <= 0:
                        break
                    n = _sweep_channel(product, channel, cfg, room)
                    n += _sweep_version_steps(product, channel, cfg, room - n)
                    n += _sweep_ping_rises(product, channel, cfg, room - n)
                    room -= n
                    enqueued += n
            return enqueued
    except Exception:  # pragma: no cover - defensive; the clock must survive
        logger.error("spike: sweep failed", exc_info=True)
        return 0


def _decline_symbol_gap(row):
    """Skip a symbol-gap escalation; preserve any recorded filing."""
    if not sigfamily.has_windows_symbol_gap(row.signature):
        return False
    if not (row.payload or {}).get("filing"):
        row.merge_payload({"filing": {
            "filed": False, "skipped": "signature is named by unresolved Windows system frames",
        }}, commit=False)
    row.set_status("done")
    logger.info("spike: escalation %s is %r, a Windows symbol gap; not running", row.id,
                row.signature)
    return True


_TEST_CASE_SKIP = "the report's page is a Bugzilla attachment: a replayed test case"


def _decline_test_case(row, brief):
    """Settle a replay without replacing a successful filing."""
    raw = brief.get("raw_crash")
    # A missing report can be a transient read failure. Reuse it whenever it was read.
    replay = (utils.is_test_case_page(raw.get("url")) if raw
              else row.uuid and replays_test_case(row.uuid))
    if not replay:
        return False
    if not ((row.payload or {}).get("filing") or {}).get("filed"):
        row.merge_payload({"filing": {"filed": False, "skipped": _TEST_CASE_SKIP}},
                          commit=False)
    row.set_status("done")
    logger.info("spike: escalation %s is built on a replayed test case; not running", row.id)
    return True


def _filing_held(product):
    """Skip and log products with held filing or no explicit autofile decision."""
    if config.autofile_product_held(product):
        logger.info("spike: %s is not swept: its filing is held "
                    "(agent.autofile.products.%s.enabled: false) and an escalation exists "
                    "to file", product, product)
        return True
    if not config.autofile_product_declared(product):
        logger.info("spike: %s is not swept: product has no autofile configuration, so "
                    "nothing could be filed for its spikes", product)
        return True
    return False


def _parse_ts(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_day(value):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _group_by_family(rows):
    """``{(family, build_day): [rows]}`` -- a lambda's two demanglings on one build-day are one
    spike (``utils.lambda_family``), as the selector already decides them."""
    groups = {}
    for row in rows:
        key = (utils.lambda_family(row.get("signature") or ""), row.get("build_day"))
        groups.setdefault(key, []).append(row)
    return groups


def merge_rows(rows):
    """One selection-shaped dict for a family's rows on one build-day: counts and installs are
    summed, the baseline elementwise (the selector merged the series the same way), the loudest
    member lends its signature and its picked build. A single row comes back as itself plus the
    ``signatures`` list."""
    rows = sorted(rows, key=lambda r: -(r.get("number") or 0))
    primary = dict(rows[0])
    primary["signatures"] = [r.get("signature") for r in rows]
    if len(rows) == 1:
        return primary
    primary["number"] = sum(int(r.get("number") or 0) for r in rows)
    bids = {}
    for r in rows:
        for bid, info in (r.get("bids") or {}).items():
            cur = bids.setdefault(bid, {"count": 0, "installs": 0})
            cur["count"] += int((info or {}).get("count") or 0)
            cur["installs"] += int((info or {}).get("installs") or 0)
    primary["bids"] = bids
    baselines = [r.get("baseline") or [] for r in rows]
    if baselines and all(len(b) == len(baselines[0]) for b in baselines):
        primary["baseline"] = [sum(int(b[i] or 0) for b in baselines)
                               for i in range(len(baselines[0]))]
    primary["picked"] = next((r.get("picked") for r in rows if r.get("picked")), None)
    firsts = [_parse_ts(r.get("first_run_date")) for r in rows]
    firsts = [f for f in firsts if f]
    if firsts:
        primary["first_run_date"] = min(firsts).isoformat()
    if any(r.get("outcome") == utils.RISING_RATE for r in rows) and all(
            r.get("outcome") == utils.RISING_RATE for r in rows):
        primary["outcome"] = utils.RISING_RATE
    return primary


def _trend(product, channel, signature):
    try:
        return sigtrend.trend_facts(product, channel, signature, include_exposure=True)
    except Exception:
        logger.warning("spike: cannot read the rate of %s", signature, exc_info=True)
        return {}


def _sweep_channel(product, channel, cfg, room):
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    budget = cfg["breaker_runs_per_day"] - models.SpikeEscalation.count_since(
        product, channel, day_start)
    enqueued = _restart(product, channel, cfg, min(room, budget))
    room -= enqueued
    budget -= enqueued
    rows = models.Selection.escalation_candidates(product, channel, cfg["lookback_days"])
    if not rows:
        return enqueued
    groups = _group_by_family(rows)
    for (family, build_day), members in sorted(
            groups.items(), key=lambda kv: str(kv[0][1] or ""), reverse=True):
        if room <= 0:
            break
        merged = merge_rows(members)
        signature = merged.get("signature") or family
        # A deliberate test crash is never a spike worth a run, and its OLD `selected` rows
        # (three for CrashChannel::OpenContentStream on 2026-09-08) sit inside the lookback.
        if any(config.is_ignored_signature(s)
               for s in [signature, family] + list(merged.get("signatures") or [])):
            continue
        # Older selection rows may predate the filter.
        if sigfamily.has_windows_symbol_gap(signature):
            continue
        trend = None
        if merged.get("outcome") == utils.RISING_RATE:
            trend = _trend(product, channel, signature)
        spike = spikes.judge_selection(merged, product, channel, trend_facts=trend)
        if not spike:
            continue
        if spike.get("kind") == "rate":
            exposure = (trend or {}).get("rate_exposure")
            if exposure:
                spike = dict(spike, rate_exposure=exposure, window_start=exposure["window_start"],
                             window_end=exposure["window_end"])
            else:
                # window_days counts collected days, not the calendar span.
                today = date.today()
                spike = dict(spike, window_end=today.isoformat(), window_start=(
                    today - timedelta(days=sigtrend.WINDOW_DAYS - 1)).isoformat())
        day = _parse_day(build_day)
        if day is None:
            continue
        siblings = sorted(set(utils.lambda_siblings(signature)) | set(
            s for s in merged.get("signatures") or [] if s))
        waiting = models.SpikeEscalation.for_pair(signature, product, channel, day)
        if waiting is not None and not waiting.awaiting_report:
            continue
        since = now - timedelta(days=cfg["once_per_days"])
        prior = models.SpikeEscalation.latest_for_signature(siblings, product, channel, since)
        if prior is not None:
            continue
        first = _parse_ts(merged.get("first_run_date"))
        if first is not None and (now - first).total_seconds() < cfg["grace_s"]:
            continue
        picked = merged.get("picked")
        if not picked:
            continue
        runs = classic_runs(siblings, picked, channel)
        if any(r.get("status") in ("pending", "running") for r in runs):
            continue
        payload = {"spike": spike, "siblings": siblings,
                   "spike_sentence": spikes.describe(spike, channel, day.isoformat(), picked)}
        if _triage_filed(signature, product, channel, day, picked, spike, payload, runs):
            continue
        if _escalate(signature, siblings, product, channel, day, picked, spike, payload, runs,
                     cfg, budget):
            room -= 1
            budget -= 1
            enqueued += 1
    return enqueued


def _triage_filed(signature, product, channel, day, picked, spike, payload, runs):
    """Return True and record a decline if ordinary triage already filed on this build."""
    filed = next((r for r in runs if r.get("filed_bug")), None)
    if filed is None:
        return False
    bug = filed["filed_bug"].get("bug")
    row = models.SpikeEscalation.create(
        signature, product, channel, day, buildid=picked, uuid=filed.get("uuid"),
        kind=spike["kind"], payload=dict(
            payload, skipped="the ordinary triage filed bug {} for this spike".format(bug)))
    row.set_status("done")
    logger.info("spike: %s on %s is a real spike and the ordinary triage filed bug %s; "
                "nothing to escalate", signature, day, bug)
    return True


def _escalate(signature, siblings, product, channel, day, picked, spike, payload, runs, cfg,
              budget, fallback_uuid=None):
    """Apply pre-spend checks and return whether an investigation was enqueued."""
    rise_since = _rise_since(spike)
    fixed = _fixed_before_spending(signature, siblings, product,
                                   _fixed_cutoff(picked, rise_since))
    if fixed is not None:
        reason = _fixed_decline(fixed, picked, rise_since)
        row = models.SpikeEscalation.create(
            signature, product, channel, day, buildid=picked, kind=spike["kind"],
            payload=dict(payload, filing={"filed": False, "bug": fixed["id"],
                                          "skipped": reason, "venue_kind": "fixed"}))
        row.set_status("done")
        logger.info("spike: %s on %s is a real spike but %s; not investigated", signature,
                    day, reason)
        return False
    # Check the spike before the signature-wide hardware decline.
    raptor = _raptor_lake_spike(signature, siblings, product, channel, day, spike, cfg)
    noise = None if raptor is not None else _raptor_lake_before_spending(
        signature, product, channel)
    if noise is not None:
        reason = _raptor_lake_decline(noise)
        row = models.SpikeEscalation.create(
            signature, product, channel, day, buildid=picked, kind=spike["kind"],
            payload=dict(payload, skipped=reason, hardware_noise=noise))
        row.set_status("done")
        logger.info("spike: %s on %s is a real spike but %s; not investigated", signature,
                    day, reason)
        return False
    uuid = representative_uuid(siblings, picked, channel, product, runs, fallback_uuid)
    if uuid is None:
        row = models.SpikeEscalation.create(
            signature, product, channel, day, buildid=picked, kind=spike["kind"],
            payload=dict(payload, skipped="no ingested report with a stack on the build "
                         "(replayed test cases excluded)"))
        row.set_status("done")
        logger.warning("spike: %s on %s is a real spike but no report with a stack was "
                       "ingested for build %s", signature, day, picked)
        return False
    # A RE-BUCKETING IS NOT A SPIKE. An appearance from zero whose gain is exactly what an
    # older name of the same crash LOST on the same build (`sigfamily.handoff_for_spike`)
    # is the crash changing its name, and the pre-LLM decline that would have stopped
    # 2071620 and 2071606 for $0: the model's own summary called that one "a renamed form
    # of a longstanding SpiderMonkey OOM abort" and the filer read neither it nor the
    # status. Recorded `done` with the predecessor and its numbers, so the operator's
    # table says why nothing was spent.
    handoff = _handoff_for_spike(signature, uuid, product, channel, picked) \
        if spike.get("kind") == "build_day" else None
    if handoff is not None:
        reason = _handoff_decline(handoff, picked)
        row = models.SpikeEscalation.create(
            signature, product, channel, day, buildid=picked, uuid=uuid, kind=spike["kind"],
            payload=dict(payload, skipped=reason, predecessor=handoff["signature"],
                         predecessor_before=handoff.get("before"),
                         predecessor_after=handoff.get("after")))
        row.set_status("done")
        logger.info("spike: %s on %s is a %s; not investigated", signature, day, reason)
        return False
    payload["classic_runs"] = len(runs)
    if raptor is not None:
        payload["raptor_lake"] = raptor
    row = models.SpikeEscalation.create(
        signature, product, channel, day, buildid=picked, uuid=uuid, kind=spike["kind"],
        payload=payload)
    if budget <= 0:
        row.set_status("deferred")
        logger.error("spike: %s-%s has queued %d investigations today "
                     "(breaker_runs_per_day); escalation %s (%s on %s) is deferred",
                     product, channel, cfg["breaker_runs_per_day"], row.id, signature, day)
        return False
    if not _start(row, cfg):
        return False
    logger.info("spike: escalating %s on %s-%s build %s (%s; %d ordinary run(s), none "
                "filed): escalation %s on %s", signature, product, channel, picked,
                payload["spike_sentence"], len(runs), row.id, uuid)
    return True


def _raptor_lake_spike(signature, siblings, product, channel, day, spike, cfg):
    """Return spike counts meeting the configured Raptor Lake share and report minimum."""
    share = cfg.get("raptor_lake_share")
    if share is None:
        return None
    scope = SimpleNamespace(product=product, channel=channel, build_day=day,
                            payload={"spike": spike, "siblings": siblings})
    (_label, during), _before, end = _spike_scopes(scope, signature)
    counts = _period_counts(during, product, end)
    return counts if _meets_raptor_lake_share(counts, share, cfg) else None


def _meets_raptor_lake_share(counts, share, cfg):
    if not counts:
        return False
    reports = counts["reports"]
    return reports >= cfg["raptor_lake_min_reports"] and counts["raptor_lake"] >= share * reports


def _raptor_lake_external(esc, findings, grounded, cfg):
    """Return counts when Raptor Lake supplies enough of both the reports and their increase."""
    share = cfg.get("raptor_lake_external_share")
    if share is None or not grounded or getattr(findings, "assessment", None) not in _NOT_OURS:
        return None
    spike = (esc.payload or {}).get("spike") or {}
    kind = spike.get("kind") or getattr(esc, "kind", None)
    exposure = spike.get("rate_exposure")
    if kind == "rate" and not exposure:
        return None
    (_label, during), before, end = _spike_scopes(esc, esc.signature)
    if before is None:
        return None
    counts = _period_counts(during, esc.product, end)
    if not _meets_raptor_lake_share(counts, share, cfg):
        return None
    prior = _period_counts(before[1], esc.product, end)
    if prior is None:
        return None
    if kind == "build_day":
        # The selector compares against the loudest previous day. Bound how many of its
        # reports could have been on Raptor Lake using the whole historical CPU count.
        baseline = spike.get("baseline_max")
        if baseline is None:
            return None
        prior_raptor = min(baseline, prior["raptor_lake"])
    else:
        if kind == "version_step":
            # Use the same reporting-installation exposure as the release comparison.
            now_size, before_size = spike.get("all_installs"), spike.get("from_all_installs")
        elif kind == "rate":
            now_size, before_size = exposure["window_installs"], exposure["baseline_installs"]
        else:
            return None
        if (now_size or 0) <= 0 or (before_size or 0) <= 0:
            return None
        scale = now_size / before_size
        baseline = prior["reports"] * scale
        prior_raptor = prior["raptor_lake"] * scale
    raptor_growth = counts["raptor_lake"] - prior_raptor
    other_growth = (counts["reports"] - counts["raptor_lake"]) - (baseline - prior_raptor)
    if raptor_growth <= 0 or counts["reports"] <= baseline:
        return None
    excess_share = raptor_growth / (raptor_growth + max(0, other_growth))
    if excess_share < share:
        return None
    return dict(counts, raptor_lake_excess_share=excess_share)


def _file_raptor_lake(esc, brief, findings, grounded):
    """File a Raptor Lake row or fall back to ordinary filing for analysed rows."""
    payload = esc.payload or {}
    if payload.get("raptor_lake_from") != "analysis":
        return file_raptor_lake_bug(esc, brief)
    if findings is None:
        # The verdict that justified the route is gone; file as before the route existed.
        return file_spike_bug(esc, brief, findings, grounded=grounded)
    candidates = dict(brief.get("candidate_nodes") or {})
    for node, bug in (payload.get("raptor_lake_candidate_bugs") or {}).items():
        candidates[node] = dict(candidates.get(node) or {}, bug=bug)
    brief = dict(brief, candidate_nodes=candidates)
    result = file_raptor_lake_bug(esc, dict(brief), findings=findings)
    signals = result.get("memory_unsafe_signals") or []
    # The ordinary filer reads an unreadable crash as clean, so only real signals go there.
    fallback = (result.get("raptor_lake_increase_unconfirmed")
                or result.get("raptor_lake_text_restricted")
                or (signals and "unreadable" not in signals))
    if not fallback:
        return result
    # Older runs without a saved map cannot safely attach their analysis on either route.
    if "raptor_lake_candidate_bugs" not in payload:
        findings = None
    return dict(file_spike_bug(esc, brief, findings, grounded=grounded),
                raptor_lake_declined=result["skipped"])


def _raptor_lake_signatures():
    """Read ``{signature: bug}`` for meta blockers; return ``None`` on lookup failure.

    Do not cache: other workers can file blockers."""
    params = {"f1": "blocked", "o1": "anyexact", "v1": str(sigage.RAPTOR_LAKE_META),
              "include_fields": "id,cf_crash_signature", "limit": 1000}
    try:
        r = net.get(bugzilla_apply._bz_rest(), params=params, timeout=60)
        r.raise_for_status()
        bugs = r.json()["bugs"]
    except Exception:
        logger.warning("spike: cannot read the Raptor Lake meta bug", exc_info=True)
        return None
    out = {}
    for bug in bugs:
        for sig in utils.bugzilla_signature_entries(bug.get("cf_crash_signature")):
            out.setdefault(sig, bug["id"])
    return out


def _filing_disabled_reason(product):
    """Return the global or product filing veto, or ``None``."""
    if not config.autofile_globally_enabled():
        return "autofile disabled"
    if not config.autofile_product_declared(product) or config.autofile_product_held(product):
        return "autofile held for product {!r} (triage-only)".format(product)
    return None


def file_raptor_lake_bug(esc, brief, findings=None):
    """File an untracked Raptor Lake spike blocking the meta, then resolve it INVALID.

    ``findings`` is the grounded external verdict that routed an analysed spike here."""
    signature = (esc.signature or "").strip()
    product, channel = esc.product, esc.channel
    payload = esc.payload or {}
    counts = payload.get("raptor_lake") or {}
    brief["raptor_lake"] = counts
    if findings is not None:
        brief["raptor_lake_assessment"] = findings.assessment
    result = {"filed": False, "at": datetime.now(timezone.utc).isoformat(),
              "signature": signature, "channel": channel, "buildid": esc.buildid,
              "uuid": esc.uuid, "raptor_lake": counts}
    disabled = _filing_disabled_reason(product)
    if disabled:
        return dict(result, skipped=disabled)
    token = config.get_bugzilla_token()
    if not token:
        return dict(result, skipped="no Bugzilla API token configured")
    siblings = brief.get("siblings") or [signature]
    ours = models.SpikeEscalation.raptor_lake_bugs_for(siblings)
    if ours is None:
        return dict(result, retry=True, skipped="our Raptor Lake filings could not be read")
    if ours:
        return dict(result, bug=ours[-1], skipped=(
            "our Raptor Lake bug {} already covers this signature".format(ours[-1])))
    known = _raptor_lake_signatures()
    if known is None:
        return dict(result, retry=True, skipped="the Raptor Lake meta bug could not be read")
    linked = next((known[s] for s in siblings if s in known), None)
    if linked is not None:
        return dict(result, bug=linked, skipped=(
            "a Raptor Lake spike on a known Raptor Lake signature: bug {} blocks meta bug "
            "{}".format(linked, sigage.RAPTOR_LAKE_META)))
    family = brief.get("signature_family") or {}
    existing = bugzilla_apply._open_bugs_for_signature(signature, family=family, product=product)
    if existing is None:
        return dict(result, retry=True, skipped="signature lookup failed; not risking a duplicate")
    existing, _other_app = bugzilla_apply._split_by_application(existing, product)
    if existing:
        return dict(result, bug=existing[0]["id"], skipped=(
            "open bug {} carries the signature; a Raptor Lake spike adds nothing "
            "there".format(existing[0]["id"])))
    hidden = bugzilla_apply._hidden_duplicate_bug(
        signature, product, spellings=bugzilla_apply._family_spellings(signature, family),
        max_age_days=config.get_agent_autofile(channel, product=product).get(
            "hidden_duplicate_days"))
    if hidden:
        return dict(result, **bugzilla_apply._hidden_duplicate_result(hidden))
    raw = brief.get("raw_crash") or {}
    if not raw:
        # Without it the memory-safety screen below would pass by default.
        return dict(result, retry=True,
                    skipped="processed crash unavailable for memory-safety screening")
    try:
        signals = sensitive.memory_unsafe_signals(raw)
    except Exception:
        signals = ["unreadable"]
    population = sensitive.population_signal(brief.get("poison_population"))
    if population:
        signals.append(population)
    if signals:
        return dict(result, memory_unsafe_signals=signals, skipped=(
            "memory-safety signals; a Raptor Lake spike is not filed publicly"))
    spike = payload.get("spike") or {}
    kind = spike.get("kind") or getattr(esc, "kind", None)
    rate_without_exposure = kind == "rate" and not spike.get("rate_exposure")
    if findings is not None and ("raptor_lake_excess_share" not in counts or rate_without_exposure):
        # A pending filing may have been classified before we checked the increase.
        confirmed = _raptor_lake_external(esc, findings, True, config.get_agent_spike_escalation())
        if confirmed is None:
            return dict(result, raptor_lake_increase_unconfirmed=True,
                        skipped="Raptor Lake's contribution to the increase could not be confirmed")
        brief["raptor_lake"] = result["raptor_lake"] = confirmed
    try:
        details = report_bug.fetch_crash_reason(esc.uuid) if esc.uuid else {}
    except Exception:
        details = {}
    stack = brief.get("stack_frames") or {}
    brief["population_table"] = _population_table(esc, signature)
    screened = None
    if findings is not None:
        # Older rows lack the map needed to screen the original analysis.
        withhold = "raptor_lake_candidate_bugs" not in payload
        if not withhold:
            screened = _screen(brief, findings, True, details, stack, False)
            if screened is None:
                return dict(result, retry=True, skipped=(
                    "could not check whether the bugs the analysis names are public; not risking "
                    "a disclosure"))
            withhold = screened["left"] or screened["withdrawn"] or screened["findings_withheld"]
        if withhold:
            findings = None
            brief["raptor_lake_analysis_withheld"] = True
            result["analysis_withheld"] = True
    bz_product, component, how = resolve_component(None, signature, product, stack,
                                                   raw_crash=raw)
    if findings is not None and component == "General":
        # The screened analysis may only replace General.
        bz_product, component = report_bug.refine_general(
            (bz_product, component), product,
            analysis=(findings.product, findings.component), components=_components_of)
        if component != "General":
            how = "investigator"
    preview = spike_report.build_spike_preview(
        brief, findings, product=bz_product, component=component, details=details, stack=stack,
        grounded=findings is not None)
    if screened is not None or result.get("analysis_withheld"):
        bugs_by_node = screened["bugs_by_node"] if screened is not None else _candidate_bugs(brief)
        header = "\n\n".join(preview[k] for k in ("title", "cf_crash_signature"))
        header_refs = disclosure.refs(header, bugs_by_node)
        comment_refs = disclosure.refs(preview["comment"], bugs_by_node)
        hidden = disclosure.nonpublic(header_refs | comment_refs)
        if hidden is None:
            return dict(result, retry=True, skipped="could not check the final bug description")
        if hidden & header_refs:
            # The ordinary filer screens only the description by changeset, so no fallback.
            return dict(result, skipped="the final bug title or signature names a nonpublic bug")
        if hidden:
            # The ordinary filer withholds a description naming a nonpublic bug.
            return dict(result, raptor_lake_text_restricted=True,
                        skipped="the final bug description still names a nonpublic bug")
    # A hardware bug is not a regression, whatever candidate the analysis kept.
    preview["keywords"] = ["crash"]
    preview["blocked"].append(sigage.RAPTOR_LAKE_META)
    try:
        payload = bugzilla_apply._create_payload(preview, "", {})
        bug_id, dropped = bugzilla_apply._create_bug_keeping_the_bug(payload, token)
    except Exception as exc:
        logger.error("spike: Raptor Lake filing failed for escalation %s: %s", esc.id, exc)
        return dict(result, skipped="bugzilla write failed: {}".format(exc), error=str(exc)[:500])
    linked = (bugzilla_apply._link_blockers(bug_id, preview["blocked"], token)
              if "blocks" in dropped else list(preview["blocked"]))
    result.update({"filed": True, "bug": bug_id, "mode": "raptor_lake_invalid",
                   "product": bz_product, "component": component, "component_from": how,
                   "needinfo": None, "blocks": linked,
                   # Retry missing links even if closing succeeds.
                   "link_pending": sigage.RAPTOR_LAKE_META not in linked})
    result.update(_close_raptor_lake_bug(bug_id, token, fresh=True))
    return result


def _close_raptor_lake_bug(bug_id, token, fresh=False):
    """Resolve INVALID, recording failures for retry.

    Retries close only NEW or UNCONFIRMED bugs."""
    if not fresh:
        rows = bugzilla_apply._bugs_by_id([bug_id])
        if rows is None:
            return {"close_pending": True, "close_failed": "the bug could not be read"}
        status = (rows[0] if rows else {}).get("status")
        if status not in ("NEW", "UNCONFIRMED"):
            return {"close_pending": False,
                    "close_skipped": "the bug is {}; not closing it".format(status or "unreadable")}
    try:
        bugzilla_apply._put_bug(bug_id, {"status": "RESOLVED", "resolution": "INVALID"}, token)
    except Exception as exc:
        logger.error("spike: could not resolve Raptor Lake bug %s: %s", bug_id, exc)
        return {"close_pending": True, "close_failed": str(exc)[:300]}
    return {"close_pending": False, "resolution": "INVALID"}


_VERSION_SCANS: dict = {}


def _version_scan(product, channel, vcfg):
    """Cache successful report scans for the UTC day and refresh pings separately."""
    today = datetime.now(timezone.utc).date()
    for key in [k for k in _VERSION_SCANS if k[2] != today]:
        del _VERSION_SCANS[key]
    key = (product, channel, today)
    if key not in _VERSION_SCANS:
        result = versionstep.scan(product, channel, today, vcfg)
        if result is None:
            return None
        _VERSION_SCANS[key] = result
    return versionstep.with_pings(_VERSION_SCANS[key], vcfg)


def _sweep_version_steps(product, channel, cfg, room):
    """Escalate the current release major's version steps; return how many were enqueued.

    Key rows by signature and release day; record-only prefixes skip investigation.
    """
    vcfg = config.get_version_step()
    if (not vcfg["enabled"] or room <= 0 or product not in vcfg["products"]
            or channel not in vcfg["channels"]):
        return 0
    try:
        result = _version_scan(product, channel, vcfg)
        if not result or not result.get("fires"):
            return 0
        now = datetime.now(timezone.utc)
        budget = cfg["breaker_runs_per_day"] - models.SpikeEscalation.count_since(
            product, channel, now.replace(hour=0, minute=0, second=0, microsecond=0))
        day = result["release_day"]
        enqueued = 0
        for fire in result["fires"]:
            if room <= 0:
                break
            signature = fire["signature"]
            if config.is_ignored_signature(signature) or sigfamily.has_windows_symbol_gap(signature):
                continue
            waiting = models.SpikeEscalation.for_pair(signature, product, channel, day)
            if waiting is not None and not waiting.awaiting_report:
                continue
            siblings = sorted(set(utils.lambda_siblings(signature)) | {signature})
            since = now - timedelta(days=cfg["once_per_days"])
            if models.SpikeEscalation.latest_for_signature(siblings, product, channel, since):
                continue
            spike = versionstep.spike_facts(result, fire, vcfg)
            payload = {"spike": spike, "siblings": siblings,
                       "spike_sentence": spikes.describe(spike, channel)}
            prefix = next((p for p in vcfg["record_only_prefixes"] if signature.startswith(p)),
                          None)
            if prefix is not None:
                row = models.SpikeEscalation.create(
                    signature, product, channel, day, kind=spike["kind"], payload=dict(
                        payload, skipped="recorded only: {!r} signatures are not investigated "
                        "(agent.version_step.record_only_prefixes)".format(prefix)))
                row.set_status("done")
                continue
            sample = versionstep.sample_uuid(product, channel, siblings, result["major"], day,
                                             fire.get("version"))
            ping_only = fire.get("source") == "pings"
            if sample is None and ping_only:
                sample = _older_report(product, channel, siblings, day, fire.get("pings"), spike,
                                       payload)
            if sample is None:
                if ping_only and waiting is None and fire.get("installs") == 0:
                    models.SpikeEscalation.create(
                        signature, product, channel, day, kind=spike["kind"], payload=dict(
                            payload, awaiting_report=True, skipped="recorded only: crash "
                            "pings rose but no crash report of {} is on Socorro to analyse"
                            .format(result["major"])))
                continue
            # Give report-based escalations priority as the budget fills.
            if ping_only and budget <= cfg["breaker_runs_per_day"] // 2:
                continue
            uuid, picked = sample
            runs = classic_runs(siblings, picked, channel)
            if any(r.get("status") in ("pending", "running") for r in runs):
                continue
            # A filing for the historical build does not cover the current rise.
            if _rise_since(spike) is None and _triage_filed(
                    signature, product, channel, day, picked, spike, payload, runs):
                continue
            if _escalate(signature, siblings, product, channel, day, picked, spike, payload,
                         runs, cfg, budget, fallback_uuid=uuid):
                room -= 1
                budget -= 1
                enqueued += 1
        return enqueued
    except Exception:
        logger.error("spike: version-step sweep failed for %s %s", product, channel,
                     exc_info=True)
        return 0


def _older_report(product, channel, siblings, since, pings, spike, payload):
    """Sample a report for a large ping rise and update the payload if found."""
    rcfg = config.get_ping_rise()
    if not pingrise.is_large(pings, (rcfg["large"] or {}).get(channel)):
        return None
    report = pingrise.sample_report(
        product, channel, siblings, since,
        older_since=since - timedelta(days=rcfg["older_report_days"]))
    if report is None:
        return None
    spike["report"] = report
    payload["spike_sentence"] = spikes.describe(spike, channel)
    return report["uuid"], report["buildid"]


def _sweep_ping_rises(product, channel, cfg, room):
    """Return the number of ping-rise investigations enqueued.

    Search from the window start and allow a historical report for large rises.
    Keep a placeholder if neither search finds a report.
    """
    rcfg = config.get_ping_rise()
    if (not rcfg["enabled"] or room <= 0 or product not in rcfg["products"]
            or channel not in rcfg["channels"]):
        return 0
    try:
        now = datetime.now(timezone.utc)
        result = pingrise.scan(channel, now.date(), rcfg)
        if not result or not result.get("fires"):
            return 0
        budget = cfg["breaker_runs_per_day"] - models.SpikeEscalation.count_since(
            product, channel, now.replace(hour=0, minute=0, second=0, microsecond=0))
        since = now - timedelta(days=cfg["once_per_days"])
        enqueued = 0
        for fire in result["fires"]:
            if room <= 0:
                break
            signature = fire["signature"]
            if config.is_ignored_signature(signature) or sigfamily.has_windows_symbol_gap(signature):
                continue
            siblings = sorted(set(utils.lambda_siblings(signature)) | {signature})
            if models.SpikeEscalation.latest_for_signature(siblings, product, channel, since):
                continue
            waiting = models.SpikeEscalation.waiting_for(
                [signature], product, channel, "ping_rise", since)
            day = waiting.build_day if waiting is not None else result["window_end"]
            prefix = next((p for p in rcfg["record_only_prefixes"] if signature.startswith(p)),
                          None)
            if prefix is not None:
                spike = pingrise.spike_facts(product, result, fire, None)
                row = models.SpikeEscalation.create(
                    signature, product, channel, day, kind="ping_rise", payload={
                        "spike": spike, "siblings": siblings,
                        "spike_sentence": spikes.describe(spike, channel),
                        "skipped": "recorded only: {!r} signatures are not investigated "
                        "(agent.ping_rise.record_only_prefixes)".format(prefix)})
                row.set_status("done")
                continue
            large = fire.get("large")
            report = pingrise.sample_report(
                product, channel, siblings, result["window_start"],
                older_since=(result["window_start"] - timedelta(days=rcfg["older_report_days"])
                             if large else None),
                major=result["major"] if result.get("same_major") else None)
            spike = pingrise.spike_facts(product, result, fire, report)
            payload = {"spike": spike, "siblings": siblings,
                       "spike_sentence": spikes.describe(spike, channel)}
            if report is None:
                if waiting is None:
                    models.SpikeEscalation.create(
                        signature, product, channel, day, kind="ping_rise", payload=dict(
                            payload, awaiting_report=True, skipped="recorded only: crash pings "
                            "rose but no crash report of it is on Socorro since {}{}".format(
                                result["window_start"], "" if large else
                                ", and the rise is below the bars for an older report")))
                continue
            if budget <= cfg["breaker_runs_per_day"] // 2:
                continue
            uuid, picked = report["uuid"], report["buildid"]
            runs = classic_runs(siblings, picked, channel)
            if any(r.get("status") in ("pending", "running") for r in runs):
                continue
            if report["recent"] and _triage_filed(signature, product, channel, day, picked, spike,
                                                  payload, runs):
                continue
            if _escalate(signature, siblings, product, channel, day, picked, spike, payload,
                         runs, cfg, budget, fallback_uuid=uuid):
                room -= 1
                budget -= 1
                enqueued += 1
        return enqueued
    except Exception:
        logger.error("spike: ping-rise sweep failed for %s %s", product, channel, exc_info=True)
        return 0


def _restart(product, channel, cfg, limit):
    """Restart up to ``limit`` rows, errors before deferred, without a lookback cutoff.

    Errors are ordered by ``updated``, deferred rows by ``created`` (ascending).
    Return the number enqueued.
    """
    started = 0
    rows = (models.SpikeEscalation.retryable(product, channel, _MAX_ATTEMPTS)
            + models.SpikeEscalation.deferred(product, channel))
    for row in rows:
        if started >= limit:
            break
        if _decline_symbol_gap(row):
            continue
        previous = row.status
        row.set_status("pending")
        if not _start(row, cfg):
            break
        started += 1
        logger.info("spike: restarting %s escalation %s (%s on %s, %d attempt(s) so far)",
                    previous, row.id, row.signature, row.build_day, row.attempts or 0)
    return started


def _start(row, cfg):
    """Commit ``queued_at`` before enqueueing so the worker sees the budget timestamp.
    On enqueue failure, restore the previous timestamp and defer the row. Return success.
    """
    previous = (row.payload or {}).get("queued_at")
    row.merge_payload({"queued_at": datetime.now(timezone.utc).isoformat()})
    try:
        _enqueue(row.id, cfg)
    except Exception:
        logger.error("spike: could not enqueue escalation %s; deferred", row.id, exc_info=True)
        payload = {k: v for k, v in (row.payload or {}).items() if k != "queued_at"}
        if previous is not None:
            payload["queued_at"] = previous
        row.payload = payload
        row.set_status("deferred")
        return False
    return True


def _enqueue(escalation_id, cfg):
    queue = worker.get_queue(config.get_agent_queue())
    queue.enqueue_call(
        func=run_spike_escalation, args=(escalation_id,), result_ttl=0,
        # A spike investigation can outlast ordinary triage, so use its configured timeout.
        timeout=cfg["job_timeout"],
    )


def _handoff_for_spike(signature, uuid, product, channel, buildid):
    """The older name this spike is the re-bucketing of (``sigfamily.handoff_for_spike``), read
    with the representative report's proto, or ``None`` -- on no handoff, a switched-off lookup,
    or any failure. The processed crash is one Socorro fetch; the family lookup is cached per
    (signature, channel, day), so the brief's seed reuses it."""
    if not config.get_agent_signature_family()["enabled"]:
        return None
    from crashclouseau import inspector

    proto = None
    try:
        proto = (inspector.get_crash_data(uuid) or {}).get("proto_signature")
    except Exception as exc:  # noqa: BLE001
        logger.warning("spike: could not fetch the processed crash %s for the family lookup: %s",
                       uuid, exc)
    try:
        return sigfamily.handoff_for_spike(signature, proto, product, channel, buildid)
    except Exception as exc:  # pragma: no cover - the lookup never raises; belt and braces
        logger.warning("spike: family lookup failed for %r: %s", signature, exc)
        return None


def _handoff_decline(handoff, buildid):
    """Why nothing is spent on a spike that is an older name's volume under a new name."""
    change = handoff.get("change")
    return ("re-bucketing from `{}`: that signature had {} reports on the builds of the 28 days "
            "before build {} and {} on builds from it on{} -- the spike is an old crash under a "
            "new name, not a new crash".format(
                handoff.get("signature"), handoff.get("before"), buildid, handoff.get("after"),
                " ({})".format(change) if change else ""))


def _fixed_before_spending(signature, siblings, product, buildid):
    """The bug that makes this spike not worth an investigator: one on the signature RESOLVED
    FIXED after the spiking build (``resolve_venue_below_public``'s ``fixed`` kind), when no open
    bug outranks it -- the filer's precedence, asked before the run instead of after it.
    ``None`` when there is none, or when Bugzilla could not be read: a lookup that failed must
    not turn into a run that was never made, and the filer asks again with the same rules."""
    existing = bugzilla_apply._open_bugs_for_signature(signature, product=product)
    if existing is None:
        return None
    existing, _other_app = bugzilla_apply._split_by_application(existing, product)
    existing, _metas = bugzilla_apply._split_out_metas(existing)
    if existing:
        return None
    below = resolve_venue_below_public(siblings or [signature], product, buildid,
                                       config.get_bugzilla_token())
    if below is not None and below.get("kind") == "fixed":
        return below
    return None


def _fixed_cutoff(buildid, rise_since):
    """Use the rise date for a historical report and the build ID otherwise."""
    return rise_since.strftime("%Y%m%d000000") if rise_since is not None else buildid


def _rise_since(spike):
    """Return the window start when the representative report predates the rise."""
    report = spike.get("report") or {}
    if report.get("recent") is False:
        return _parse_day(spike.get("window_start"))
    return None


def _fixed_decline(fixed, buildid, rise_since=None):
    """Why nothing is written about a spike on a fixed bug's pre-fix builds, for the record."""
    resolved = fixed.get("resolved")
    when = resolved.strftime("%Y-%m-%d") if hasattr(resolved, "strftime") else str(resolved or "?")
    after = ("the rise began on {}".format(rise_since.isoformat()) if rise_since is not None
             else "build {} was produced".format(buildid))
    return ("bug {} was fixed on {}, after {}: the spike is the pre-fix population of a crash "
            "already diagnosed and fixed, and there is nothing to add"
            .format(fixed.get("id"), when, after))


def _culprit_backout(findings, grounded, channel, buildid):
    """Return a post-build backout for a grounded medium-or-higher culprit, else ``None``.

    Use the branch's push date; central's can predate its arrival on this branch."""
    if not _names_a_regression(findings, grounded) or not buildid:
        return None
    channel = channel or "nightly"
    try:
        backout = sigage.backedout_by_for_node(findings.culprit.node, channel)
        if not backout:
            return None
        pushed = sigage.to_datetime(sigage.json_rev(backout, channel).get("pushdate"))
        build = utils.get_build_date(buildid)
    except Exception:
        logger.warning("spike: backout lookup failed for %s", findings.culprit.node,
                       exc_info=True)
        return None
    if pushed is None or pushed <= build:
        return None
    return {"node": backout, "pushed": pushed}


def _backout_decline(culprit, backout, buildid):
    return ("the suspected regressor {}{} was backed out by {} on {}, after build {}"
            .format(culprit.node[:12], " (bug {})".format(culprit.bug) if culprit.bug else "",
                    backout["node"][:12], backout["pushed"].strftime("%Y-%m-%d"), buildid))


def _raptor_lake_before_spending(signature, product, channel):
    """Return hardware counts when the signature meets the shared CPU threshold and sample floor.

    Uses the signature's product/channel; ignores bit-flip rates. Returns ``None`` when the
    gate is disabled, the measurement is unknown, or either threshold is not met.
    """
    from crashclouseau.agent import orchestrator

    noise = orchestrator._hardware_noise({"signature": signature, "product": product}, channel)
    if orchestrator._signature_is_mostly_hardware(
            noise.get("reports"), None, noise.get("broken_cpu_rate"), config.get_agent_bit_flip()):
        return noise
    return None


def _raptor_lake_decline(noise):
    """Format the measured CPU share for the skip record."""
    return ("{} of the signature's {} reports on this channel in the last {} days use "
            "Intel Raptor Lake CPUs (family 6 model 183 stepping 1, meta bug "
            "1975808)".format(noise.get("broken_cpu_reports"), noise.get("reports"),
                              sigage.MAX_WINDOW_DAYS))


def _reap_stale(cfg):
    for row in models.SpikeEscalation.stale_running(cfg["job_timeout"] + _STALE_BUFFER_S):
        logger.warning("spike: escalation %s (%s) was running for too long; marking it failed",
                       row.id, row.signature)
        row.set_status("error", error="stale: the worker died or the job timed out")
    # Recover stale pending rows whose jobs may have been lost or delayed.
    for row in models.SpikeEscalation.stale_pending(cfg["job_timeout"] + _STALE_BUFFER_S):
        logger.warning("spike: escalation %s (%s) was queued too long without starting; "
                       "deferring it", row.id, row.signature)
        row.set_status("deferred")


# --------------------------------------------------------------------------- #
# What the ordinary pipeline did on this build
# --------------------------------------------------------------------------- #
def classic_runs(signatures, buildid, channel):
    """``[{uuid, status, verdict, confidence, abstain_kind, abstain_reason, candidate,
    mechanism, second_opinion, declined, filed_bug}]`` for every ordinary run on any of
    ``signatures`` on ``buildid``. Never raises: a log we cannot read is an empty list, and the
    caller then treats the pipeline as not having run."""
    if not signatures or not buildid:
        return []
    try:
        build = utils.get_build_date(buildid)
        rows = (
            db.session.query(models.UUID.uuid, models.Dossier.status, models.Dossier.payload)
            .select_from(models.Dossier)
            .join(models.UUID, models.Dossier.uuidid == models.UUID.id)
            .join(models.Build, models.Build.id == models.UUID.buildid)
            .join(models.Signature, models.Signature.id == models.UUID.signatureid)
            .filter(
                models.Signature.signature.in_(sorted(signatures)),
                models.Build.buildid == build,
                models.Build.channel == channel,
            )
            .order_by(models.Dossier.id)
            .all()
        )
    except Exception:
        logger.error("spike: cannot read the ordinary runs for %s", buildid, exc_info=True)
        try:
            db.session.rollback()
        except Exception:  # pragma: no cover - defensive
            pass
        return []
    return [summarize_run(uuid, status, payload or {}) for uuid, status, payload in rows]


def summarize_run(uuid, status, payload):
    dossier = payload.get("dossier") or {}
    verdict = dossier.get("verdict") or {}
    candidate = dossier.get("candidate") or {}
    so = dossier.get("second_opinion") or {}
    filed = payload.get("filed_bug") or {}
    declined = payload.get("filing_declined") or {}
    out = {
        "uuid": uuid,
        "status": status,
        "verdict": verdict.get("decision"),
        "confidence": verdict.get("confidence"),
        "abstain_kind": verdict.get("abstain_kind"),
        "abstain_reason": _clip(verdict.get("abstain_reason"), 600),
        "candidate": {"node": candidate.get("node"), "bug": candidate.get("bug")}
        if candidate.get("node") else None,
        "mechanism": _clip(((verdict.get("mechanism") or {}).get("statement")), 600),
        "second_opinion": ({"corroborates": so.get("corroborates"),
                            "refutation": _clip(so.get("refutation"), 400)} if so else None),
        "declined": _clip(declined.get("skipped"), 200),
        "filed_bug": filed if filed.get("filed") else None,
    }
    if status == "error" and payload.get("error"):
        out["abstain_reason"] = _clip("the run failed: {}".format(payload["error"]), 300)
    return out


def _clip(text, n):
    text = (text or "").strip() if isinstance(text, str) else text
    if not text:
        return None
    return text if len(text) <= n else text[:n] + "..."


def reports_for(signatures, buildid, channel, product):
    """``[(uuid, protohash)]`` of the ingested, stack-bearing reports of these signatures on the
    build -- the spike's own crashes, one proto-signature cluster per distinct stack."""
    if not signatures or not buildid:
        return []
    try:
        build = utils.get_build_date(buildid)
        rows = (
            db.session.query(models.UUID.uuid, models.UUID.protohash)
            .select_from(models.UUID)
            .join(models.Build, models.Build.id == models.UUID.buildid)
            .join(models.Signature, models.Signature.id == models.UUID.signatureid)
            .filter(
                models.Signature.signature.in_(sorted(signatures)),
                models.Build.buildid == build,
                models.Build.channel == channel,
                models.Build.product == product,
                models.UUID.useless.is_(False),
                models.UUID.analyzed.is_(True),
            )
            .order_by(models.UUID.id)
            .all()
        )
        return [(u, p) for u, p in rows]
    except Exception:
        logger.error("spike: cannot list the reports of %s", buildid, exc_info=True)
        try:
            db.session.rollback()
        except Exception:  # pragma: no cover - defensive
            pass
        return []


def _has_frames(uuid):
    try:
        res, _info = models.CrashStack.get_by_uuid(uuid)
    except Exception:
        return False
    return bool((res or {}).get("frames"))


def replays_test_case(uuid):
    """Whether the report's page is a Bugzilla attachment (``utils.is_test_case_page``).

    An unreadable report is not one."""
    from crashclouseau import inspector

    try:
        return utils.is_test_case_page(inspector.get_crash_data(uuid, download=False).get("url"))
    except Exception:
        logger.warning("spike: cannot read the page of %s", uuid, exc_info=True)
        return False


def representative_uuid(signatures, buildid, channel, product, runs, fallback_uuid=None):
    """Choose a stored stack, preferring completed triage and then the earliest report.

    A Socorro sample can supply a report when no stored stack qualifies."""
    reports = reports_for(signatures, buildid, channel, product)
    done = {r["uuid"] for r in runs if r.get("status") == "done"}
    ordered = [u for u, _p in reports if u in done] + [u for u, _p in reports if u not in done]
    for uuid in ordered:
        if not _has_frames(uuid):
            continue
        if not replays_test_case(uuid):
            return uuid
        if uuid == fallback_uuid:
            fallback_uuid = None
    return fallback_uuid if fallback_uuid and not replays_test_case(fallback_uuid) else None


# --------------------------------------------------------------------------- #
# The brief
# --------------------------------------------------------------------------- #
def _frames_from_dump(raw):
    """Frames of the analysed thread straight from the processed crash, WITHOUT the build-node
    check ``inspector.inspect_stacktrace`` applies: this is for the prompt, and a stack whose
    frames were built at a slightly different revision is still what the model needs to read."""
    from crashclouseau import inspector

    dump = (raw or {}).get("json_dump") or {}
    if not dump and (raw or {}).get("java_exception"):
        return _frames_from_java_exception(raw)
    threads = dump.get("threads") or []
    n = inspector.thread_for_analysis(raw or {})
    if not isinstance(n, int) or not 0 <= n < len(threads):
        return []
    out = []
    for i, frame in enumerate((threads[n].get("frames") or [])[:50]):
        filename, node = inspector.get_path_node(frame.get("file"))
        out.append({"stackpos": i, "filename": filename or (frame.get("file") or ""),
                    "function": frame.get("function") or "", "line": frame.get("line") or -1,
                    "module": frame.get("module") or "", "node": node, "changesets": {}})
    return out


def _frames_from_java_exception(raw):
    """The JVM stack of a Fenix Java/Kotlin report, in the native frame shape, for the prompt.

    A Java report has no ``json_dump``: Socorro's ``java_exception.exception.values`` lists the
    exception chain innermost cause first, and the LAST value is the exception that was thrown
    -- on crash 3c426d92 (2026-09-15) ``values[0]`` is the ``KeyStoreException`` cause and
    ``values[-1]`` the ``ProviderException`` whose frames are ``java_stack_trace``'s. The
    function is ``module.function`` (``mozilla.components.lib.dataprotect.Keystore.generateKey``)
    because that is the symbol searchfox resolves; the binary-module column is a native notion
    and stays empty. R8's ``R8$$SyntheticClass`` frames (a lambda's synthetic class, no source
    file) are dropped: these frames are for the PROMPT only, and a frame with no file to read
    is one the investigator cannot act on (the stored stack, ``java.inspect_java_stacktrace``,
    keeps them under a borrowed file because its frames feed the hash). The line is what
    Socorro reports -- R8-remapped while ``java.trust_line_numbers`` is off, so each frame says
    ``line_trusted`` and the seed's ``line_numbers_trusted`` follows the pref."""
    values = (((raw or {}).get("java_exception") or {}).get("exception") or {}).get("values")
    if not values:
        return []
    frames = ((values[-1] or {}).get("stacktrace") or {}).get("frames") or []
    trusted = config.java_trust_line_numbers() or r8.retraced(raw)
    out = []
    for frame in frames[:50]:
        filename = (frame.get("filename") or "").strip()
        if filename == "R8$$SyntheticClass":
            continue
        module = (frame.get("module") or "").strip()
        function = (frame.get("function") or "").strip()
        out.append({"stackpos": len(out), "filename": filename,
                    "function": ".".join(x for x in (module, function) if x),
                    "line": frame.get("lineno") or -1, "module": "", "node": "",
                    "changesets": {}, "line_trusted": trusted and not frame.get("ambiguous")})
    return out


def _is_java_report(raw):
    """A JVM report: a Java exception (or its text) and NO minidump. A native Fenix crash
    carries ``json_dump`` like desktop's and is not one, even when Java frames sit around it."""
    raw = raw or {}
    return bool(raw.get("java_exception") or raw.get("java_stack_trace")) and not raw.get(
        "json_dump")


def _stack_text_for(frames, line_numbers_trusted=True, java=False):
    """Render spike stacks, passing only non-default flags to the shared formatter."""
    from crashclouseau.agent import orchestrator

    if not frames:
        return ""
    kw = {}
    if not line_numbers_trusted:
        kw["line_numbers_trusted"] = False
    if java:
        kw["java"] = True
    return orchestrator._stack_text(frames, **kw)


def _minimal_seed(uuid, uuid_info, esc):
    """What ``build_seed`` would have handed the ordinary agent, when it refused (no frames, or
    an off-stack crash with the off-stack path switched off): the report, its stack and the
    signature-level facts, with no candidates. Never lets one lookup failure lose the brief.

    Carries the two Fenix keys ``build_seed`` carries: ``java`` (a JVM report -- the stored
    stack is Java, or the processed crash has an exception and no minidump) and
    ``line_numbers_trusted`` (always for a native stack; the ``java.trust_line_numbers`` pref
    for a Java one). Every prompt consumer reads the seed dict, so a spike brief without them
    would print an R8 line as the crashing line."""
    from crashclouseau import inspector
    from crashclouseau.agent import orchestrator

    raw = None
    try:
        raw = inspector.get_crash_data(uuid)
    except Exception as exc:
        logger.warning("spike: could not fetch the processed crash %s: %s", uuid, exc)
    stack, _info = models.CrashStack.get_by_uuid(uuid)
    stored = (stack or {}).get("frames")
    frames = stored or _frames_from_dump(raw)
    frames = frames[: config.get_agent_max_seed_frames()]
    java = bool((uuid_info or {}).get("java")) or _is_java_report(raw)
    # Use the retrace flag from the source that supplied the frames.
    retraced = bool((_info or {}).get("r8_retraced")) if stored else r8.retraced(raw)
    line_numbers_trusted = (not java) or config.java_trust_line_numbers() or retraced
    info = {"signature": esc.signature, "product": esc.product, "channel": esc.channel}
    node = (uuid_info or {}).get("node") or _build_revision(esc)
    seed = {
        "uuid": uuid, "signature": esc.signature, "channel": esc.channel,
        "product": esc.product, "buildid": esc.buildid,
        "version": (raw or {}).get("version"), "frames": frames,
        "stack": _stack_text_for(frames, line_numbers_trusted, java), "candidates": [],
        "experts": [], "raw_crash": raw, "is_offstack": True, "offstack_reason": None,
        "build_node": node, "pin_rev": node,
        "prior_regressor_bugs": [], "prior_hints": [], "candidate_pushdates": {},
        "archetypes": [], "install_history": {}, "candidate_window": None,
        "java": java, "line_numbers_trusted": line_numbers_trusted,
    }
    seed["signature_trend"] = orchestrator._signature_trend(info, uuid_info or {}, esc.channel)
    seed["version_rates"] = orchestrator._version_rates(info, esc.channel)
    seed["hardware_noise"] = orchestrator._hardware_noise(info, esc.channel)
    seed["hardware_noise_all_channels"] = orchestrator._hardware_noise(info, all_channels=True)
    try:
        history = sigage.signature_history(esc.signature, esc.product, esc.channel)
        seed["signature_first_seen_buildid"] = history.get("first_seen")
        seed["signature_first_seen_any"] = history.get("first_seen_any")
        seed["signature_first_seen_channel"] = history.get("first_seen_channel")
        seed["signature_report_count"] = history.get("total")
        seed["signature_first_seen_ever"] = sigage.first_seen_ever(
            [esc.signature]).get(esc.signature)
    except Exception as exc:
        logger.warning("spike: signature history lookup failed for %s: %s", esc.signature, exc)
    if config.get_agent_signature_family()["enabled"]:
        try:
            seed.update(sigfamily.seed_facts(sigfamily.lookup(
                esc.signature, (raw or {}).get("proto_signature"), esc.product, esc.channel,
                esc.buildid)))
        except Exception as exc:  # pragma: no cover - the lookup never raises
            logger.warning("spike: signature family lookup failed for %s: %s", esc.signature, exc)
    # Apply the population check to fallback seeds too.
    seed["poison_population"] = orchestrator._poison_population(info, uuid_info, seed)
    return seed


def _build_revision(esc):
    """Resolve a build revision when report metadata is missing; return ``""`` on failure."""
    if not esc.buildid:
        return ""
    try:
        return tools.get_changeset(utils.get_build_date(esc.buildid), esc.channel,
                                   esc.product) or ""
    except Exception:
        logger.warning("spike: cannot resolve the revision of build %s", esc.buildid,
                       exc_info=True)
        return ""


def _window_for(uuid_info, seed):
    """The spiking build's pushlog window as candidate dicts, and a sentence saying how wide it
    was. Reuses the off-stack enumeration; empty on any failure (the investigator then works from
    blame and history)."""
    from crashclouseau.agent import orchestrator

    if seed.get("is_offstack") and seed.get("candidates"):
        window = [c for c in seed["candidates"] if c.get("score") is None]
        win = seed.get("candidate_window") or {}
        if window:
            return window, _extent(win.get("hours"), win.get("widened"))
    if not uuid_info or not uuid_info.get("buildid"):
        return [], None
    try:
        rising = sigtrend.is_rising(seed.get("signature_trend") or {})
        bounds = orchestrator._offstack_window(uuid_info, rising=rising)
        window = orchestrator._offstack_candidates(
            uuid_info, config.get_agent_offstack(), window=bounds)
        return window, _extent(bounds.get("hours"), bounds.get("widened"))
    except Exception as exc:
        logger.warning("spike: could not enumerate the pushlog window for %s: %s",
                       uuid_info.get("uuid"), exc)
        return [], None


def _extent(hours, widened):
    if hours:
        return "the {:.0f} hours before this build{}".format(
            hours, " (WIDENED past the previous build because the rate was already rising)"
            if widened else "")
    return "from the previous build to this one"


def build_spike_brief(esc, light=False):
    """Everything the investigator (and the filer) gets about one escalation. ``light`` skips
    the parts only the investigator needs -- the window, the other stacks, the ordinary runs --
    for a filing retry."""
    from crashclouseau.agent import orchestrator, triage

    uuid = esc.uuid
    payload = esc.payload or {}
    spike = payload.get("spike") or {}
    siblings = payload.get("siblings") or [esc.signature]
    _stack, uuid_info = models.CrashStack.get_by_uuid(uuid)
    seed = None
    try:
        seed = orchestrator.build_seed(uuid)
    except Exception as exc:
        logger.warning("spike: build_seed failed for %s: %s", uuid, exc)
    if seed is None:
        seed = _minimal_seed(uuid, uuid_info, esc)
    # THE CRASH'S OTHER NAMES (`sigfamily`, on the seed): the older name it was called before
    # this one and the spellings still live beside it join `siblings`, so the runs, the stacks,
    # our prior bugs and the venue are all looked up under every name of the crash.
    family = sigfamily.family_from_seed(seed)
    siblings = sorted(set(siblings) | set(sigfamily.spellings(family, esc.signature)))
    build_day = esc.build_day.isoformat() if esc.build_day else None
    brief = {
        "escalation_id": esc.id,
        "uuid": uuid,
        "signature": esc.signature,
        "siblings": siblings,
        "signature_family": family,
        "signature_predecessors": seed.get("signature_predecessors") or [],
        "signature_siblings": seed.get("signature_siblings") or [],
        "signature_family_first_seen_ever": seed.get("signature_family_first_seen_ever"),
        "product": esc.product,
        "channel": esc.channel,
        "version": seed.get("version"),
        "buildid": esc.buildid,
        "build_day": build_day,
        "spike": spike,
        "spike_sentence": payload.get("spike_sentence") or spikes.describe(
            spike, esc.channel, build_day, esc.buildid),
        "trend_sentence": spike_report.trend_sentence(seed.get("signature_trend")),
        "version_step": (seed.get("version_rates") or {}).get("step"),
        "first_seen_ever": seed.get("signature_first_seen_ever"),
        "first_seen": seed.get("signature_first_seen_buildid"),
        "first_seen_any": seed.get("signature_first_seen_any"),
        # The CHANNEL's own first-seen: what decides whether the spike is an appearance on this
        # channel and earns its `summary_prefix` (`spike_report.is_new_signature`).
        "first_seen_channel": seed.get("signature_first_seen_channel"),
        "is_hang": spike_report.is_hang(esc.signature, seed.get("raw_crash")),
        "pin_rev": seed.get("pin_rev") or (uuid_info or {}).get("node") or "",
        "raw_crash": seed.get("raw_crash"),
        "poison_population": seed.get("poison_population"),
        "stack_frames": {"frames": seed.get("frames") or [], "java": bool(seed.get("java"))},
        "facts": triage._crash_facts(seed),
        "stacks": [{"uuid": uuid, "stack": seed.get("stack") or ""}],
        "classic_runs": [],
        "candidates": {"onstack": [], "window": [], "window_extent": None},
        "candidate_nodes": {},
    }
    # A replay can be settled from the report alone. Skip the investigation's extra queries.
    if light or utils.is_test_case_page((brief["raw_crash"] or {}).get("url")):
        return brief
    cands = seed.get("candidates") or []
    onstack = [c for c in cands if c.get("score") is not None]
    if spike.get("kind") == "version_step":
        # The sampled release build may not mark the onset; supply cross-channel series instead.
        window, extent = [], None
        brief["version_series"] = versionstep.cycle_series(
            esc.product, siblings, spike.get("major"), esc.build_day)
    elif spike.get("kind") == "ping_rise" and not (spike.get("report") or {}).get("recent"):
        # An older report supplies a stack, so skip the pushlog window for its build.
        window, extent = [], None
    else:
        window, extent = _window_for(uuid_info, seed)
    brief["candidates"] = {"onstack": onstack, "window": window, "window_extent": extent}
    brief["candidate_nodes"] = {
        str(c.get("node") or "").lower(): c for c in onstack + window if c.get("node")}
    brief["classic_runs"] = classic_runs(siblings, esc.buildid, esc.channel)
    brief["stacks"] = _stacks(uuid, siblings, esc, seed)
    brief["daily"] = _daily_by_channel(esc.product, siblings)
    brief["coloaded"] = _coloaded(esc, siblings, seed)
    brief["component_choices"] = component_choices(seed)
    return brief


def _coloaded(esc, siblings, seed):
    """Compare loaded modules using the representative crash's scope."""
    from crashclouseau import coloaded

    raw = seed.get("raw_crash") or {}
    names = [esc.signature] + [s for s in siblings if s != esc.signature]
    return coloaded.for_signature(names, esc.product, esc.channel,
                                  raw.get("version") or seed.get("version"),
                                  raw.get("process_type"), raw.get("os_name"))


_DAILY_DAYS = 28


def _daily_by_channel(product, signatures):
    """Query the last 28 days across channels for the supplied signature spellings."""
    from crashclouseau.agent.tools import crashstats

    return crashstats.daily_counts(product or "Firefox", sorted(signatures), _DAILY_DAYS,
                                   "release_channel", "")


def _stacks(uuid, siblings, esc, seed):
    """The representative stack plus up to ``max_stacks - 1`` other proto-signature clusters of
    the same spike, each with its report-level facts -- a spike that is one defect under three
    stacks reads very differently from three unrelated crashes sharing a signature."""
    from crashclouseau import inspector
    from crashclouseau.agent import triage

    reports = reports_for(siblings, esc.buildid, esc.channel, esc.product)
    by_proto = {}
    for u, proto in reports:
        by_proto.setdefault(proto or u, []).append(u)
    total = len(reports)
    own_proto = next((p for p, us in by_proto.items() if uuid in us), None)
    stacks = [{
        "uuid": uuid, "protohash": own_proto, "stack": seed.get("stack") or "",
        "share": "{} of the {} ingested report{} on this build share this stack".format(
            len(by_proto.get(own_proto, [uuid])), total, "" if total == 1 else "s")
        if total else None,
    }]
    others = sorted(((p, us) for p, us in by_proto.items() if p != own_proto),
                    key=lambda kv: -len(kv[1]))
    limit = max(0, config.get_agent_spike_escalation()["max_stacks"] - 1)
    for proto, uuids in others[:limit]:
        other = next((u for u in uuids if _has_frames(u)), None)
        if other is None:
            continue
        res, other_info = models.CrashStack.get_by_uuid(other)
        frames = ((res or {}).get("frames") or [])[: config.get_agent_max_seed_frames()]
        facts = []
        try:
            raw = inspector.get_crash_data(other)
            facts = triage._crash_facts({
                "raw_crash": raw, "product": esc.product, "version": (raw or {}).get("version"),
                "buildid": esc.buildid})
        except Exception as exc:
            logger.warning("spike: could not fetch %s for the brief: %s", other, exc)
        stacks.append({
            "uuid": other, "protohash": proto, "facts": facts,
            # Mark every line untrusted if any frame is untrusted.
            "stack": _stack_text_for(frames, all(f.get("line_trusted", True) for f in frames),
                                     bool((other_info or {}).get("java"))),
            "share": "{} of the {} ingested reports share this stack".format(len(uuids), total),
        })
    return stacks


# --------------------------------------------------------------------------- #
# The run
# --------------------------------------------------------------------------- #
def run_spike_escalation(escalation_id):
    """RQ entrypoint: investigate one escalation and file. Never raises; the row records what
    happened (``done`` with a ``filing``, or ``error`` with the reason)."""
    esc = models.SpikeEscalation.get(escalation_id)
    if esc is None:
        logger.warning("spike: escalation %s does not exist", escalation_id)
        return
    if esc.status not in ("pending", "error"):
        logger.info("spike: escalation %s is %s; not running it again", escalation_id, esc.status)
        return
    if _decline_symbol_gap(esc):
        return
    esc.attempts = (esc.attempts or 0) + 1
    esc.set_status("running")
    # An analysed classification survives a restart; reuse its saved findings, not a rerun.
    analysed = (esc.payload or {}).get("raptor_lake_from") == "analysis"
    raptor = bool((esc.payload or {}).get("raptor_lake")) and not analysed
    try:
        findings, grounded = None, False
        brief = build_spike_brief(esc, light=raptor or analysed)
        if _decline_test_case(esc, brief):
            return
        if analysed:
            from crashclouseau.agent.spike_agent import SpikeFindings

            saved = esc.payload.get("findings")
            findings = SpikeFindings.model_validate(saved) if saved else None
            grounded = bool(esc.payload.get("grounded"))
        elif not raptor:
            from crashclouseau.agent import spike_agent  # lazy: pulls the SDK

            run = asyncio.run(spike_agent.run_spike_agent(brief))
            esc.add_usage(cost_usd=run.total_cost_usd, input_tokens=run.input_tokens,
                          output_tokens=run.output_tokens, cache_read_tokens=run.cache_read_tokens,
                          commit=False)
            findings, dropped = validate_findings(run.findings, brief)
            esc.merge_payload({
                "usage": run.usage(),
                "tool_calls": run.provenance,
                "result": _elide(run.result),
                "run_error": run.error,
                "grounded": run.grounded,
                "findings": findings.model_dump() if findings is not None else None,
                "dropped": dropped,
                "brief": _public_brief(brief),
            })
            logger.info("spike: escalation %s investigated (%s turns, $%.2f, %d tool calls, "
                        "findings=%s)", esc.id, run.num_turns, run.total_cost_usd or 0.0,
                        run.tool_calls, "yes" if findings is not None else "none")
            grounded = run.grounded
            external = _raptor_lake_external(esc, findings, grounded,
                                             config.get_agent_spike_escalation())
            if external is not None:
                esc.merge_payload({
                    "raptor_lake": external,
                    "raptor_lake_from": "analysis",
                    "raptor_lake_candidate_bugs": _candidate_bugs(brief),
                })
        # Record the filing before unlocking so `_own_prior_bugs` can find it.
        with bugzilla_apply.filing_lock() as held:
            if not held:
                filing = _lock_busy_filing(esc)
            elif (esc.payload or {}).get("raptor_lake"):
                filing = _file_raptor_lake(esc, brief, findings, grounded)
            else:
                filing = file_spike_bug(esc, brief, findings, grounded=grounded)
            esc.merge_payload({"filing": filing})
        esc.set_status("done")
        if filing.get("filed"):
            logger.info("spike: escalation %s -> bug %s (%s)", esc.id, filing.get("bug"),
                        filing.get("mode"))
        else:
            logger.info("spike: escalation %s not filed -- %s", esc.id, filing.get("skipped"))
        # Record links locally after the filing decision.
        if not raptor:
            samesite.record_for_spike(
                esc, findings.culprit.node if findings is not None and findings.culprit else None)
    except Exception as exc:
        logger.error("spike: escalation %s failed", escalation_id, exc_info=True)
        try:
            esc.set_status("error", error="{}: {}".format(type(exc).__name__, exc))
        except Exception:  # pragma: no cover - best-effort
            pass


def _public_brief(brief):
    """The parts of the brief worth persisting: what the model was shown, minus the payloads
    that are reproducible from Socorro."""
    cands = brief.get("candidates") or {}
    return {
        "uuid": brief.get("uuid"),
        "stacks": [{"uuid": s.get("uuid"), "share": s.get("share")} for s in brief.get("stacks") or []],
        "classic_runs": brief.get("classic_runs"),
        "onstack": len(cands.get("onstack") or []),
        "window": len(cands.get("window") or []),
        "window_extent": cands.get("window_extent"),
        "is_hang": brief.get("is_hang"),
        "daily": brief.get("daily"),
        "coloaded": brief.get("coloaded"),
        "trend_sentence": brief.get("trend_sentence"),
        "version_step": brief.get("version_step"),
        "first_seen_ever": brief.get("first_seen_ever"),
        "first_seen_channel": brief.get("first_seen_channel"),
        "new_signature": spike_report.is_new_signature(brief),
        "signature_predecessors": [p.get("signature") for p in
                                   brief.get("signature_predecessors") or [] if p.get("signature")],
        "signature_siblings": [s.get("signature") for s in
                               brief.get("signature_siblings") or [] if s.get("signature")],
    }


def _elide(text):
    text = text or ""
    if len(text) <= _RAW_HEAD + _RAW_TAIL:
        return text
    return "{}\n\n[... {} chars elided ...]\n\n{}".format(
        text[:_RAW_HEAD], len(text) - _RAW_HEAD - _RAW_TAIL, text[-_RAW_TAIL:])


def _is_node(text):
    return len(text) >= _MIN_NODE and set(text) <= _HEX


def _known_candidate(node, candidate_nodes):
    for known, cand in (candidate_nodes or {}).items():
        if known.startswith(node) or node.startswith(known):
            return cand
    return None


def validate_findings(findings, brief):
    """What the investigator said, checked against what it was given. Returns
    ``(findings, dropped)``: the findings with anything unverifiable removed, and a list of what
    was removed and why (persisted, so a systematic model habit is measurable).

    * a culprit must name a real changeset: one of the brief's candidates (prefix match either
      way), or one hg resolves whose push predates the spiking build -- otherwise it is dropped,
      and the prose keeps whatever the summary said about it;
    * an evidence item with no source is not evidence; it is dropped."""
    if findings is None:
        return None, []
    dropped = []
    culprit = findings.culprit
    in_window = False
    if culprit is not None:
        node = culprit.node
        cand = _known_candidate(node, brief.get("candidate_nodes")) if _is_node(node) else None
        if cand is not None:
            culprit.node = str(cand.get("node") or node)
            if culprit.bug is None and cand.get("bug"):
                culprit.bug = cand["bug"]
            in_window = True
        elif _is_node(node):
            pushdate = _pushdate(node, brief.get("channel"))
            build = utils.get_build_date(brief.get("buildid")) if brief.get("buildid") else None
            if pushdate is None:
                dropped.append("culprit {}: not a changeset hg knows".format(node))
                findings.culprit = None
            elif build is not None and _aware(pushdate) > _aware(build):
                dropped.append("culprit {}: landed after the spiking build".format(node))
                findings.culprit = None
        else:
            dropped.append("culprit {!r}: not a changeset hash".format(node))
            findings.culprit = None
    kept = []
    for item in findings.evidence:
        if item.claim and item.source:
            kept.append(item)
        elif item.claim:
            dropped.append("evidence without a source: {}".format(item.claim[:120]))
    findings.evidence = kept
    brief["culprit_in_window"] = in_window
    return findings, dropped


def _aware(dt):
    if isinstance(dt, datetime):
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dt


def _pushdate(node, channel):
    """When ``node`` landed, as a tz-aware datetime, or ``None``.

    ``sigage.pushdate_for_node`` answers in hg's own shape, ``[epoch, tzoffset]``, and
    ``validate_findings`` compares the answer to the build's datetime. Handed the list as-is, that
    comparison raised ``TypeError: '>' not supported between instances of 'list' and
    'datetime.datetime'`` -- AFTER Claude Fable 5.1 had run and been paid for -- and the beta
    cookie-WAL escalation of 2026-09-07 (row 3) burned both its attempts on it. The unit tests
    had mocked THIS function with a datetime, so the shape mismatch was never exercised; the
    test now mocks the sigage call underneath."""
    try:
        return sigage.to_datetime(sigage.pushdate_for_node(node, channel or "nightly"))
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Filing
# --------------------------------------------------------------------------- #
def _components_of(product, timeout=30):
    """Return active component names, an empty collection for closed products, or None."""
    details = _product_details(product, timeout)
    return details[1].keys() if details is not None else None


def _product_details(product, timeout=30):
    """Read and cache a product's canonical name and active component descriptions."""
    if not product:
        return None
    key = product.casefold()
    if key.endswith("graveyard"):
        return product, {}
    if key in _PRODUCT_COMPONENTS:
        return _PRODUCT_COMPONENTS[key]

    try:
        base = re.sub(r"/bug/?$", "", bugzilla_apply._bz_rest())
        r = net.get("{}/product".format(base),
                    params={"names": product,
                            "include_fields": "name,is_active,components.name,"
                                              "components.is_active,components.description"},
                    timeout=timeout)
        r.raise_for_status()
        for entry in r.json().get("products") or ():
            if (entry.get("name") or "").casefold() != key:
                continue
            components = entry.get("components") if entry.get("is_active", True) else None
            descriptions = {c["name"]: " ".join((c.get("description") or "").split())
                            for c in components or () if c.get("name") and c.get("is_active", True)}
            details = entry["name"], descriptions
            _PRODUCT_COMPONENTS[key] = details
            return details
    except Exception:  # noqa: BLE001
        logger.warning("spike: could not read the components of %r", product, exc_info=True)
    return None


def _product_name(product):
    details = _PRODUCT_COMPONENTS.get(product.casefold())
    return details[0] if details is not None else product


def _eligible_product(product, foreign):
    product = (product or "").strip()
    key = product.casefold()
    if not key or any(key == name.casefold() for name in foreign):
        return None
    return _product_name(product)


def named_component(product, component, foreign=(), components_of=None):
    """Return a confirmed active Bugzilla pair, matching names case-insensitively."""
    product = _eligible_product(product, foreign)
    component = (component or "").strip()
    if not (product and component):
        return None
    components = (components_of or _components_of)(product)
    if components is not None:
        if component in components:
            return _product_name(product), component
        key = component.casefold()
        for name in components:
            if name.casefold() == key:
                return _product_name(product), name
        logger.info("component: %s :: %s is not an active Bugzilla component", product, component)
    return None


def component_choices(seed):
    """Return ``{"product", "components": [[name, description]]}`` for a General stack.

    Use the JVM significant frame, else the stack's moz.build pair. Return ``None``
    unless that pair is General in a product with a readable, short component list.
    """
    seed = seed or {}
    try:
        significant, ranked = bugcomponents.jvm_significant(seed)
        pair = (significant or {}).get("component")
        if not pair:
            frames = ranked or [f.get("filename") for f in seed.get("frames") or ()
                                if isinstance(f, dict)]
            pair = bugcomponents.file_components([], frames, ranked=bool(ranked)).get("stack")
    except Exception:  # noqa: BLE001
        logger.warning("component: could not map the stack for %s", seed.get("uuid"),
                       exc_info=True)
        return None
    if not pair or pair[1] != "General":
        return None
    details = _product_details(pair[0])
    if details is None:
        return None
    product, descriptions = details
    if not 0 < len(descriptions) <= _MAX_COMPONENT_CHOICES:
        return None
    return {"product": product,
            "components": [[name, descriptions[name]]
                           for name in sorted(descriptions, key=str.casefold)]}


def _component_from_signature_bugs(signature, crash_product, components_of=None):
    """Choose a signature's most common filing pair, preferring open bugs.

    Exclude foreign products and known inactive pairs; return (None, None) if none remain.
    """
    foreign = config.get_other_app_products(crash_product)
    components_of = components_of or cache(_components_of)
    try:
        params = {
            "include_fields": "id,product,component,status,resolution,cf_crash_signature",
            "f1": "cf_crash_signature", "o1": "substring", "v1": signature,
        }
        r = net.get(bugzilla_apply._bz_rest(), params=params, timeout=30)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception:  # noqa: BLE001
        logger.warning("spike: signature bug lookup failed for %r", signature, exc_info=True)
        return None, None

    def usable(b):
        if not bugzilla_apply._row_is_about(b, signature):
            return False
        if not (b.get("product") and b.get("component")) or b.get("product") in foreign:
            return False
        components = components_of(b["product"])
        return components is None or b["component"] in components

    rows = [b for b in bugs if usable(b)]
    if not rows:
        return None, None
    is_open = [b for b in rows if (b.get("resolution") or "") == ""]
    pool = is_open or rows
    pair, _n = Counter((b["product"], b["component"]) for b in pool).most_common(1)[0]
    return pair


def _cited_paths(findings):
    """Extract unique file paths from evidence sources, in citation order."""
    paths = []
    for ev in (findings.evidence if findings is not None else ()):
        for path in _SOURCE_PATH.findall(_SOURCE_URL.sub("", ev.source or "")):
            if path not in paths:
                paths.append(path)
    return paths


def _code_components(paths, foreign, rules, components_of, limit):
    """Map paths outside tests and STACK_SKIP; limit resolved pairs before filtering.
    Exclude foreign products and check Bugzilla's active list when available."""
    mapped = (bugcomponents.component_for(path, rules) for path in paths
              if path and not path.startswith(bugcomponents.STACK_SKIP) and not bugcomponents.is_test(path))
    out = []
    for product, component in islice(filter(None, mapped), limit):
        if product in foreign:
            continue
        components = components_of(product)
        if components is None or component in components:
            out.append((product, component))
    return out


def _pick_component(pcs, ranked=False):
    """First pair for ranked frames, otherwise most frequent (ties favor the first)."""
    if not pcs:
        return None
    if ranked:
        return pcs[0]
    return Counter(pcs).most_common(1)[0][0]


def resolve_component(findings, signature, crash_product, stack=None, raw_crash=None):
    """Resolve a filing component using ranked JVM frames when available.

    Refine General within the same product using the significant frame, then file history.
    """
    stack = stack or {}
    significant, ranked = bugcomponents.jvm_significant(dict(stack, raw_crash=raw_crash))
    frames = ranked or [f.get("filename") for f in stack.get("frames") or []]

    @cache
    def load_rules():
        # Cache empty maps too: _load does not cache failed fetches.
        return bugcomponents._load()

    components_of = cache(_components_of)
    candidates = _component_candidates(findings, signature, crash_product, frames, load_rules,
                                       bool(ranked), components_of)
    fallback = None
    for candidate in candidates:
        if candidate[1] != "General":
            return candidate
        if fallback is None:
            fallback = candidate

    product, component, how = fallback
    # The spike keeps its product: only a frame of the same product refines General.
    frame = (significant or {}).get("component")
    if frame and frame[0] == product and frame[1] != "General":
        names = components_of(product)
        if names is None or frame[1] in names:
            return product, frame[1], "moz.build of {}".format(significant["function"])
    if frames and load_rules():
        refined = bugcomponents.history_component(
            product, frames, report_bug._bugs_product_component, components_of,
            rules=load_rules())
        if refined:
            return product, refined, "the file history of the stack"
    return product, component, how


def _component_candidates(findings, signature, crash_product, frames, load_rules, ranked,
                          components_of):
    """Yield ``(product, component, how)`` candidates lazily, best first.

    The investigator's pair once Bugzilla confirms it, then signature bugs. Next cited
    files and stack frames within the investigator's product, then its General component,
    which ends the list. Otherwise cited files, stack frames, then the crash-product
    default. ``ranked`` frames (most significant first) give their first pair instead of
    the most common one.
    """
    foreign = config.get_other_app_products(crash_product)
    pick = (named_component(findings.product, findings.component, foreign, components_of)
            if findings is not None else None)
    if pick:
        yield pick[0], pick[1], "investigator"
    product, component = _component_from_signature_bugs(signature, crash_product, components_of)
    if product and component:
        yield product, component, "the signature's existing bugs"
    named = _eligible_product(findings.product, foreign) if findings is not None else None
    cited = _cited_paths(findings)
    rules = load_rules() if cited or frames else {}
    code = []
    if rules:
        for paths, how, limit, prefer_first in (
                (cited, "moz.build of the cited files", None, False),
                (frames, "moz.build of the stack", bugcomponents.STACK_WINDOW, ranked)):
            pcs = _code_components(paths, foreign, rules, components_of, limit)
            eligible = [pc for pc in pcs if pc[0] == named] if named else pcs
            pc = _pick_component(eligible, prefer_first)
            if pc:
                yield pc[0], pc[1], how
            if named:
                code.append((pcs, how, prefer_first))
    if named and "General" in (components_of(named) or ()):
        yield named, "General", "the investigator's product"
        return
    for pcs, how, prefer_first in code:
        pc = _pick_component(pcs, prefer_first)
        if pc:
            yield pc[0], pc[1], how
    product, component = _FALLBACK_COMPONENT.get(crash_product, ("Core", "General"))
    yield product, component, "fallback"


def _pick_venue(existing, build_day):
    """Which open bug gets the comment: the newest one filed for this spike (created from the day
    before the spike day on) if any -- somebody is already on it -- else the oldest."""
    if not existing:
        return None
    start = None
    if build_day:
        start = datetime.combine(build_day, datetime.min.time(), tzinfo=timezone.utc) - timedelta(days=1)
    recent = []
    for b in existing:
        created = _parse_ts(b.get("creation_time"))
        if start is not None and created is not None and created >= start:
            recent.append((created, b))
    if recent:
        return max(recent, key=lambda t: t[0])[1], True
    return sorted(existing, key=lambda b: b.get("id", 0))[0], False


def _bug_state(bug_id, token):
    """Read one bug with the token: it may be restricted, unlike in the anonymous venue lookup."""
    try:
        r = net.get("{}/{}".format(bugzilla_apply._bz_rest(), bug_id),
                    headers={"X-Bugzilla-API-Key": token},
                    params={"include_fields": "resolution,dupe_of,cf_last_resolved,assigned_to"},
                    timeout=30)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("spike: could not read bug %s: %s", bug_id, exc)
        return None
    if not bugs:
        return None
    b = bugs[0]
    return {"resolution": (b.get("resolution") or "").upper(),
            "resolved": sigage.to_datetime(b.get("cf_last_resolved")),
            "dupe_of": b.get("dupe_of"),
            "assigned_to": b.get("assigned_to") or ""}


def _own_filings(signatures):
    out = {}
    for rows in (models.Dossier.filings_on(signatures),
                 models.SpikeEscalation.filings_on(signatures)):
        for record in rows or []:
            kept = out.setdefault(record["bug"], {
                "signatures": set(), "bucket": "", "bucket_title": "",
            })
            kept["signatures"].add(record["signature"])
            # A comment can omit the original bucket.
            if not (kept["bucket"] or kept["bucket_title"]):
                kept.update(bucket=record["bucket"], bucket_title=record["bucket_title"])
    return out


def _matches_bucket(record, bucket, bucket_title):
    """Match the current bucket by key, or by title if it has no key."""
    if bucket:
        from crashclouseau import hang

        return str(record.get("bucket") or "") in hang.bucket_aliases(bucket)
    return bool(bucket_title) and str(record.get("bucket_title") or "") == bucket_title


def _own_duplicate_targets(signature, family, signatures, token, *, bucket="", bucket_title=""):
    """Read prior bugs with the token, then follow duplicate links anonymously."""
    own = {s.lower() for s in utils.lambda_siblings(signature)}
    relations = {
        name: match["relation"]
        for name, match in bugzilla_apply._family_spelling_map(signature, family).items()
    }
    sources = []
    for bug, record in _own_filings(signatures).items():
        if (record["bucket"] or record["bucket_title"]) and not _matches_bucket(
                record, bucket, bucket_title):
            continue
        state = _bug_state(bug, token)
        if not state or state["resolution"] != "DUPLICATE" or not state.get("dupe_of"):
            continue
        matches = {
            None if name.lower() in own else relations.get(name, "sibling")
            for name in record["signatures"]
        }
        sources.append((bug, state["dupe_of"], state["resolved"], matches))
    return bugzilla_apply._follow_duplicate_venues(sources)


def _own_prior_bugs(signatures, bucket=None, bucket_title=None):
    """The bugs WE filed on these signatures, from the database, as ``{"bug", "bucket_match"}``
    records -- the ordinary filer's ``filed_bug`` records and the spike table, newest spike
    filing first. ``bucket_match`` is an exact identity match: the same stack KEY, or -- for a
    bucket with no key -- the same recorded title, which is enough to comment on our own bug
    but never enough to call a filing a different bucket (a title is not an identity). A legacy
    filing with no recorded bucket, or one whose bucket differs, is ``False``. Neither lookup
    may raise into the filer."""
    bucket = str(bucket or "")
    bucket_title = str(bucket_title or "")
    scoped = bool(bucket or bucket_title)

    out = []
    try:
        prior = (models.SpikeEscalation.prior_bug_for(
            signatures, bucket=bucket or None, bucket_title=bucket_title or None)
            if scoped else models.SpikeEscalation.prior_bug_for(signatures))
        if isinstance(prior, int):
            prior = {"bug": prior}
        if prior and prior.get("bug"):
            out.append({"bug": int(prior["bug"]),
                        "bucket_match": _matches_bucket(prior, bucket, bucket_title)})
    except Exception:  # pragma: no cover - defensive
        pass
    for sig in signatures:
        try:
            filed = (models.Dossier.already_filed_for_signature(
                sig, bucket=bucket or None, bucket_title=bucket_title or None)
                if scoped else models.Dossier.already_filed_for_signature(sig)) or {}
        except Exception:  # pragma: no cover - defensive
            filed = {}
        bug = filed.get("bug") if isinstance(filed, dict) else None
        if bug:
            try:
                out.append({"bug": int(bug),
                            "bucket_match": _matches_bucket(filed, bucket, bucket_title)})
            except (TypeError, ValueError):
                continue
    seen = []
    unique = []
    for record in out:
        if record["bug"] not in seen:
            seen.append(record["bug"])
            unique.append(record)
    return unique


_DISMISSED = frozenset({"WONTFIX", "INVALID"})


def resolve_venue_below_public(signatures, product, buildid, token, *, bucket=None,
                               bucket_title=None):
    """Find a fallback venue or fixed-bug decline; return ``None`` if none applies.

    Inspect our prior filings in lookup order: reuse open restricted bugs or
    matching public bucket bugs; decline FIXED bugs resolved after the build;
    reuse WONTFIX/INVALID bugs when no bucket is requested or the bucket matches.
    For a requested bucket, open public bugs with unknown identity return
    ``own_unknown_bucket`` for the caller to decline.
    If no prior filing applies, check public FIXED bugs resolved after the build.
    For dismissed bugs, a failed visibility lookup sets ``public=True`` to keep
    restricted analysis off a possibly public venue. Resolution dates are a
    proxy; this does not check fix landings or uplifts.
    """
    build_dt = sigage.to_datetime(str(buildid)) if buildid else None
    matching_bucket = bool(bucket or bucket_title)
    for prior in _own_prior_bugs(signatures, bucket=bucket, bucket_title=bucket_title):
        bug = prior["bug"]
        state = _bug_state(bug, token)
        if not state:
            continue
        if not state["resolution"]:
            # OPEN, and the public lookup did not return it. RESTRICTED is the case this branch
            # was written for. But a PUBLIC bug of ours that the lookup did not return simply
            # does not carry the signature any more: a BUCKET bug (filed without it, on a
            # signature a [meta] holds) or one a human edited the signature off -- 2071528, made
            # the audio-session bucket by :jstutte on 2026-09-14, collected our `nsSegmentedBuffer`
            # spike comment the next day through exactly this branch. Anonymous BMO returns a
            # public bug and omits a restricted one (`bugzilla_apply._bugs_by_id`), which tells
            # the two apart; unreadable keeps today's answer, so a disclosure case cannot be
            # opened by a flaky read.
            visible = bugzilla_apply._bugs_by_id([bug])
            if visible is not None and any(r.get("id") == bug for r in visible):
                if prior["bucket_match"]:
                    # Bucket bugs intentionally carry no crash signature. The database lookup
                    # above selected this exact bucket, so this public bug is its venue; without
                    # the identity check a later episode would file the same bucket again.
                    return {"id": bug, "kind": "own_bucket",
                            "assigned_to": state["assigned_to"]}
                if matching_bucket:
                    # Ours, but not recorded as THIS bucket: a legacy filing with no identity,
                    # or a bucket with no key (a non-hang) under another title. It cannot
                    # safely receive this bucket's comment, and a new bug would defeat the
                    # fail-closed dedup -- one bug per signature where the cause cannot be told.
                    return {"id": bug, "kind": "own_unknown_bucket",
                            "assigned_to": state["assigned_to"]}
                logger.info("spike: our open bug %s is public but no longer carries the "
                            "signature (a bucket bug, or edited off) -- not a venue", bug)
                continue
            return {"id": bug, "kind": "own_restricted", "assigned_to": state["assigned_to"]}
        if state["resolution"] == "FIXED" and build_dt is not None and state["resolved"] is not None \
                and _aware(state["resolved"]) > _aware(build_dt):
            return {"id": bug, "kind": "fixed", "resolved": state["resolved"],
                    "assigned_to": state["assigned_to"]}
        if state["resolution"] in _DISMISSED and (prior["bucket_match"] or not matching_bucket):
            visible = bugzilla_apply._bugs_by_id([bug])
            public = visible is None or any(r.get("id") == bug for r in visible)
            return {"id": bug, "kind": "own_dismissed", "public": public,
                    "assigned_to": state["assigned_to"]}
    if build_dt is None:
        return None
    try:
        fixed = bugzilla_apply._fixed_bugs_about(signatures[0], product, follow_duplicates=True)
    except Exception:  # pragma: no cover - the lookup already swallows
        fixed = []
    for bug, resolved in fixed:
        if resolved is not None and _aware(resolved) > _aware(build_dt):
            return {"id": bug["id"], "kind": "fixed", "resolved": resolved,
                    "assigned_to": bug.get("assigned_to") or ""}
    return None


def _needinfo_person_for(findings, brief):
    culprit = findings.culprit if findings is not None else None
    if culprit is None or not culprit.node:
        return {}
    channel = brief.get("channel")
    candidate = {"node": culprit.node, "bug": culprit.bug}
    try:
        person = report_bug._needinfo_person(candidate, channel)
        if not person:
            info = sigage.json_rev(culprit.node, channel or "nightly") or {}
            if info.get("user"):
                person = report_bug._needinfo_person(
                    dict(candidate, author=info["user"]), channel)
        return person or {}
    except Exception:
        logger.warning("spike: could not resolve the culprit's author", exc_info=True)
        return {}


def _lock_busy_filing(esc):
    """Return a retryable decline for lock contention."""
    return {"filed": False, "retry": True, "at": datetime.now(timezone.utc).isoformat(),
            "signature": (esc.signature or "").strip(), "channel": esc.channel,
            "buildid": esc.buildid, "uuid": esc.uuid,
            "skipped": bugzilla_apply.FILING_LOCK_BUSY.format(bugzilla_apply.filing_lock_wait())}


def file_spike_bug(esc, brief, findings, grounded=True):
    """Post a spike to a selected venue or create a bug; return the filing result.

    ``retry: True`` marks a decline that may clear later.
    """
    channel = esc.channel
    product = esc.product
    signature = (esc.signature or "").strip()
    cfg = config.get_agent_spike_escalation()
    now = datetime.now(timezone.utc)
    # No Socorro product on the record: `product` HERE is the BMO product the spike was filed
    # into (`html.py` renders it as the component column); the crash's product is the row's.
    result = {"filed": False, "at": now.isoformat(), "signature": signature, "channel": channel,
              "buildid": esc.buildid, "uuid": esc.uuid}
    raw = brief.get("raw_crash") or {}
    try:
        signals = sensitive.memory_unsafe_signals(raw) if raw else []
    except Exception:
        signals = []
    population = sensitive.population_signal(brief.get("poison_population"))
    if population:
        signals.append(population)
    try:
        details = report_bug.fetch_crash_reason(esc.uuid) if esc.uuid else {}
    except Exception:
        details = {}
    stack = brief.get("stack_frames") or {}
    link_regressor = bool(brief.get("culprit_in_window")) and grounded
    # Record the disclosure decision before filing gates so declines and write failures
    # retain the flags used by the public views.
    screened = _screen(brief, findings, grounded, details, stack, link_regressor)
    restricted = restricted_bugs = None
    withheld, withdrawn = bool(signals), set()
    if screened is None:
        result["restricted"] = "unchecked"
    else:
        restricted = screened["restricted"]
        restricted_bugs = ([screened["culprit_bug"]] if restricted == "regressor"
                           else screened["left"])
        withheld = withheld or bool(restricted)
        withdrawn = set(screened["withdrawn"]) if not withheld else set()
        result["screened"] = True
        if screened["culprit_bug"] and restricted != "regressor":
            # Keep public culprit IDs for later deduplication.
            result["culprit_bug"] = screened["culprit_bug"]
        if withheld:
            result["restricted"] = restricted or "memory_safety"
        elif withdrawn:
            result["withdrawn_refs"] = len(withdrawn)
        if screened["findings_withheld"]:
            result["findings_withheld"] = True
    disabled = _filing_disabled_reason(product)
    if disabled:
        return dict(result, skipped=disabled)
    token = config.get_bugzilla_token()
    if not token:
        return dict(result, skipped="no Bugzilla API token configured")
    if bugzilla_apply._is_unsymbolicated(signature):
        return dict(result, skipped="signature is unsymbolicated ({})".format(signature))
    culprit = findings.culprit if findings is not None else None
    excluded = bugzilla_apply.skipped_regressor(culprit.bug if culprit is not None else None)
    if excluded:
        return dict(result, skipped=bugzilla_apply._SKIPPED_REGRESSOR.format(excluded))
    backout = _culprit_backout(findings, grounded, channel, esc.buildid)
    if backout is not None:
        return dict(result, culprit_backedout_by=backout["node"],
                    skipped=_backout_decline(culprit, backout, esc.buildid))
    if screened is None:
        return dict(result, retry=True, skipped=(
            "could not check whether the bugs the analysis names are public; not risking a "
            "disclosure"))
    # Search family names and the internal caller of an R8 helper.
    family = brief.get("signature_family") or {}
    siblings = brief.get("siblings") or [signature]
    outline = utils.outline_signature(signature, stack.get("frames"))
    existing = bugzilla_apply._open_bugs_for_signature(
        signature, family=family, product=product, extra=(outline,) if outline else ())
    if existing is None:
        return dict(result, retry=True, skipped="signature lookup failed; not risking a duplicate")
    existing, other_app = bugzilla_apply._split_by_application(existing, product)
    existing, meta_bugs = bugzilla_apply._split_out_metas(existing)
    # Resolve the bucket before looking below public signature venues. Bucket bugs carry no
    # signature, so only the stored key/title can find a prior filing of the same bucket.
    bucket_title = None
    bucket_key = ""
    if meta_bugs and grounded and findings is not None:
        bucket_title = spike_report.spike_bucket_title(brief, findings)
        if bucket_title:
            bucket_key = spike_report.spike_bucket_key(brief)
    targets = _own_duplicate_targets(signature, family, siblings, token,
                                     bucket=bucket_key, bucket_title=bucket_title)
    targets, _ = bugzilla_apply._split_by_application(targets, product)
    targets, _ = bugzilla_apply._split_out_metas(targets)
    if targets:
        # An exact-signature tracker can rule out a sibling target.
        merged = bugzilla_apply._merge_duplicate_targets(existing, targets)
        preferred = bugzilla_apply._prefer_own_signature(merged + meta_bugs, product)
        existing, _ = bugzilla_apply._split_out_metas(preferred)
    # Include the counts in drafts used for venue and novelty checks.
    brief["population_table"] = _population_table(esc, signature)
    if brief["population_table"]:
        result["population_table"] = brief["population_table"]
    mode = cfg["comment_on_existing"]
    venue = for_spike = None
    related = []
    predating = []
    landing_unresolved = False
    different = []
    selection = None

    def choose(rows):
        if _names_a_regression(findings, grounded):
            return _regression_venue(rows, findings.culprit, esc, signature)
        venue, for_spike = _pick_venue(
            [b for b in rows if not b.get("summary_only")] or rows,
            esc.build_day) or (None, False)
        return venue, for_spike, [], False

    if existing and mode != "file_new" and not withheld:
        def draft():
            return _without_withdrawn(spike_report.build_spike_comment(
                brief, findings, details=details, stack=stack, link_regressor=link_regressor,
                grounded=grounded, as_comment=True), withdrawn, screened)

        if mode == "skip":
            pick = bugzilla_apply._first
            existing = bugzilla_apply._cf_first(existing)
        else:
            pick = choose
        selection, different = bugzilla_apply._pick_same_defect(existing, pick, draft)
        rejected = {d["bug"] for d in different}
        existing = [b for b in existing if b["id"] not in rejected]
        if different:
            result["different_defect"] = different
    if existing and mode == "skip" and not withheld:
        named = _pick_venue(existing, esc.build_day)[0]
        return dict(result, skipped="open bug {}{} exists".format(
            named["id"], bugzilla_apply._via_clause(named)), **bugzilla_apply._via_fields(named))
    if existing and mode == "file_new":
        related = sorted(b["id"] for b in existing)
    elif existing:
        venue, for_spike, predating, landing_unresolved = selection or choose(existing)
    public_venue_declined = None
    if venue is not None and withheld:
        public_venue_declined, venue = venue["id"], None
    if venue is not None and bugzilla_apply._summary_only(
            venue, culprit.bug if culprit is not None else None):
        return dict(result, **bugzilla_apply._summary_only_decline(venue))
    if venue is not None and for_spike and venue.get("regressed_by"):
        return dict(result, bug=venue["id"], skipped=(
            "bug {} was filed for this spike and already names its regressor ({})".format(
                venue["id"], ", ".join("bug {}".format(b) for b in venue["regressed_by"]))))
    # Check prior filings and public FIXED bugs when no public venue was selected.
    # Fixed declines write nothing; skip mode also declines other fallback venues.
    venue_kind = "open" if venue is not None else None
    if venue is None:
        rise_since = _rise_since((esc.payload or {}).get("spike") or {})
        below = resolve_venue_below_public(
            siblings, product, _fixed_cutoff(esc.buildid, rise_since), token,
            bucket=bucket_key or None, bucket_title=bucket_title or None)
        if below is not None and below["kind"] == "fixed":
            return dict(result, bug=below["id"], venue_kind="fixed",
                        skipped=_fixed_decline(below, esc.buildid, rise_since))
        if below is not None and below["kind"] == "own_unknown_bucket":
            return dict(result, bug=below["id"], venue_kind="own_unknown_bucket",
                        skipped=("our earlier bug {} on this signature is not recorded as this "
                                 "bucket; not risking a duplicate or posting this bucket to the "
                                 "wrong bug".format(below["id"])))
        if below is not None and mode == "skip":
            return dict(result, bug=below["id"],
                        skipped="open bug {} exists".format(below["id"]))
        if below is not None and withheld and (
                below["kind"] == "own_bucket"
                or (below["kind"] == "own_dismissed" and below.get("public"))):
            # Keep restricted analysis off public fallback venues.
            if public_venue_declined is None:
                public_venue_declined = below["id"]
            below = None
        if below is not None:
            venue = {"id": below["id"], "assigned_to": below.get("assigned_to") or "",
                     "public": below["kind"] != "own_restricted" and below.get("public", True)}
            venue_kind = below["kind"]
            for_spike = False
    if venue is None and not meta_bugs:
        hidden = bugzilla_apply._hidden_duplicate_bug(
            signature, product, spellings=bugzilla_apply._family_spellings(signature, family),
            max_age_days=config.get_agent_autofile(channel, product=product).get(
                "hidden_duplicate_days"))
        if hidden:
            return dict(result, **bugzilla_apply._hidden_duplicate_result(hidden))
    # A BUCKET-HOLDER SIGNATURE (an open [meta] tracker carries it): no bug titled by the
    # signature may be filed beside the tracker (:jstutte, bugs 2073349 c1 and 2069191 c5). A
    # grounded analysis that names its cause files a BUCKET bug -- titled for the cause, no
    # signature, blocking the tracker (`spike_report.build_spike_preview`). A spike with nothing
    # to name is SIGNATURE-LEVEL information, and the signature lives on the tracker: the volume
    # goes there as a comment, with no needinfo -- the tracker's people are its audience, the way
    # a human's volume note is (bug 1866944 comment 28).
    if venue is None and meta_bugs:
        if not bucket_title:
            if withheld:
                # The tracker is public. Without a bucket title, neither a restricted
                # bucket filing nor a public comment is allowed here.
                if restricted:
                    return dict(result, skipped=(
                        "{}; the spike is held by [meta] bug {} and the analysis names no "
                        "bucket, so it was not posted publicly".format(
                            bugzilla_apply._RESTRICTED_SHORT[restricted], meta_bugs[0]["id"])))
                return dict(
                    result,
                    memory_unsafe_signals=signals,
                    skipped=("memory-safety spike is held by [meta] bug {}; the analysis names "
                             "no bucket, so it was not posted publicly".format(
                                 meta_bugs[0]["id"])),
                )
            venue = {"id": meta_bugs[0]["id"], "assigned_to": ""}
            venue_kind = "meta"
            for_spike = False
            logger.info("spike: %r is held by [meta] bug %s and the analysis names no bucket "
                        "-- the spike goes to the tracker as a comment", signature, venue["id"])
    if venue is None and meta_bugs and bucket_title and not withheld:
        match, check = _bucket_match(esc, brief, findings, details, stack, meta_bugs,
                                     bucket_title)
        if match is not None:
            return dict(result, **match)
        if check:
            result["same_defect_check"] = check
    if venue is None and not meta_bugs and not withheld:
        match, check = _same_defect_match(esc, brief, findings, grounded, details, stack,
                                          screened, mode, token)
        if match is not None:
            return dict(result, **match)
        if check:
            result["same_defect_check"] = check
    if venue is not None:
        repeat = _repeat_decline(venue, findings, grounded, esc, screened["culprit_bug"])
        if repeat is not None:
            return dict(result, bug=venue["id"], venue_kind=venue_kind, **repeat)
        one_host = _one_host_external(esc, signature, findings, grounded)
        if one_host is not None:
            return dict(result, bug=venue["id"], venue_kind=venue_kind, **one_host)
    person = _needinfo_person_for(findings, brief) if grounded and venue_kind != "meta" else {}
    if not person and venue is not None and venue.get("assigned_to"):
        # Nobody to ask about a culprit: the bug's own assignee is the human who knows the fix.
        try:
            person = report_bug._person_for_account(venue["assigned_to"]) or {}
        except Exception:  # pragma: no cover - a BMO read inside the ladder
            person = {}
    if venue is None:
        bz_product, component, how = resolve_component(findings, signature, product, stack,
                                                       raw_crash=raw)
    else:
        bz_product, component, how = None, None, "existing bug"
    email = ""
    try:
        if venue is not None:
            author_display = report_bug._person_display(person)
            # Explain alternate-name matches; attachment depends on the match type.
            via_note = bugzilla_apply._venue_via_signature_note(signature, venue, family)

            def render_comment(requestee=None):
                text = spike_report.build_spike_comment(
                    brief, findings, details=details, stack=stack, person=requestee,
                    author_display=author_display, link_regressor=link_regressor,
                    grounded=grounded, as_comment=True)
                text = _without_withdrawn(text, withdrawn, screened)
                return text + "\n\n" + via_note if via_note else text

            text = render_comment()
            # Anonymous reads cannot check restricted comments for novelty.
            if venue.get("public", True):
                from crashclouseau.agent import comment_novelty

                novelty = comment_novelty.check(venue["id"], text, spike=True)
                if novelty is None:
                    return dict(result, bug=venue["id"], venue_kind=venue_kind, retry=True,
                                skipped="could not check whether the comment adds to bug "
                                        "{}".format(venue["id"]))
                result["novelty"] = novelty
                if not novelty["new_information"]:
                    return dict(result, bug=venue["id"], venue_kind=venue_kind,
                                skipped="the comment adds nothing to bug {}: {}".format(
                                    venue["id"], novelty["reason"].rstrip(".")))
            # Read late to catch changes during the novelty check.
            if person:
                hold = bugzilla_apply._needinfo_hold(venue["id"], token, cfg["needinfo_quiet_days"])
                if hold:
                    result["needinfo_withheld"] = hold
                else:
                    text = render_comment(person)
                    email = person.get("account") or ""
            bugzilla_apply._post_comment(venue["id"], text, False, token)
            if via_note:
                result["venue_via_signature"] = venue.get("via_signature")
                result["venue_via_relation"] = venue.get("via_relation")
                if bugzilla_apply._attaches_signature(venue, signature):
                    result["signature_attached"] = bugzilla_apply._attach_signature(
                        venue["id"], signature, token)
            outcome = bugzilla_apply._set_needinfo(venue["id"], email, token) if email else None
            result.update({"filed": True, "bug": venue["id"], "mode": "spike_comment",
                           "venue_kind": venue_kind, "venue_for_spike": bool(for_spike),
                           "needinfo": None if isinstance(outcome, Exception) else (email or None)})
        else:
            preview = spike_report.build_spike_preview(
                brief, findings, product=bz_product, component=component, person=person,
                details=details, stack=stack, link_regressor=link_regressor, grounded=grounded,
                related_bugs=related or None, other_app_bugs=other_app or None,
                meta_bugs=meta_bugs or None, withhold=withheld, bucket_title=bucket_title,
                predating_bugs=predating or None, landing_unresolved=landing_unresolved,
                different_defect=different or None,
                bucket_related=(result.get("same_defect_check") or {}).get("related"))
            preview["comment"] = _without_withdrawn(preview["comment"], withdrawn, screened)
            if withheld and not preview.get("groups"):
                return dict(result, skipped="{} and no security group for product {!r}".format(
                    bugzilla_apply._RESTRICTED_SHORT.get(restricted, "memory-safety crash"),
                    bz_product))
            if public_venue_declined is not None:
                preview = bugzilla_apply._as_companion(preview, public_venue_declined, restricted,
                                                       restricted_bugs)
            elif restricted:
                note = bugzilla_apply._restricted_note(restricted, restricted_bugs)
                preview["comment"] = "{}\n\n{}".format(preview["comment"], note)
            email = preview.get("needinfo_email") if config.get_agent_autofile(channel)["needinfo"] else ""
            # Use the same create payload as the ordinary filer.
            train_flags = bugzilla_apply._train_flags(preview, signature, product)
            payload = bugzilla_apply._create_payload(preview, email, train_flags)
            bug_id, dropped = bugzilla_apply._create_bug_keeping_the_bug(payload, token)
            if "needinfo" in dropped:
                result["needinfo_dropped"] = email
                email = ""
            # Retry relations by PUT only if the create fallback removed them.
            wanted = preview.get("blocked") or []
            linked = (bugzilla_apply._link_blockers(bug_id, wanted, token)
                      if "blocks" in dropped else list(wanted))
            result.update({"filed": True, "bug": bug_id, "mode": "spike_new_bug",
                           "product": bz_product, "component": component, "component_from": how,
                           "needinfo": email or None, "blocks": linked,
                           "keywords": preview.get("keywords")})
            if preview.get("bucket"):
                result["meta_bugs"] = preview["bucket"]["meta_bugs"]
                result["bucket_title"] = preview.get("title")
                if preview["bucket"].get("key"):
                    result["bucket"] = preview["bucket"]["key"]
            regressors = preview.get("regressed_by") or []
            if regressors:
                result["regressed_by"] = (
                    bugzilla_apply._link_regressed_by(bug_id, regressors, token)
                    if "regressed_by" in dropped else list(regressors))
            # Retry train fields individually if a 4xx forced them off the create.
            if "train_flags" in dropped:
                landed, refused = bugzilla_apply._put_train_flags(bug_id, train_flags, token)
            else:
                landed, refused = train_flags, []
            bugzilla_apply._record_train_flags(result, landed, refused)
            if public_venue_declined is not None:
                result["public_venue_declined"] = public_venue_declined
            if related:
                result["related_bugs"] = related
            if predating:
                result["predating_bugs"] = predating
                if landing_unresolved:
                    result["venue_landing_unresolved"] = True
            if withheld:
                result["security_groups"] = preview.get("groups") or []
                if signals:
                    result["memory_unsafe_signals"] = signals
    except Exception as exc:
        logger.error("spike: Bugzilla write failed for escalation %s: %s", esc.id, exc)
        return dict(result, skipped="bugzilla write failed: {}".format(exc), error=str(exc)[:500])
    logger.info("spike: escalation %s -> bug %s (%s, needinfo=%s)", esc.id, result.get("bug"),
                result.get("mode"), result.get("needinfo"))
    return result


def _same_defect_match(esc, brief, findings, grounded, details, stack, screened, mode, token):
    """Return ``(filing result, None)`` for a match, else ``(None, check or None)``.
    Read restricted candidates only in comment mode.
    """
    from crashclouseau.agent import same_defect

    cfg = config.get_agent_same_defect()
    if not cfg["enabled"]:
        return None, None
    signature = (esc.signature or "").strip()
    frames = (stack or {}).get("frames")
    regressor = {}
    if _names_a_regression(findings, grounded) and screened.get("culprit_bug"):
        regressor = {"bug": screened["culprit_bug"], "node": findings.culprit.node}
    info = {"product": esc.product, "buildid": esc.buildid, "channel": esc.channel,
            "node": brief.get("pin_rev") or ""}
    bug, check = bugzilla_apply._match_same_defect(
        signature, frames, regressor, info, cfg,
        lambda: same_defect.crash_from_spike(signature, findings, frames, details),
        token=token if mode == "comment" else None)
    if bug is None:
        return None, check
    logger.info("spike: escalation %s is the same defect as bug %s", esc.id, bug)
    return bugzilla_apply._add_to_same_defect_bug(bug, signature, check, mode, token), None


def _bucket_match(esc, brief, findings, details, stack, meta_bugs, title):
    """Return ``(decline, None)`` on a match or lookup failure, else ``(None, check or None)``.

    A match declines filing without attaching the tracker's signature."""
    from crashclouseau.agent import same_defect

    cfg = config.get_agent_same_defect()
    if not cfg["enabled"]:
        return None, None
    signature = (esc.signature or "").strip()
    frames = (stack or {}).get("frames")
    info = {"product": esc.product, "buildid": esc.buildid, "channel": esc.channel,
            "node": brief.get("pin_rev") or ""}
    bug, check = bugzilla_apply._bucket_bug(
        signature, frames, meta_bugs, spike_report._spike_awaited_work(brief), title, info, cfg,
        lambda: same_defect.crash_from_spike(signature, findings, frames, details))
    if (check or {}).get("error") == bugzilla_apply._TRACKER_LOOKUP_FAILED:
        return {"retry": True, "skipped": "could not read the bugs blocking [meta] bug {}; not "
                                          "risking a duplicate".format(meta_bugs[0]["id"])}, None
    if bug is None:
        return None, check
    logger.info("spike: escalation %s is a cause bug %s already tracks", esc.id, bug)
    return {"bug": bug, "venue_kind": "tracked_bucket", "same_defect": check,
            "skipped": bugzilla_apply._tracked_clause(bug, check)}, None


def _candidate_bugs(brief):
    return {node: candidate["bug"] for node, candidate in (brief.get("candidate_nodes") or {}).items()
            if candidate and candidate.get("bug")}


def _screen(brief, findings, grounded, details, stack, link_regressor):
    """Screen the rendered comment and stored findings with a shared visibility lookup.

    Return the comment screen plus ``restricted``, ``culprit_bug``, ``bugs_by_node``
    and ``findings_withheld``. Stored-only references can withhold findings without
    restricting the comment. An unresolved ungrounded culprit also withholds findings.
    Return ``None`` if visibility or a grounded culprit's bug cannot be resolved."""
    bugs_by_node = _candidate_bugs(brief)
    culprit = findings.culprit if findings is not None else None
    culprit_bug, unresolved = None, False
    if culprit is not None and culprit.node:
        try:
            culprit_bug = _culprit_bug(culprit, brief)
        except LookupError:
            logger.warning("spike: could not read the bug of culprit %s", culprit.node)
            if grounded:
                return None
            unresolved = True
        if culprit_bug:
            bugs_by_node[culprit.node] = (bugs_by_node.get(culprit.node), culprit_bug)
    published = culprit_bug if grounded else None
    draft = spike_report.build_spike_comment(
        brief, findings, details=details, stack=stack, link_regressor=link_regressor,
        grounded=grounded, as_comment=True)
    stored = disclosure.refs(disclosure.strings(findings.model_dump()) if findings is not None
                             else "", bugs_by_node) | ({culprit_bug} if culprit_bug else set())
    hidden = disclosure.nonpublic(stored | disclosure.refs(draft, bugs_by_node))
    if hidden is None:
        return None
    screened = disclosure.screen(draft, bugs_by_node, also=[published] if published else [],
                                 hidden=hidden)
    left = set(screened["left"])
    screened["restricted"] = ("regressor" if published in left
                              else "analysis" if left else None)
    screened["culprit_bug"] = published
    screened["bugs_by_node"] = bugs_by_node
    screened["findings_withheld"] = unresolved or bool(stored & hidden)
    return screened


def _culprit_bug(culprit, brief):
    """Resolve the bug from the culprit, a known candidate, or the hg commit message.

    Return ``None`` if the message names no bug; raise ``LookupError`` if hg returns no revision."""
    if culprit.bug:
        return int(culprit.bug)
    cand = _known_candidate(culprit.node, brief.get("candidate_nodes"))
    if cand is not None and cand.get("bug"):
        return int(cand["bug"])
    info = sigage.json_rev(culprit.node, brief.get("channel") or "nightly")
    if not info:
        raise LookupError(culprit.node)
    bug = pushlog.get_bug(info.get("desc") or "")
    return bug if bug > 0 else None


def _without_withdrawn(text, withdrawn, screened):
    """Remove list items naming the previously screened ``withdrawn`` bug IDs."""
    if not withdrawn:
        return text
    return disclosure.withdraw(text, withdrawn, screened.get("bugs_by_node"))[0]


def _names_a_regression(findings, grounded):
    """Return whether a grounded culprit has a node and at least medium confidence."""
    culprit = findings.culprit if (grounded and findings is not None) else None
    return bool(culprit is not None and culprit.node and culprit.confidence != "low")


def _repeat_decline(venue, findings, grounded, esc, culprit_bug=None):
    """Return skip/retry fields, or ``None`` to allow a comment.

    Count earlier spike analyses and crash analyses from the same build. After a volume-only
    filing require analysis. After an analysis require a new grounded culprit.
    """
    bug_id = venue["id"]
    spikes = models.SpikeEscalation.filings_on_bug(bug_id, exclude_id=esc.id)
    signature = (esc.signature or "").strip()
    buildid = getattr(esc, "buildid", None)
    analyses = []
    if spikes is not None and signature and buildid:
        analyses = models.Dossier.filings_on_bug_for_build(
            bug_id, signature, buildid, esc.channel, esc.product)
    if spikes is None or analyses is None:
        return {"retry": True, "skipped": "could not read our earlier filings on bug {}; not "
                                          "risking a repeated comment".format(bug_id)}
    spikes = [p for p in spikes if p.get("mode") != "same_defect"]
    if not spikes and not analyses:
        return None
    published = [_published(p) for p in spikes]
    published.extend((True, p["node"], p["bug"]) for p in analyses)
    analysed = any(analysis for analysis, _node, _bug in published)
    if not analysed:
        if spike_report.has_analysis(findings, grounded):
            return None
    elif _names_a_regression(findings, grounded):
        culprit = findings.culprit
        bug = culprit_bug or culprit.bug
        nodes = [node for _analysis, node, _bug in published if node]
        bugs = {b for _analysis, _node, b in published if b} | set(venue.get("regressed_by") or [])
        known = any(n.startswith(culprit.node) or culprit.node.startswith(n) for n in nodes)
        if not known and (bug is None or bug not in bugs):
            return None
    adds = "new culprit" if analysed else "analysis"
    out = {"earlier_filings": [p["id"] for p in spikes]}
    if analyses:
        last = analyses[-1]
        out["earlier_analyses"] = [p["uuid"] for p in analyses]
        return dict(out, skipped=(
            "bug {} already has our analysis of crash {} from this build, on {}; this spike "
            "adds no {}".format(bug_id, last["uuid"], last["at"] or "?", adds)))
    last = spikes[-1]
    return dict(out, skipped=(
        "bug {} already has {} spike filing(s) of ours, the latest on {} (escalation {}); this "
        "one adds no {}".format(bug_id, len(spikes), last["at"] or "?", last["id"], adds)))


_NOT_OURS = ("external", "environment")


def _spike_scopes(esc, signature):
    """Return ``(during, before, end)`` with each scope as ``(label, query)``.

    Baselines use earlier builds, baseline days or the previous major's release period.
    ``before`` is ``None`` when a version step has no prior release date."""
    payload = esc.payload or {}
    spike = payload.get("spike") or {}
    end = _aware(getattr(esc, "created", None)) or datetime.now(timezone.utc)
    base = {"signature": ["=" + s for s in payload.get("siblings") or [signature]],
            "product": esc.product, "release_channel": utils.get_search_channel(esc.channel),
            "_results_number": 0}
    kind = spike.get("kind") or getattr(esc, "kind", None)
    if kind == "build_day":
        day = esc.build_day
        days = int(spike.get("history_days") or 21)
        start = day - timedelta(days=days)
        during = dict(base, build_id=[">=" + day.strftime("%Y%m%d000000"),
                                      "<" + (day + timedelta(days=1)).strftime("%Y%m%d000000")],
                      date=[">=" + day.isoformat(), "<" + end.isoformat()])
        before = dict(base, build_id=[">=" + start.strftime("%Y%m%d000000"),
                                      "<" + day.strftime("%Y%m%d000000")],
                      date=[">=" + start.isoformat(), "<" + end.isoformat()])
        return (("Builds of {}".format(day.isoformat()), during),
                ("Builds of the {} days before".format(days), before), end)
    last = _parse_day(spike.get("window_end")) or end.date()
    first = _parse_day(spike.get("window_start")) or last - timedelta(
        days=sigtrend.WINDOW_DAYS - 1)
    during = dict(base, date=[">=" + first.isoformat(), "<" + (last + timedelta(days=1)).isoformat()])
    if kind == "version_step" and spike.get("major"):
        during["major_version"] = str(spike["major"])
        prev_first = _parse_day(spike.get("from_release_day"))
        before = None
        if prev_first:
            label = "{} {} ({} to {})".format(
                esc.product, spike.get("from_major"), prev_first, first - timedelta(days=1))
            before = (label, dict(base, major_version=str(spike.get("from_major")),
                                  date=[">=" + prev_first.isoformat(), "<" + first.isoformat()]))
        return (("{} {} ({} to {})".format(esc.product, spike["major"], first, last), during),
                before, end)
    exposure = spike.get("rate_exposure") or {}
    baseline_start = _parse_day(exposure.get("baseline_start"))
    if baseline_start is None:
        days = int(spike.get("baseline_days") or sigtrend.BASELINE_DAYS)
        baseline_start = first - timedelta(days=days)
    else:
        days = (first - baseline_start).days
        if last == end.date():
            # Keep later reports on the partial selection day out of retry queries.
            during["date"][1] = "<" + end.isoformat()
    before = dict(base, date=[">=" + baseline_start.isoformat(), "<" + first.isoformat()])
    return (("{} to {}".format(first, last), during),
            ("The {} days before".format(days), before), end)


def _spike_population(esc, signature):
    """Summarize install-time facets in the spike's date/build/major scope."""
    from crashclouseau import population

    (_label, params), _before, end = _spike_scopes(esc, signature)
    params = dict(params, _facets="install_time", _facets_size=200)
    try:
        found = spikes._search(params)
    except Exception:
        logger.warning("spike: cannot read the installations of %s", signature, exc_info=True)
        return None
    if not isinstance(found, dict) or "facets" not in found:
        return None
    return population.summarize((found.get("facets") or {}).get("install_time") or [],
                                total=found.get("total"), now=end,
                                min_install_time=population._PRODUCT_MIN_INSTALL_TIME.get(
                                    esc.product))


def _period_counts(params, product, end):
    """Read report, install-time and CPU counts for one query scope.

    With reports but no usable install times, ``installs`` and ``busiest`` are ``None``."""
    from crashclouseau import population

    try:
        found = spikes._search(dict(params, _facets=["install_time", "cpu_info"],
                                    _facets_size=1000))
        facets = found["facets"]
        times, cpus, total = facets["install_time"], facets["cpu_info"], int(found["total"])
    except Exception:
        logger.warning("spike: cannot read the population of %s", params.get("signature"),
                       exc_info=True)
        return None
    pop = population.summarize(times, total=total, now=end,
                               min_install_time=population._PRODUCT_MIN_INSTALL_TIME.get(product))
    # No reports means zero installations; unusable install times mean unknown.
    unknown = None if total else 0
    return {"reports": total,
            "installs": pop["installs"] if pop else unknown,
            "installs_floor": bool((pop or {}).get("truncated")),
            "busiest": pop["top_crashes"] if pop else unknown,
            "raptor_lake": sum(int(t["count"]) for t in cpus
                               if sigage.cpu_model(t["term"]) in sigage.BROKEN_CPU_MODELS)}


def _population_table(esc, signature):
    """Build the before/during population table; omit it if either read fails."""
    during, before, end = _spike_scopes(esc, signature)
    if before is None:
        return None
    columns = []
    for label, params in (before, during):
        counts = _period_counts(params, esc.product, end)
        if counts is None:
            return None
        columns.append(dict(counts, label=label))
    _, during_params = during
    return {"channel": esc.channel, "columns": columns,
            "signatures": len(during_params["signature"])}


def _one_host_external(esc, signature, findings, grounded):
    """Decline concentrated spikes assessed as external/environment by a grounded run.

    Compare against all reports, since install_time facets can be truncated."""
    assessment = getattr(findings, "assessment", None)
    if not grounded or assessment not in _NOT_OURS:
        return None
    pop = _spike_population(esc, signature)
    crashes = (pop or {}).get("crashes") or 0
    cfg = config.get_population()
    if crashes < cfg["min_crashes"]:
        return None
    share = (pop.get("top_crashes") or 0) / crashes
    if share < cfg["concentrated_share"]:
        return None
    reason = "one installation supplied {:.0%} of the spike's {} reports and the analysis " \
             "finds an {} cause".format(share, crashes, assessment)
    return {"population": {"crashes": crashes, "installs": pop.get("installs"),
                           "top_share": round(share, 3)},
            "skipped": reason}


def _published(prior):
    """Infer ``(analysis, culprit node, culprit bug)`` from stored findings and filing metadata."""
    from crashclouseau.agent.spike_agent import SpikeFindings

    try:
        findings = SpikeFindings.model_validate(prior["findings"]) if prior["findings"] else None
    except ValueError:
        findings = None
    culprit = findings.culprit if (prior["grounded"] and findings is not None) else None
    node = culprit.node if culprit is not None else ""
    bug = prior.get("culprit_bug") or (culprit.bug if culprit is not None else None)
    return spike_report.has_analysis(findings, prior["grounded"]), node, bug


def _regression_venue(existing, culprit, esc, signature):
    """Return ``(venue, for_spike, predating, landing_unresolved)``.

    Delegate venue selection to ``_bug_for_this_regression``, including its age slack,
    candidate-bug and history exceptions. ``predating`` contains rejected venues;
    when the landing date is unknown, they are unverified rather than proven older."""
    try:
        landed = sigage.to_datetime(sigage.pushdate_for_node(culprit.node, esc.channel))
    except Exception:  # pragma: no cover - network
        logger.warning("spike: landing date for %s unresolved", culprit.node, exc_info=True)
        landed = None
    age = config.get_agent_autofile(esc.channel)["comment_max_bug_age_days"]
    bug_id, predating = bugzilla_apply._bug_for_this_regression(
        existing, landed, age, candidate_bug=culprit.bug, signature=signature)
    venue = next((b for b in existing if b["id"] == bug_id), None) if bug_id else None
    for_spike = False
    if venue is not None and esc.build_day:
        start = datetime.combine(esc.build_day, datetime.min.time(),
                                 tzinfo=timezone.utc) - timedelta(days=1)
        created = _parse_ts(venue.get("creation_time"))
        for_spike = created is not None and created >= start
    return venue, for_spike, list(predating or []), landed is None and venue is None


def _filing_retry_due(esc, attempts):
    """Apply the shared attempt limit and minimum wait between filing retries."""
    if attempts >= _FILING_RETRIES:
        return False
    return not esc.updated or (
        datetime.now(timezone.utc) - _aware(esc.updated)
    ).total_seconds() >= _FILING_RETRY_AFTER_S


def _retry_raptor_lake_fixups(esc, filing):
    """Retry pending meta links and closures; return 1 if attempted, otherwise 0."""
    if _filing_disabled_reason(esc.product):
        return 0
    attempts = int(filing.get("fixup_attempts") or 1)
    if not _filing_retry_due(esc, attempts):
        return 0
    token = config.get_bugzilla_token()
    if not token:
        return 0
    bug_id = filing["bug"]
    outcome = {}
    if filing.get("link_pending"):
        linked = bugzilla_apply._link_blockers(bug_id, [sigage.RAPTOR_LAKE_META], token)
        outcome["link_pending"] = sigage.RAPTOR_LAKE_META not in linked
        if not outcome["link_pending"]:
            outcome["blocks"] = list(filing.get("blocks") or []) + [sigage.RAPTOR_LAKE_META]
    if filing.get("close_pending"):
        outcome.update(_close_raptor_lake_bug(bug_id, token))
    esc.merge_payload({"filing": dict(filing, fixup_attempts=attempts + 1, **outcome)})
    logger.info("spike: Raptor Lake fix-up retry %d for bug %s -> %s", attempts + 1, bug_id,
                outcome)
    return 1


def _retry_filings(cfg):
    """Retry eligible filings using saved findings, without rerunning the investigator."""
    from crashclouseau.agent.spike_agent import SpikeFindings

    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg["lookback_days"] + 2)
    try:
        rows = (
            db.session.query(models.SpikeEscalation)
            .filter(models.SpikeEscalation.status == "done",
                    models.SpikeEscalation.created >= cutoff)
            .all()
        )
    except Exception:
        logger.error("spike: cannot list escalations for filing retries", exc_info=True)
        return 0
    retried = 0
    for esc in rows:
        payload = esc.payload or {}
        filing = payload.get("filing") or {}
        if (filing.get("close_pending") or filing.get("link_pending")) and filing.get("bug"):
            retried += _retry_raptor_lake_fixups(esc, filing)
            continue
        if not filing.get("retry") or filing.get("filed"):
            continue
        attempts = int(filing.get("attempts") or 1)
        if not esc.uuid or not _filing_retry_due(esc, attempts):
            continue
        with bugzilla_apply.filing_lock(_RETRY_LOCK_WAIT_S) as held:
            if not held:
                # Avoid a separate contention wait for each remaining retry.
                break
            try:
                brief = build_spike_brief(esc, light=True)
                if _decline_test_case(esc, brief):
                    continue
                findings = (SpikeFindings.model_validate(payload["findings"])
                            if payload.get("findings") else None)
                brief["culprit_in_window"] = bool(payload.get("culprit_in_window"))
                grounded = bool(payload.get("grounded"))
                result = (_file_raptor_lake(esc, brief, findings, grounded)
                          if payload.get("raptor_lake")
                          else file_spike_bug(esc, brief, findings, grounded=grounded))
            except Exception as exc:
                logger.error("spike: filing retry failed for escalation %s", esc.id,
                             exc_info=True)
                result = {"filed": False, "skipped": "retry failed: {}".format(exc)}
            result["attempts"] = attempts + 1
            esc.merge_payload({"filing": result})
        retried += 1
        logger.info("spike: filing retry %d for escalation %s -> %s", attempts + 1, esc.id,
                    "bug {}".format(result.get("bug")) if result.get("filed") else result.get("skipped"))
    return retried
