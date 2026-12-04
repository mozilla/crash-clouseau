# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from flask import request, render_template, abort, redirect
from datetime import datetime, timezone
import hashlib
import json
import re
from libmozdata.hgmozilla import Mercurial
from . import utils, models, population, report_bug, bugzilla_apply, config
from . import api, disclosure, impact, mailmap, sensitive
from .logger import logger
from .pushlog import pushlog_for_buildid_url, pushlog_for_rev_url

_EMAIL_RE = re.compile(r"<([^<>@\s]+@[^<>@\s]+)>")


def crashstack():
    uuid = request.args.get("uuid", "")
    stack, uuid_info = models.CrashStack.get_by_uuid(uuid)
    if uuid_info:
        channel = uuid_info["channel"]
        repo_url = Mercurial.get_repo_url(channel)
        sgn_url = utils.make_url_for_signature(
            uuid_info["signature"],
            uuid_info["buildid"],
            utils.get_buildid(uuid_info["buildid"]),
            channel,
            uuid_info["product"],
        )
        evidence = bugzilla_apply.build_evidence(uuid, public=not api.viewer_authorized())
        # Demangle call-path symbols for display (mangled kept as the hover title).
        if evidence:
            cp = (evidence.get("dossier") or {}).get("call_path") or {}
            for e in cp.get("edges") or []:
                e["caller_pretty"] = utils.demangle(e.get("caller_symbol", ""))
                e["callee_pretty"] = utils.demangle(e.get("callee_symbol", ""))
        # Show the panel for strong-evidence (culprit) and lead verdicts, and whenever
        # area-experts were found (a knowledgeable person to surface, even on abstain);
        # for a bare ABSTAIN only when the UI is configured to surface them.
        # EVERY READ GOES THROUGH ``.get``, because a WITHHELD dossier is a deliberately
        # partial dict -- ``build_evidence`` returns uuid/status/verdict/withheld/
        # withheld_reasons and nothing else, on purpose, so that no field it forgot to
        # strip can leak. ``evidence["ui"]`` therefore 500'd this page for the first live
        # poison crash to reach it (2c6e9fcf, fault address 0xe5e5e5e5e5e5e615, a LEAD):
        # the withholding worked and the render did not, so the "Analysis withheld" banner
        # the template already carries never appeared and the page was simply broken.
        # ``verdict`` survives to None here, which makes ``show_evidence`` False -- the
        # panel stays hidden, which is what the withheld branch wants anyway.
        vt = (evidence or {}).get("verdict")
        ui = (evidence or {}).get("ui") or {}
        has_experts = bool(((evidence or {}).get("dossier") or {}).get("area_experts"))
        show_evidence = bool(evidence and (
            vt in ("culprit", "actionable") or (vt == "lead" and ui.get("show_lead", True)) or (has_experts and ui.get("show_experts", True)) or (vt == "abstain" and ui.get("show_abstain"))
        ))
        # Informative "bug we'd file" preview (eval phase): only when the agent found a
        # regressor to file against (culprit/lead). Best-effort — a lookup failure must
        # never 500 the page.
        # What actually happened to the bug: filed, declined (and for which bug), rejected --
        # plus the open bugs already on the signature, which is the answer to "did you file
        # a bug?" more often than the record is (``_filing_status``). Best-effort: this asks
        # BMO, and a lookup failure must not 500 the page or hide the preview. Computed BEFORE
        # the preview because the preview's shape depends on one of its answers: a signature an
        # open [meta] tracker holds gets a BUCKET bug (no signature, blocks the tracker, titled
        # for its cause), and the page must show the bug the filer would post.
        filing = None
        if show_evidence and vt in ("culprit", "lead", "actionable"):
            try:
                filing = _filing_status(uuid, uuid_info, evidence)
            except Exception:
                logger.error("crashstack filing status failed for %s", uuid, exc_info=True)
        bug_preview = None
        if show_evidence and vt in ("culprit", "lead", "actionable"):
            try:
                bug_preview = report_bug.build_bug_preview(
                    uuid_info, stack, evidence.get("dossier") or {},
                    meta_bugs=(filing or {}).get("meta_bugs") or None,
                )
            except Exception:
                logger.error("crashstack bug preview failed for %s", uuid, exc_info=True)
        # How many machines this signature is really coming from. Shown for every crash,
        # verdict or not — the report count is on the page whether or not the agent ran, and
        # it is the number most likely to be misread. Best-effort, same as the preview.
        pop = None
        try:
            pop = population.for_crash(uuid_info)
        except Exception:
            logger.error("crashstack population failed for %s", uuid, exc_info=True)
        return render_template(
            "crashstack.html",
            uuid_info=uuid_info,
            stack=stack,
            colors=utils.get_colors(),
            enumerate=enumerate,
            repo_url=repo_url,
            channel=channel,
            sgn_url=sgn_url,
            evidence=evidence,
            show_evidence=show_evidence,
            bug_preview=bug_preview,
            filing=filing,
            confirmation=_confirmation(evidence or {}),
            population=pop,
        )
    abort(404)


def reports():
    try:
        prod = request.args.get("product", "Firefox")
        channel = request.args.get("channel", "nightly")
        buildid = request.args.get("buildid", "")
        products = models.UUID.get_buildids()
        signatures = []
        if products:
            if prod not in products:
                prod = next(iter(products))
            if channel not in products[prod]:
                channel = next(iter(products[prod]))
            if not buildid:
                buildid = products[prod][channel][0][0]
            signatures = models.UUID.get_uuids_from_buildid(buildid, prod, channel)

        # Agent verdicts for this build, keyed by uuid, so the index can tag the
        # culprit/lead crashes (empty when the agent hasn't run -> index unchanged).
        verdicts = (
            models.Verdict.map_for_build(buildid, prod, channel) if buildid else {}
        )
        # Abstains are badged on the index only in evaluation mode (SHOW_ABSTAIN), so
        # they're findable while evaluating without cluttering prod (most crashes abstain).
        show_abstain = config.get_agent_ui().get("show_abstain", False)

        return render_template(
            "reports.html",
            buildids=json.dumps(products),
            products=products,
            selected_product=prod,
            selected_channel=channel,
            selected_bid=buildid,
            signatures=signatures,
            verdicts=verdicts,
            show_abstain=show_abstain,
            colors=utils.get_colors(),
        )
    except Exception:
        logger.error("Invalid URL: {}".format(request.url), exc_info=True)
        abort(404)


def _fmt_duration(seconds):
    """Human-readable duration for the tasks view ('45s', '18m', '1.4h')."""
    if seconds is None:
        return "—"
    if seconds < 90:
        return "{:.0f}s".format(seconds)
    if seconds < 5400:
        return "{:.0f}m".format(seconds / 60)
    return "{:.1f}h".format(seconds / 3600)


def _aware(dt):
    """Treat naive timestamps (sqlite) as UTC so arithmetic matches the aware
    timestamps Postgres returns."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _parse_ts(value):
    """Read the ISO timestamp `set_job_id` stamps into the JSONB payload. Returns None
    for anything unreadable — a display clock must never take the page down."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


# The first `bug N` in a decline reason. Every decline shape that names a bug names the bug the
# decision was ABOUT first: "bug 2069744 already names its regressor (bug 2066780)", "open bug N
# exists", "already fixed by bug N (...)", "already commented on bug N for this signature",
# "already filed bug N for this signature on release".
_BUG_IN_REASON = re.compile(r"\bbug (\d+)")


def _declined_bug(bug, reason):
    """The bug a filing was declined FOR, or ``None`` when the decline names none.

    The structured id when the record has one (declines recorded since 2026-09-07 carry
    ``filing_declined.bug``), else parsed out of the reason prose -- the 774 declines recorded
    before that key existed have the id only there, and a culprit at 85 whose bug exists must
    not render as a dash on the tasks page."""
    if bug:
        return str(bug)
    m = _BUG_IN_REASON.search(reason or "")
    return m.group(1) if m else None


def _confirmation(evidence):
    """Pair a kept, failed, or skipped confirmation with the current verdict."""
    conf = evidence.get("confirmation") or {}
    if not (conf.get("kept") or conf.get("failed") or conf.get("skipped")):
        return None
    candidate = ((evidence.get("dossier") or {}).get("candidate") or {}).get("node")
    return dict(conf, shown={"verdict": evidence.get("verdict"),
                             "confidence": evidence.get("confidence"), "candidate": candidate})


def _filing_status(uuid, uuid_info, evidence):
    """What the filer did about THIS run and what Bugzilla holds for the signature, as one
    dict for the crashstack preview block.

    "Did you file a bug for this?" has no single source. 8ab28d1a (2026-09-17): a culprit at
    85 on release, the page headed "Bug we'll file (preview -- filed automatically when
    enabled)", the run's record saying only ``daily cap 2 reached on release`` because the cap
    gate runs before the venue search -- and dmeehan's bug 2072627 open on the signature since
    the day before, which nothing on the page could say. Hence five facts, each from its own
    source:

    * ``filed`` -- ``filed_bug`` when it says ``filed: true``: our bug, or the bug we commented
      on (``mode``).
    * ``declined`` -- ``filing_declined``: reason, bug if known, and optional ``wake_stale``
      details (including the comment preview in shadow mode).
    * ``error`` -- ``filing_error``: a write BMO rejected.
    * ``own_prior`` -- ``Dossier.already_filed_for_signature``: a bug Clouseau filed for this
      signature from ANOTHER crash. Survives that bug being closed or restricted, which the BMO
      search below does not; dropped when it is this crash's own filing.
    * ``open_bugs`` -- ``bugzilla_apply.open_venues``: the open public bugs on the signature
      as the filer sees them, asked NOW (see its docstring for why not the record). ``None``
      when BMO could not be asked, and the template says so rather than rendering "no bug". A
      bug we filed or commented on from this crash is left out; ``filed`` already shows it.

    ``policy`` is the channel's filing configuration, so the page can say what the filer does
    with an existing bug on this channel (``skip`` never writes on one; ``comment`` posts the
    analysis there). ``undecided`` marks a finished run with no record of any kind -- runs
    before 2026-09-07 recorded declines nowhere, and a globally disabled filer still does not.
    Best-effort throughout: the caller wraps it, and the BMO half already fails to ``None``."""
    channel = uuid_info.get("channel")
    product = uuid_info.get("product")
    signature = (uuid_info.get("signature") or "").strip()
    cfg = config.get_agent_autofile(channel, product)
    fb = evidence.get("filed_bug") or {}
    filed = fb if fb.get("filed") and fb.get("bug") else None
    filed_id = str(filed["bug"]) if filed else None
    declined = None
    fd = evidence.get("filing_declined") or {}
    if fd.get("skipped"):
        declined = {"reason": fd["skipped"], "at": fd.get("at"),
                    "bug": _declined_bug(fd.get("bug"), fd["skipped"])}
        if fd.get("wake_stale"):
            declined["wake_stale"] = fd["wake_stale"]
    fe = evidence.get("filing_error") or {}
    error = {"error": fe["error"], "at": fe.get("at")} if fe.get("error") else None
    own_prior = None
    prior = models.Dossier.already_filed_for_signature(signature) if signature else None
    # The fail-closed sentinel (`{"skipped": ...}`) has no bug and is not a prior filing.
    if isinstance(prior, dict) and prior.get("bug") and prior.get("uuid") != uuid \
            and str(prior["bug"]) != filed_id:
        own_prior = {"uuid": prior.get("uuid"), "bug": str(prior["bug"])}
    venues = bugzilla_apply.open_venues(signature, product) if signature else \
        {"venues": [], "other_app": [], "metas": []}
    return {
        "policy": {"enabled": cfg["enabled"], "mode": cfg["comment_on_existing"],
                   "daily_cap": cfg["daily_cap"]},
        "filed": filed,
        "declined": declined,
        "error": error,
        "own_prior": own_prior,
        "open_bugs": None if venues is None else [
            b for b in venues["venues"] if str(b.get("id")) != filed_id],
        "other_app_bugs": [] if venues is None else venues["other_app"],
        "meta_bugs": [] if venues is None else venues["metas"],
        "undecided": not (filed or declined or error) and evidence.get("status") == "done",
    }


def _task_view(rows, stale_after_s, now, spike_filings=None, public=True):
    """Turn raw Dossier.list_tasks rows into per-task display dicts + a fleet summary.

    With ``public=True``, hide needinfo when the row carries ``filed_restricted``.

    Pure (takes `now`) so it's testable without patching the clock. A "running" task
    whose last update is older than stale_after_s is flagged stalled: its worker very
    likely died -- the same threshold the reaper uses to requeue orphans. Duration is
    the run time for finished tasks (done/error) and elapsed-so-far for live ones.

    ``spike_filings`` (``_spike_filings``) is what the SPIKE path filed, keyed by uuid and by
    ``(signature, channel, product)`` -- and by ``(signature, channel)`` for a row that does not
    say which product it is. A run the ordinary filer did not file, on a crash or signature the
    spike escalation then filed, rendered a dash in the Bug column: 7fcc1b79 sat on the page as
    ``lead 50 / --`` while bug 2070034 existed for exactly that uuid (2026-09-08). The spike
    filing is shown there as a fallback, marked as the spike path's and NOT counted in
    ``filed``: that tile is the ordinary filer's, and the spike table has its own."""
    tasks = []
    counts = {"done": 0, "running": 0, "error": 0, "pending": 0}
    stalled = 0
    filed = 0
    cost_total = 0.0
    costed = 0
    cost_done_total = 0.0
    done_costed = 0
    durations_done = []
    for r in rows:
        created = _aware(r.created)
        updated = _aware(r.updated)
        status = r.status or "pending"
        counts[status] = counts.get(status, 0) + 1

        # Time THIS attempt, not the row. `created` is the crash's first ingest and
        # `reset_for_retrigger` leaves it untouched, so on a retriggered crash it can be
        # days old — the page showed runs that started twenty minutes earlier as
        # "29h running", which reads as a hung fleet during exactly the bulk recovery it
        # was being used to watch. `run_started` is stamped when the attempt claims the
        # row; absent on rows written before it existed, and there `created` is right.
        started = _aware(_parse_ts(getattr(r, "run_started", None))) or created
        if status in ("done", "error") and started and updated:
            duration = (updated - started).total_seconds()
        elif started:
            duration = (now - started).total_seconds()
        else:
            duration = None

        is_stalled = status == "running" and updated is not None and (now - updated).total_seconds() > stale_after_s
        if is_stalled:
            stalled += 1

        cost = float(r.cost_usd) if r.cost_usd is not None else None
        if cost is not None:
            cost_total += cost
            costed += 1
            if status == "done":
                cost_done_total += cost
                done_costed += 1
        if status == "done" and duration is not None:
            durations_done.append(duration)

        spike = None
        if spike_filings:
            channel = getattr(r, "channel", None)
            product = getattr(r, "product", None)
            # By uuid first, then by signature on the same channel AND the same product when
            # the row says which one it is: Fenix nightly and Firefox nightly are both
            # `nightly` and share native signatures (plans/16 §6.2 measured ~22% of Fenix's on
            # desktop too), so a channel-only key would put a Fenix spike filing in the Bug
            # column of a desktop run of the same signature. The spike table has carried its
            # product from the start; a task row without one (no build, or the tests' rows)
            # keeps the channel-only key.
            spike = spike_filings.get(r.uuid)
            if spike is None:
                key = (r.signature, channel, product) if product else (r.signature, channel)
                spike = spike_filings.get(key)

        hidden_ask = public and bool(getattr(r, "filed_restricted", None))
        tasks.append(
            {
                "uuid": r.uuid,
                # WHICH CHANNEL, and it has to be copied here or the column is dead. The query
                # selects it (`Dossier.list_tasks`) and the template renders it
                # (`templates/tasks.html`), but this dict is between them, and it is a literal:
                # a key it does not name is `Undefined` in Jinja and renders as the `or '?'`
                # fallback, silently, for every row. `getattr` with a default, like the
                # `filed_*` keys below, because the view's tests feed hand-built rows.
                #
                # It is the day-one observable both DEPLOY.md and next_session.md point an
                # operator at for the beta rollout, and at ~4-6 beta dossiers a day against
                # nightly's 85-120 an unlabelled beta row is not findable by eye.
                "channel": getattr(r, "channel", None),
                # AND WHICH PRODUCT (plans/16): a Fenix nightly run and a Firefox nightly run
                # are both `nightly`, and they differ in what the page exists to show -- the
                # spend (Fenix has its own `AGENT_PRODUCTS` lever) and the filing policy (held
                # for Fenix). `Dossier.list_tasks` selects `Build.product`; `getattr` with a
                # default for the same reason as `channel`.
                "product": getattr(r, "product", None),
                "version": getattr(r, "version", None),
                "signature": r.signature or "",
                "status": status,
                "stalled": is_stalled,
                "duration_s": duration,
                "duration_str": _fmt_duration(duration),
                "cost_usd": cost,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cache_read_tokens": r.cache_read_tokens,
                "verdict": r.verdict,
                "confidence": r.confidence,
                "created": created,
                "error": getattr(r, "error", None),
                # `getattr` with a default: these came in with automatic filing, and
                # `_task_view` is also fed hand-built rows by the tests.
                "filed_bug": getattr(r, "filed_bug", None),
                "filed_mode": getattr(r, "filed_mode", None),
                "filed_needinfo": None if hidden_ask else getattr(r, "filed_needinfo", None),
                "filed_needinfo_missed": (None if hidden_ask
                                          else getattr(r, "filed_needinfo_missed", None)),
                # ...and what it DECLINED, with the bug the decline is about when it names one
                # (`Dossier.list_tasks`, `_declined_bug`): "not filed (bug N)" on the page.
                "declined_reason": getattr(r, "declined_reason", None),
                "declined_bug": _declined_bug(getattr(r, "declined_bug", None),
                                              getattr(r, "declined_reason", None)),
                "spike_bug": spike.get("bug") if spike else None,
                "spike_mode": spike.get("mode") if spike else None,
            }
        )
        if getattr(r, "filed_bug", None):
            filed += 1

    total = len(rows)
    done = counts.get("done", 0)
    avg_dur = sum(durations_done) / len(durations_done) if durations_done else None
    return tasks, {
        "total": total,
        "done": done,
        "running": counts.get("running", 0),
        "error": counts.get("error", 0),
        "pending": counts.get("pending", 0),
        "stalled": stalled,
        "filed": filed,
        "pct_done": round(100 * done / total) if total else 0,
        "cost_total": cost_total,
        # Averaged over runs that FINISHED, not over every row carrying a cost. An
        # abandoned or errored run keeps the cost it burned before dying, so dividing by
        # `costed` mixes part-runs into a figure the template labels "avg/done" — it read
        # $2.54 against a true $2.93, a 13% understatement that grows with the failure
        # rate, i.e. it looks best exactly when things are worst. Divided by the done runs
        # that actually RECORDED a cost, not by every done run: a finished row can carry a
        # NULL cost_usd, and counting it as $0 reintroduces the same downward bias from the
        # other side.
        "cost_avg": cost_done_total / done_costed if done_costed else 0.0,
        "duration_avg_s": avg_dur,
        "duration_avg_str": _fmt_duration(avg_dur),
    }


def _bucket_key(t):
    """Group by signature, channel, product, verdict, confidence and filing outcome.

    Non-done runs and runs with an ordinary filing keep separate rows.
    """
    if t["status"] != "done" or t["filed_bug"]:
        return None
    return (t["signature"], t["channel"], t["product"], t["verdict"], t["confidence"],
            t["declined_reason"], t["declined_bug"], t["spike_bug"], t["spike_mode"])


def _bucket(key, members):
    costs = [m["cost_usd"] for m in members if m["cost_usd"] is not None]
    durations = [m["duration_s"] for m in members if m["duration_s"] is not None]
    created = [m["created"] for m in members if m["created"]]
    avg = sum(durations) / len(durations) if durations else None
    return {
        "key": "b-" + hashlib.sha1(repr(key).encode()).hexdigest()[:12],
        "count": len(members),
        "cost_usd": sum(costs) if costs else None,
        "input_tokens": sum(m["input_tokens"] or 0 for m in members),
        "output_tokens": sum(m["output_tokens"] or 0 for m in members),
        "cache_read_tokens": sum(m["cache_read_tokens"] or 0 for m in members),
        "duration_str": _fmt_duration(avg),
        "newest": max(created) if created else None,
        "oldest": min(created) if created else None,
    }


def _task_groups(tasks):
    """Build table sections, placing each bucket at its first member in input order."""
    members = {}
    for t in tasks:
        key = _bucket_key(t)
        if key is not None:
            members.setdefault(key, []).append(t)
    groups = []
    for t in tasks:
        key = _bucket_key(t)
        same = members.get(key, ()) if key is not None else ()
        if len(same) > 1:
            if same[0] is t:
                groups.append({"bucket": _bucket(key, same), "rows": same})
            continue
        if not groups or groups[-1]["bucket"] is not None:
            groups.append({"bucket": None, "rows": []})
        groups[-1]["rows"].append(t)
    return groups


# Maximum number of recent spike escalations shown on the tasks page.
_SPIKE_ROWS = 60


def _spike_rows():
    """The recent spike escalations for the tasks page, or ``[]`` when the table cannot be
    read. Its own try/except on purpose: the ordinary runs are the page operators watch, and a
    hiccup on the (newer, smaller) spike table must not 404 the whole view."""
    try:
        return models.SpikeEscalation.recent(limit=_SPIKE_ROWS)
    except Exception:
        logger.error("Cannot list the spike escalations", exc_info=True)
        try:
            models.db.session.rollback()
        except Exception:  # pragma: no cover - best-effort
            pass
        return []


def _spike_filings(spike_rows):
    """What the spike path FILED, keyed by the crash it was built around and by every
    ``(signature, channel, product)`` it covered (the merged lambda siblings too), for the
    ordinary table's Bug column -- plus the ``(signature, channel)`` key, for a task row whose
    product is unknown (``_task_view``). Rows the sweep recorded because the ordinary triage
    filed are not here: that bug is already on the ordinary row."""
    out = {}
    for r in spike_rows:
        filing = r.get("filing") or {}
        if not (filing.get("filed") and filing.get("bug")):
            continue
        info = {"bug": str(filing["bug"]), "mode": filing.get("mode")}
        if r.get("uuid"):
            out.setdefault(r["uuid"], info)
        for sig in [r.get("signature")] + list(r.get("siblings") or []):
            if sig:
                out.setdefault((sig, r.get("channel"), r.get("product")), info)
                out.setdefault((sig, r.get("channel")), info)
    return out


def _spike_numbers(spike):
    """The spike in one short line: what fired, against what. The full sentence the bug
    carries is the tooltip (``spike_sentence``)."""
    if not spike:
        return ""
    z = spike.get("z")
    z_str = " · z {:.1f}".format(z) if isinstance(z, (int, float)) else ""
    ratio = spike.get("ratio")
    if spike.get("kind") == "version_step" and spike.get("source") == "pings":
        pings = spike.get("pings") or {}
        return "pings {}/M DAU on {} vs {} on {} · {}x · z {}".format(
            pings.get("per_million", "?"), spike.get("major", "?"),
            pings.get("from_per_million", "?"), spike.get("from_major", "?"),
            pings.get("ratio", "?"), pings.get("z", "?"))
    if spike.get("kind") == "ping_rise":
        pings = spike.get("pings") or {}
        return "pings {}/M DAU vs {} · {} · {} clients{}".format(
            pings.get("per_million", "?"), pings.get("from_per_million", "?"),
            "{}x".format(pings["ratio"]) if pings.get("ratio") is not None else "from ~0",
            pings.get("clients", "?"), z_str)
    if spike.get("kind") == "version_step":
        return "{} inst on {} vs {} on {} · {}x{}".format(
            spike.get("installs", "?"), spike.get("major", "?"), spike.get("from_installs", "?"),
            spike.get("from_major", "?"),
            "{:.2f}".format(ratio) if isinstance(ratio, (int, float)) else "?", z_str)
    if spike.get("kind") == "rate":
        expected = spike.get("expected_installs")
        return "{} inst / {}d vs {} exp · {}x{}".format(
            spike.get("installs", "?"), spike.get("window_days", "?"),
            "{:.2f}".format(expected) if isinstance(expected, (int, float)) else "?",
            "{:.1f}".format(ratio) if isinstance(ratio, (int, float)) else "?", z_str)
    return "{} rep / {} inst · {}{}".format(
        spike.get("count", "?"), spike.get("installs", "?"),
        "{:.1f}x".format(ratio) if isinstance(ratio, (int, float)) else "from 0", z_str)


def _spike_view(rows, stale_after_s, now, public=True):
    """Build task rows and a summary from ``SpikeEscalation.recent`` records.

    For public viewers, withhold findings without a clean screen and redact their
    filing metadata."""
    out = []
    counts = {}
    stalled = filed = triage_filed = 0
    cost_total = 0.0
    for r in rows:
        status = r.get("status") or "pending"
        counts[status] = counts.get(status, 0) + 1
        created = _aware(_parse_ts(r.get("created")))
        updated = _aware(_parse_ts(r.get("updated")))
        if status in ("done", "error") and created and updated:
            duration = (updated - created).total_seconds()
        elif created:
            duration = (now - created).total_seconds()
        else:
            duration = None
        live = status == "running" and updated is not None
        is_stalled = live and (now - updated).total_seconds() > stale_after_s
        stalled += is_stalled
        cost = r.get("cost_usd")
        if cost is not None:
            cost_total += float(cost)

        filing = r.get("filing") or {}
        skipped = r.get("skipped")
        withheld = public and bool(r.get("findings")) and not disclosure.public_findings(filing)
        filing = disclosure.public_filing(filing, withheld)
        findings = None if withheld else (r.get("findings") or {})
        culprit = (findings or {}).get("culprit") or None
        bug = bug_mode = not_filed_reason = not_filed_bug = None
        if filing.get("filed") and filing.get("bug"):
            bug, bug_mode = str(filing["bug"]), filing.get("mode") or "spike_new_bug"
            filed += 1
        elif skipped:
            # Recorded, never run. The bug in the reason is the ordinary filer's.
            not_filed_reason = skipped
            bug = _declined_bug(None, skipped)
            if bug:
                bug_mode = "triage"
                triage_filed += 1
        elif filing:
            not_filed_reason = filing.get("skipped")
            not_filed_bug = _declined_bug(filing.get("bug"), filing.get("skipped"))
        component = None
        if filing.get("component"):
            component = "{} :: {}".format(filing.get("product") or "", filing["component"]).strip(" :")
        elif findings and findings.get("component"):
            component = "{} :: {}".format(findings.get("product") or "",
                                          findings["component"]).strip(" :")
        out.append({
            "id": r.get("id"),
            "uuid": r.get("uuid"),
            "channel": r.get("channel"),
            "product": r.get("product"),
            "signature": r.get("signature") or "",
            "kind": r.get("kind") or "build_day",
            "build_day": r.get("build_day"),
            "buildid": r.get("buildid"),
            "status": status,
            "stalled": is_stalled,
            "attempts": r.get("attempts") or 0,
            "error": r.get("error"),
            "duration_s": duration,
            "duration_str": _fmt_duration(duration),
            "cost_usd": float(cost) if cost is not None else None,
            "input_tokens": r.get("input_tokens"),
            "output_tokens": r.get("output_tokens"),
            "cache_read_tokens": r.get("cache_read_tokens"),
            "created": created,
            "spike_str": _spike_numbers(r.get("spike")),
            "spike_sentence": r.get("spike_sentence") or "",
            "assessment": (findings or {}).get("assessment") if findings else None,
            "culprit_node": (culprit or {}).get("node"),
            "culprit_bug": (culprit or {}).get("bug"),
            "culprit_confidence": (culprit or {}).get("confidence"),
            "withheld": withheld,
            "bug": bug,
            "bug_mode": bug_mode,
            "component": component,
            "needinfo": filing.get("needinfo"),
            "not_filed_reason": not_filed_reason,
            "not_filed_bug": not_filed_bug,
        })
    return out, {
        "total": len(rows),
        "done": counts.get("done", 0),
        "running": counts.get("running", 0),
        "pending": counts.get("pending", 0),
        "deferred": counts.get("deferred", 0),
        "error": counts.get("error", 0),
        "stalled": stalled,
        "filed": filed,
        "triage_filed": triage_filed,
        "cost_total": cost_total,
    }


def tasks():
    try:
        # Flag orphans with the same threshold the reaper uses: a run past job_timeout
        # plus a buffer that avoids racing a run legitimately near the cap (see the
        # _STALE_BUFFER_S note in agent.orchestrator).
        stale_after = config.get_agent_job_timeout() + 300
        now = datetime.now(timezone.utc)
        rows = models.Dossier.list_tasks()
        # The spike escalations (`agent.spike_escalation`): their own table, their own budget,
        # and until 2026-09-08 nothing on this page -- bug 2070033 was filed and the page showed
        # nothing for it. Listed in their own section, and their filings reach the ordinary
        # rows' Bug column (`_task_view`, `spike_filings`).
        spike_rows = _spike_rows()
        spikes_, spike_summary = _spike_view(
            spike_rows, config.get_agent_spike_escalation()["job_timeout"] + 300, now,
            public=not api.viewer_authorized())
        tasks_, summary = _task_view(rows, stale_after, now,
                                     spike_filings=_spike_filings(spike_rows),
                                     public=not api.viewer_authorized())
        return render_template("tasks.html", tasks=tasks_, summary=summary,
                               spikes=spikes_, spike_summary=spike_summary)
    except Exception:
        logger.error("Invalid URL: {}".format(request.url), exc_info=True)
        abort(404)


def dashboard():
    """What Clouseau filed or commented on, and what became of those bugs."""
    try:
        days = request.args.get("days", "").strip()
        view = impact.summarize(
            models.Impact.rows(), models.Feedback.attributions(),
            channel=request.args.get("channel", "").strip() or None,
            product=request.args.get("product", "").strip() or None,
            days=int(days) if days.isdigit() and int(days) > 0 else None,
            public=not api.viewer_authorized())
        return render_template("dashboard.html", view=view)
    except Exception:
        logger.error("Invalid URL: {}".format(request.url), exc_info=True)
        abort(404)


def selection():
    """The selection log: why a signature was, or was not, analysed.

    Answers the question the pipeline could not answer about itself. With a signature it
    shows every recorded decision for it; without one, the recent feed —
    ``untestable_prefix`` rows are the ones a wider window is meant to eliminate."""
    try:
        sgn = request.args.get("signature", "").strip()
        outcome = request.args.get("outcome", "").strip() or None
        if outcome is not None and outcome not in models.SELECTION_OUTCOMES:
            outcome = None
        # HONOURED HERE TOO, or the page and `/api/selection` disagree about the same rows.
        # The page read neither, while the API validated both and then dropped them -- so the
        # API's signature branch was filtered and its feed branch was not, and the page was
        # filtered nowhere. Silently ignored rather than 400'd, matching how `outcome` is
        # treated here: a bad query arg on an HTML page should not be a 404.
        product = request.args.get("product") or None
        channel = request.args.get("channel") or None
        if product is not None and product not in models.PRODUCT_TYPE.enums:
            product = None
        if channel is not None and channel not in models.CHANNEL_TYPE.enums:
            channel = None
        if sgn:
            rows = models.Selection.for_signature(sgn, product, channel)
            summary = None
        else:
            rows = models.Selection.recent(outcome, product=product, channel=channel)
            summary = sorted(
                models.Selection.summary(product=product, channel=channel).items())
        return render_template(
            "selection.html",
            signature=sgn,
            outcome=outcome,
            outcomes=sorted(models.SELECTION_OUTCOMES),
            product=product,
            # The <select>'s options: every product the enum knows, so the page can narrow to
            # Fenix the way `/api/selection?product=Fenix` can -- both products log to the same
            # `nightly` rows and were indistinguishable here (plans/16).
            products=list(models.PRODUCT_TYPE.enums),
            channel=channel,
            rows=rows,
            summary=summary,
        )
    except Exception:
        logger.error("Invalid URL: {}".format(request.url), exc_info=True)
        abort(404)


def reports_no_score():
    try:
        prod = request.args.get("product", "Firefox")
        channel = request.args.get("channel", "nightly")
        buildid = request.args.get("buildid", "")
        products = models.UUID.get_buildids(no_score=True)
        signatures = []
        if products:
            if prod not in products:
                prod = next(iter(products))
            if channel not in products[prod]:
                channel = next(iter(products[prod]))
            if not buildid:
                buildid = products[prod][channel][0][0]
            signatures = models.UUID.get_uuids_from_buildid_no_score(
                buildid, prod, channel
            )

        return render_template(
            "reports_no_score.html",
            buildids=json.dumps(products),
            products=products,
            selected_product=prod,
            selected_channel=channel,
            selected_bid=buildid,
            signatures=signatures,
        )
    except Exception:
        logger.error("Invalid URL: {}".format(request.url), exc_info=True)
        abort(404)


# searchfox tree per Firefox channel (post hg->git migration; mozilla-* names
# 301-redirect to these). RENDERED from `searchfox.repo_for_channel`, not restated: this map
# was a second hand-written copy of the agent side's channel->repo decision, and the agent
# side did not have one at all (`SearchfoxCtx` had no channel, so every beta read went to
# firefox-main). One table, two consumers -- see `searchfox._CHANNEL_REPO`.
_SF_DEFAULT_TREE = "firefox-main"


def _searchfox_tree(channel):
    try:
        from crashclouseau.searchfox import repo_for_channel

        return repo_for_channel(channel).tree
    except Exception:  # pragma: no cover - defensive; a UI link must never 500
        return _SF_DEFAULT_TREE


def _collect_diff_lines(dossier, filename):
    """Gather the persisted ``diff_line`` citations for one file from anywhere in the
    dossier (hunks, call-path edges, data-flow, verdict claims) — the changed lines
    are already evidence, so the diff pane needs no fetch (cloud-safe). Deduped by
    (line, side, content), sorted by line."""
    out = {}

    def walk(node):
        if isinstance(node, dict):
            if node.get("kind") == "diff_line" and node.get("filename") == filename:
                key = (node.get("line"), node.get("side"), node.get("content"))
                out.setdefault(key, {
                    "line": node.get("line") or 0,
                    "side": node.get("side") or "context",
                    "content": node.get("content") or "",
                })
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(dossier or {})
    return sorted(
        out.values(),
        key=lambda d: (d["line"], 0 if d["side"] == "deleted" else 1),
    )


_DIFF_FILE_RE = re.compile(r"^diff --git a/(.*?) b/(.*)$")
_DIFF_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _file_diff_lines(raw_diff, filename, cited):
    """Render the FULL unified diff of ``filename`` from a git-format raw changeset diff
    as ``[{kind, ln, content, hl}]`` (kind: hunk|added|deleted|context). ``cited`` is a
    set of ``(side, line)`` the dossier flagged — those lines get ``hl=True`` so the
    crash-relevant hunk is highlighted within the whole file's diff. Empty if the file
    isn't in the diff (or the fetch failed)."""
    out = []
    if not raw_diff:
        return out
    in_file = False
    old_ln = new_ln = 0
    for ln in raw_diff.splitlines():
        fm = _DIFF_FILE_RE.match(ln)
        if fm:
            in_file = filename in (fm.group(1), fm.group(2))
            continue
        if not in_file:
            continue
        if ln.startswith("@@"):
            hm = _DIFF_HUNK_RE.match(ln)
            if hm:
                old_ln, new_ln = int(hm.group(1)), int(hm.group(2))
            out.append({"kind": "hunk", "ln": None, "old": None, "new": None,
                        "content": ln, "hl": False})
        elif ln.startswith("+++") or ln.startswith("---"):
            continue  # file-header meta lines
        elif ln.startswith("+"):
            # ``old`` is None: an added line does NOT exist in the old file. Keeping the
            # two numbers in separate columns (``old``/``new``) is what avoids the
            # single-column collision where a deleted line's OLD number and an added
            # line's NEW number both landed in one gutter and read as duplicated/backwards.
            out.append({"kind": "added", "ln": new_ln, "old": None, "new": new_ln,
                        "content": ln[1:], "hl": ("added", new_ln) in cited})
            new_ln += 1
        elif ln.startswith("-"):
            out.append({"kind": "deleted", "ln": old_ln, "old": old_ln, "new": None,
                        "content": ln[1:], "hl": ("deleted", old_ln) in cited})
            old_ln += 1
        elif ln[:1] in ("d", "i", "n", "r", "c", "B", "G", "S") and (
            ln.startswith(("diff ", "index ", "new file", "deleted file",
                           "rename ", "copy ", "Binary ", "GIT binary", "similarity "))
        ):
            continue  # inter-file / mode meta
        else:
            content = ln[1:] if ln.startswith(" ") else ln  # context (or blank)
            out.append({"kind": "context", "ln": new_ln, "old": old_ln, "new": new_ln,
                        "content": content, "hl": ("context", new_ln) in cited})
            old_ln += 1
            new_ln += 1
    return out


def codeview():
    """Two-pane code view for a touched file (#12): searchfox source on the left,
    the changed lines (rendered from the persisted dossier evidence) on the right.
    No hg/GitHub web viewer, no fetch — cloud-safe."""
    uuid = request.args.get("uuid", "")
    filename = request.args.get("filename", "")
    node = request.args.get("node", "")          # regressor changeset (for display)
    line = request.args.get("line", "")
    channel = request.args.get("channel", "")
    rev = request.args.get("rev", "")            # build source revision (from the DB)
    tree = request.args.get("repo", "") or _searchfox_tree(channel)

    dossier = {}
    if uuid:
        ev = bugzilla_apply.build_evidence(uuid, public=not api.viewer_authorized())
        if ev:
            # A withheld dossier is `{}` here, so the changeset's own diff still renders (it is
            # public hg content) with none of OUR line highlighting, which is the part that says
            # where the analysis was looking.
            dossier = ev.get("dossier") or {}
    diff_lines = _collect_diff_lines(dossier, filename) if filename else []

    # Full diff of the changeset (``node``) for this file, with the dossier's cited
    # (crash-relevant) lines highlighted. Fetched on demand (cached per process) via the
    # patch-extraction raw-rev source; degrades to the cited lines alone on any failure.
    file_diff = []
    if node and filename:
        try:
            from crashclouseau.agent import patch_extract
            cited = {(d["side"], int(d["line"])) for d in diff_lines if d.get("line")}
            file_diff = _file_diff_lines(
                patch_extract.fetch_raw_diff(node, channel), filename, cited
            )
        except Exception as exc:  # pragma: no cover - defensive; degrade to cited lines
            logger.warning("codeview: full diff for %s @ %s failed: %s", filename, node, exc)

    # searchfox indexes ~tip, NOT arbitrary build revisions, so pinning to the crash's
    # build rev gives "Bad revision" (HTTP 500). Use the tip /source/ view, which always
    # resolves; the crash-accurate changed lines live in the right pane (from the
    # dossier). `rev` is kept for display only. (The agent's own searchfox citations
    # work because searchfox-cli returns permalinks at searchfox's INDEXED rev.)
    if filename:
        sf_base = "https://searchfox.org/{}/source/{}".format(tree, filename)
    else:
        sf_base = "https://searchfox.org/{}/".format(tree)
    # searchfox anchors each line as id="line-<n>" (NOT id="<n>"), so the fragment
    # must be "#line-<n>" for the browser to natively scroll to it.
    sf_src = sf_base + ("#line-{}".format(line) if line else "")

    return render_template(
        "codeview.html",
        filename=filename,
        node=node,
        line=line,
        channel=channel,
        rev=rev,
        tree=tree,
        sf_base=sf_base,
        sf_src=sf_src,
        diff_lines=diff_lines,
        file_diff=file_diff,
    )


def diff():
    filename = request.args.get("filename", "")
    line = request.args.get("line", "")
    style = request.args.get("style", "file")
    node = request.args.get("node", "")
    changeset = request.args.get("changeset", "")
    channel = request.args.get("channel", "")
    repo_url = Mercurial.get_repo_url(channel)
    annotate_url = "{}/{}/{}/{}#l{}".format(repo_url, style, node, filename, line)
    diff_url = "{}/diff/{}/{}".format(repo_url, changeset, filename)

    return render_template(
        "diff.html",
        changeset=changeset,
        filename=filename,
        annotate_url=annotate_url,
        diff_url=diff_url,
    )


def _draft_evidence(uuid, changeset):
    """Evidence summary + suspected-regressor author for the preserved enter_bug
    draft (#12). Returns ``(summary_text|None, ni_email|None, author_display|None)``.
    The author is surfaced only when the dossier's culprit node matches the drafted
    changeset. Degrades to ``(None, None, None)`` for any non-culprit/absent verdict."""
    try:
        ev = models.Verdict.get_evidence(uuid)
    except Exception:
        ev = None
    if not ev or ev.get("verdict") != "culprit":
        return None, None, None
    # bug.html is the fourth publishing surface and the sharpest of them: it renders the text we
    # would FILE, which for a memory-safety crash includes `build_exposer_note`'s "so this is a
    # use-after-free or an uninitialised read". It does not come through `build_evidence`, so it
    # needs its own check -- see `sensitive.py`.
    if not api.viewer_authorized() and (
            sensitive.is_withheld((ev.get("dossier") or {}).get("corroborations"))
            or any(disclosure.withheld_filing(ev.get(k))
                   for k in ("filed_bug", "filing_declined", "filing_error"))):
        return None, None, None

    dossier = ev.get("dossier") or {}
    cand = dossier.get("candidate") or {}
    vdict = dossier.get("verdict") or {}
    mech = ((vdict.get("mechanism") or {}).get("statement") or "").strip()
    conf = vdict.get("confidence") or ""

    lines = []
    if mech:
        head = "Clouseau evidence" + (" (confidence {})".format(conf) if conf else "")
        lines.append("{}: {}".format(head, mech))

    node = cand.get("node") or ""
    author = mailmap.author(cand.get("author"), cand.get("author_email"))
    if node:
        detail = "Suspected regressor: {}".format(node)
        if cand.get("bug"):
            detail += " (bug {})".format(cand["bug"])
        if author:
            detail += " by {}".format(author)
        lines.append(detail + ".")

    summary = "\n".join(lines) if lines else None

    matches = bool(node and changeset and node[:12] == changeset[:12])
    author_display = author if (matches and author) else None
    ni_email = None
    if author_display:
        m = _EMAIL_RE.search(author_display)
        if m:
            ni_email = m.group(1)
        elif "@" in author_display and " " not in author_display:
            ni_email = author_display
    return summary, ni_email, author_display


def bug():
    uuid = request.args.get("uuid", "")
    changeset = request.args.get("changeset", "")

    if uuid and changeset:
        summary, culprit_ni, culprit_author = _draft_evidence(uuid, changeset)
        url, ni, signature, bugdata = report_bug.get_info(
            uuid, changeset, evidence_summary=summary
        )
        bugdata = sorted(bugdata.items())
        return render_template(
            "bug.html",
            uuid=uuid,
            url=url,
            needinfo=ni,
            bugdata=bugdata,
            signature=signature,
            evidence_summary=summary,
            culprit_author=culprit_author,
            culprit_ni=culprit_ni,
        )
    abort(404)


def pushlog():
    url = ""
    buildid = request.args.get("buildid", "")
    if buildid:
        channel = request.args.get("channel", "nightly")
        product = request.args.get("product", "Firefox")
        url = pushlog_for_buildid_url(buildid, channel, product)
    else:
        rev = request.args.get("rev", "")
        if rev:
            channel = request.args.get("channel", "nightly")
            product = request.args.get("product", "Firefox")
            url = pushlog_for_rev_url(rev, channel, product)
    if url:
        return redirect(url)

    abort(404)
