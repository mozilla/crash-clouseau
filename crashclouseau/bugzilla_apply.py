# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Recorded-action apply/replay step + evidence-view policy (#12).

The evidence agent only *records* Bugzilla intents through the vendored ``actions``
MCP server (hackbot ``ActionsRecorder`` shape: ``{type, params, reasoning}``) — it
never touches Bugzilla. hackbot ships **no apply step**; Clouseau builds it here.

This module has three jobs:

* ``build_evidence(uuid)`` composes the persisted verdict/dossier/actions with the
  UI/apply policy (``can_apply`` gate + which recorded-action indices are
  apply-eligible) for the read-only panel and ``/api/evidence``. It writes nothing.

* ``apply_recorded_actions(uuid, indices)`` executes the human-confirmed subset of
  recorded actions via Bugzilla REST. It re-reads the persisted actions (never trusts a
  client-supplied action body — the client sends indices only), refuses any ``type``
  outside ``apply.enabled_types``, skips already-applied actions (idempotent), and
  records the outcome so a partial failure leaves landed writes marked applied.

* ``autofile_bug(...)`` files a bug for a reported crash with NO human in the loop.
  Every gate lives in that function and each fails closed; ``AUTOFILE_BUGS`` is its
  kill-switch.

The REST helpers check recognized bug references in public comment bodies and in
the summary and description of new bugs created without groups. The spike filer
(``agent.spike_escalation.file_spike_bug``) uses these helpers too. Both filers honor
the global switch and product holds; channel holds apply only to the ordinary filer.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from itertools import islice

from . import net

from crashclouseau import config, corroborations, disclosure, links, models, sensitive, utils
from crashclouseau.agent import schema
from crashclouseau.logger import logger

# Recorded actions the human-confirmed APPLY step executes directly. ``create_bug`` is
# still intentionally NOT here: a bug the MODEL asked for, replayed from a recorded action
# body, stays human-filed through the report_bug draft. Automatic filing goes through
# ``autofile_bug`` instead, which builds its own payload from the persisted dossier and
# applies its own gates — the model never chooses what gets filed.
_EXECUTABLE = {"bugzilla.add_comment", "bugzilla.update_bug"}

_BZ_REST = "https://bugzilla.mozilla.org/rest/bug"
_HTTP_TIMEOUT = 60


def _bz_rest():
    """The Bugzilla REST base these writes target. Overridable with ``BUGZILLA_REST_URL``
    so the write path can be exercised against staging (bugzilla.allizom.org) with no way
    for a test run to reach production BMO."""
    return os.getenv("BUGZILLA_REST_URL", _BZ_REST)


# --------------------------------------------------------------------------- #
# Read-only evidence view + apply policy
# --------------------------------------------------------------------------- #
def applicable_indices(actions, ui):
    """Indices of recorded actions the apply route is *allowed* to execute now:
    type in ``enabled_types`` and not already applied."""
    enabled = set(ui.get("enabled_types") or [])
    return [
        i
        for i, a in enumerate(actions or [])
        if (a or {}).get("type") in enabled and not (a or {}).get("applied_at")
    ]


def _confidence_ok(confidence, ui):
    return confidence is not None and confidence >= ui.get("apply_min_confidence", 85)


def _apply_eligible(verdict, confidence, ui):
    """Apply is allowed for a high-confidence culprit (>= apply_min) OR a lead at/above
    the lower lead threshold (>= lead_apply_min, #15 phase 4). Abstain is never
    eligible. The human still has to confirm — this only gates whether the control is
    offered / a POST is accepted."""
    if verdict == "culprit":
        return _confidence_ok(confidence, ui)
    if verdict == "lead":
        return confidence is not None and confidence >= ui.get(
            "lead_apply_min_confidence", 50
        )
    return False


def build_evidence(uuid, public=True):
    """Verdict/dossier/actions + UI/apply policy for one UUID, or ``None`` when no
    verdict row exists (panel hidden). Read-only.

    THE ONE CHOKEPOINT FOR PUBLISHING AN ANALYSIS. Three of the four surfaces that can expose a
    dossier come through here -- ``html.crashstack``, ``html.diff`` and ``api.evidence`` -- and
    the autofiler does NOT (it composes its own text via ``report_bug.build_bug_preview``), so
    withholding here cannot suppress a filing. The fourth surface, ``html.bug``, renders the
    drafted comment through ``report_bug.get_info`` and carries its own check.

    ``public`` defaults to True, i.e. to withholding, so a NEW caller is safe by default and has
    to ask for the unredacted dossier on purpose. That default is the whole guard: the failure
    mode this is built against is a fifth surface added later by someone who has never read
    ``sensitive.py``."""
    ev = models.Verdict.get_evidence(uuid)
    if ev is None:
        return None
    unsafe = sensitive.is_withheld((ev.get("dossier") or {}).get("corroborations"))
    if public and (unsafe or any(disclosure.withheld_filing(ev.get(k))
                                 for k in ("filed_bug", "filing_declined", "filing_error"))):
        # Hide the entire analysis, including mechanism text and diff annotations.
        # Keep completion status, but omit restriction details that could name a hidden bug.
        return {"uuid": ev.get("uuid") or uuid,
                "status": ev.get("status"),
                "verdict": None,
                "withheld": True,
                "withheld_kind": "memory_safety" if unsafe else "restricted_bug",
                "withheld_reasons": ((ev.get("dossier") or {})
                                     .get("corroborations") or {}).get(
                                         "memory_unsafe_signals") or [] if unsafe else []}
    # `rationale` is rendered verbatim on crashstack.html, and for a validation-failure
    # abstain it used to be a raw pydantic dump — input_value reprs, errors.pydantic.dev
    # links, the lot. Rewriting it HERE rather than only at the point it is produced also
    # repairs the ~118 dossiers that already have one persisted.
    ev["rationale"] = schema.humanize_validation_reason(ev.get("rationale"))
    ui = config.get_agent_ui()
    idxs = applicable_indices(ev.get("actions"), ui)
    ev["ui"] = ui
    ev["apply_indices"] = idxs
    ev["can_apply"] = bool(
        _apply_eligible(ev.get("verdict"), ev.get("confidence"), ui) and idxs
    )
    return ev


# The web page's budget for one BMO request about a signature. The filer's ``_HTTP_TIMEOUT`` is
# 60 s, which a worker can afford and a page view cannot: the web dyno runs ONE gunicorn worker
# and Heroku's router gives up at 30 s, so a single slow BMO answer would take the whole site
# down with it. The venue search is at most two requests (the open bugs, then the open targets
# of the signature's duplicates), and at 8 s each both fit under the router's clock beside the
# preview's own lookups.
_PAGE_HTTP_TIMEOUT = 8


def open_venues(signature, product, timeout=_PAGE_HTTP_TIMEOUT):
    """The open Bugzilla bugs on *signature* EXACTLY AS THE FILER SEES THEM, for display:
    ``{"venues", "other_app", "metas"}`` (each a list of ``_venue_row`` dicts, oldest id
    first), or ``None`` when BMO could not be asked.

    The same search, the same exact-entry test, the same duplicate-target follow-up and the
    same two splits as ``autofile_bug``, so that what crashstack.html calls "a bug already
    exists for this signature" is the bug the filer would have declined for or commented on --
    not a looser lookup naming bugs the filer ignores, nor a tighter one missing the venue it
    chose. Read-only, unauthenticated, public bugs only, like every venue lookup here.

    ASKED AT PAGE-VIEW TIME rather than read from the run's record, because the record is only
    as informative as the gate that wrote it. The filer's gates run cheapest first and the venue
    search is one of the last, so a run the daily cap declined never asked BMO at all: 8ab28d1a
    (2026-09-17, a culprit at 85 on release) carries ``daily cap 2 reached on release`` and
    nothing else, while dmeehan's bug 2072627 had been open on the signature since the day
    before -- "did you file a bug for this?" had to be answered by hand. And a bug a human files
    AFTER our run is invisible to any record, however complete. ``timeout`` is per request."""
    existing = _open_bugs_for_signature(signature, timeout=timeout, product=product)
    if existing is None:
        return None
    venues, other_app = _split_by_application(existing, product)
    venues, metas = _split_out_metas(venues)
    return {"venues": venues, "other_app": other_app, "metas": metas}


# --------------------------------------------------------------------------- #
# Bugzilla REST writes (every write in the product, the spike filer's included, is one of
# these)
# --------------------------------------------------------------------------- #
def _render_comment(text, timeout=_HTTP_TIMEOUT):
    """Request comment HTML from the configured Bugzilla without an API key."""
    r = net.post("{}/comment/render".format(_bz_rest()), json={"text": text}, timeout=timeout)
    r.raise_for_status()
    return (r.json() or {}).get("html")


def _check_rendered_links(text, where):
    """Check rendered links; refuse request failures, missing HTML, or disallowed links.

    BMO decodes entities and Markdown escapes that ``links.screen`` leaves intact.
    """
    if not text:
        return
    try:
        rendered = _render_comment(text)
    except Exception as exc:
        raise links.LinkRefused("could not render {} to check its links: {}".format(
            where, exc)) from exc
    if rendered is None:
        raise links.LinkRefused("BMO returned no rendering of {}".format(where))
    bad = links.offsite(rendered)
    if bad:
        logger.warning("links: refusing %s, which BMO renders with %d link(s) outside the "
                       "allowlist", where, len(bad))
        raise links.LinkRefused("{} renders with a link outside the allowlist".format(where))


class _WouldPublish(BaseException):
    """Stop a dry run after screening, before its first Bugzilla write.

    Inherit BaseException to bypass the filer's write-error handlers."""

    def __init__(self, action, bug=None):
        super().__init__(action)
        self.action, self.bug = action, bug


_DRY_RUN = contextvars.ContextVar("autofile_dry_run", default=False)


def _stop_if_dry_run(action, bug=None):
    if _DRY_RUN.get():
        raise _WouldPublish(action, bug)


def _note_filing_error(uuid, info):
    """Record a filing error, or return it for deferred recording during a dry run.

    Screening can fail before the dry-run stop; those failures must not write to the DB."""
    if _DRY_RUN.get():
        return {"filing_error": info}
    try:
        models.Dossier.record_filing_error(uuid, info)
    except Exception:                                       # pragma: no cover - defensive
        logger.warning("autofile: could not record the filing error for %s", uuid)
    return {}


_PATH_SEGMENTS = re.compile(r"(?:\.{1,2}([\\/])){3,}")


def _collapse_relative_paths(text):
    """Collapse three or more relative path segments, keeping the final separator."""
    return _PATH_SEGMENTS.sub(r"…\1", text) if text else text


def _post_comment(bug_id, text, is_private, token):
    """Post a comment and return its ID.

    Screen links, check bug references for public comments, then check rendered links."""
    where = "a comment on bug {}".format(bug_id)
    text = _collapse_relative_paths(links.screen_write(text, where))
    if not is_private:
        disclosure.check_public_write(text, bug_id)
    _check_rendered_links(text, where)
    _stop_if_dry_run("comment", bug_id)
    r = net.post(
        "{}/{}/comment".format(_bz_rest(), bug_id),
        headers={"X-Bugzilla-API-Key": token},
        json={"comment": text, "is_private": bool(is_private)},
        timeout=_HTTP_TIMEOUT,
    )
    r.raise_for_status()
    return (r.json() or {}).get("id")


def _put_bug(bug_id, changes, token):
    """Screen and apply field changes; return the bug ID.

    Check public comment bodies for nonpublic bug references, and all comment bodies
    for disallowed rendered links.
    """
    if not changes:
        raise ValueError("update_bug action has no changes to apply")
    changes = links.screen_fields(changes, "an update of bug {}".format(bug_id))
    comment = changes.get("comment") or {}
    if comment.get("body"):
        comment["body"] = _collapse_relative_paths(comment["body"])
        if not comment.get("is_private"):
            disclosure.check_public_write(comment["body"], bug_id)
        _check_rendered_links(comment["body"], "a comment on bug {}".format(bug_id))
    _stop_if_dry_run("comment" if comment.get("body") else "update", bug_id)
    r = net.put(
        "{}/{}".format(_bz_rest(), bug_id),
        headers={"X-Bugzilla-API-Key": token},
        json=changes,
        timeout=_HTTP_TIMEOUT,
    )
    r.raise_for_status()
    return bug_id


class BugzillaRejected(RuntimeError):
    """BMO answered and REFUSED a write (HTTP >= 400).

    Deliberately distinct from a transport failure: when the connection times out we do not
    know whether the write landed, so nothing may be retried.

    ``is_client_error`` narrows that further, and the difference is not academic. A 4xx means
    BMO understood the request and rejected the PAYLOAD — nothing was created, and changing
    the payload is a sensible response. A 5xx (or a gateway page from in front of BMO) means
    the request may have been understood, may have half-run, and had nothing to do with what
    we sent; treating it as "the flags were the problem" would drop a perfectly good needinfo
    during a BMO deploy, and re-posting could file the bug twice."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status

    @property
    def is_client_error(self):
        return self.status is not None and 400 <= self.status < 500


def _create_bug(payload, token):
    """Create a bug through ``_bz_rest()`` and return its ID.

    Screen fields and check rendered description links. Without groups, also check
    summary and description bug references. ``BUGZILLA_REST_URL`` selects the destination.
    """
    payload = links.screen_fields(payload, "a new bug")
    if payload.get("description"):
        payload["description"] = _collapse_relative_paths(payload["description"])
    if not payload.get("groups"):
        disclosure.check_public_write("{}\n{}".format(payload.get("summary") or "",
                                                      payload.get("description") or ""))
    _check_rendered_links(payload.get("description"), "a new bug's description")
    _stop_if_dry_run("new_bug")
    r = net.post(
        _bz_rest(),
        headers={"X-Bugzilla-API-Key": token},
        json=payload,
        timeout=_HTTP_TIMEOUT,
    )
    if r.status_code >= 400:
        # Bugzilla explains a rejection in the BODY; ``raise_for_status`` shows only
        # "400 Client Error", which is useless in a worker log for a payload we cannot
        # reproduce after the fact. Surface the reason.
        raise BugzillaRejected("bugzilla create failed ({}): {}".format(
            r.status_code, (r.text or "")[:400]), status=r.status_code)
    return (r.json() or {}).get("id")


def _link_blockers(bug_id, blockers, token):
    """Add ``blocks`` after it was removed from the create request.

    A PUT containing an invalid bug rejects the whole list, so retry with aliases alone when the
    first attempt mixes aliases and ids. Linking is best-effort because the bug already exists."""
    if not blockers:
        return []
    attempts = [list(blockers)]
    aliases = [b for b in blockers if isinstance(b, str)]
    if aliases and aliases != attempts[0]:
        attempts.append(aliases)
    for attempt in attempts:
        try:
            _put_bug(bug_id, {"blocks": {"add": attempt}}, token)
            return attempt
        except Exception as exc:
            logger.warning("autofile: linking bug %s to %s failed: %s", bug_id, attempt, exc)
    return []


def _link_regressed_by(bug_id, regressors, token):
    """Add ``regressed_by`` after it was removed from the create request.

    Keep this separate from ``blocks`` because one rejected field makes the combined PUT fail.
    The update is best-effort because the bug already exists."""
    if not regressors:
        return []
    try:
        _put_bug(bug_id, {"regressed_by": {"add": list(regressors)}}, token)
        return list(regressors)
    except Exception as exc:
        logger.warning("autofile: setting regressed_by %s on bug %s failed: %s",
                       regressors, bug_id, exc)
    return []


# The per-train flags a bug we file carries, by field-name prefix: `cf_tracking_firefox<N>` (an
# ask) and `cf_status_firefox<N>` (a statement), `_esr<N>` for the ESR family of either.
_TRAIN_FLAG_PREFIXES = ("cf_status_firefox", "cf_tracking_firefox")


def _is_train_flag(key):
    return str(key).startswith(_TRAIN_FLAG_PREFIXES)


def _status_flags(preview, signature, product):
    """Return ``affected`` status fields for the crash's own train and every other live train
    on which Socorro reports the signature. If discovery fails, keep the preview's own-train
    field. Bucket signatures are catch-alls, so do not use them to discover other trains.

    This runs only when filing a new bug. BugBot may infer other statuses from ``regressed_by``;
    its ``regression_set_status_flags`` rule leaves values other than ``---`` unchanged."""
    preview = preview or {}
    flags = dict(preview.get("status_flags") or {})
    if signature and not preview.get("bucket"):
        try:
            from crashclouseau import report_bug, sigage
            trains = sigage.affected_trains(signature, product)
            for flag, value in report_bug.status_flags_for_trains(trains or ()).items():
                flags.setdefault(flag, value)
        except Exception as exc:
            logger.warning("autofile: discovering affected trains for %r failed: %s",
                           signature, exc)
    return flags


def _train_flags(preview, signature, product):
    """Return the tracking nomination and ``affected`` status fields for a new bug's create
    body. BMO's TrackingFlags create hooks remove known tracking fields before inserting the
    bug, then write only active fields visible for its product and component. An unknown field
    name instead rejects the create before insertion; the caller can retry without these fields
    and submit them separately. See ``extensions/TrackingFlags/Extension.pm`` in BMO."""
    preview = preview or {}
    flags = {}
    if preview.get("tracking_flag"):
        flags[preview["tracking_flag"]] = "?"
    flags.update(_status_flags(preview, signature, product))
    return flags


def _put_train_flags(bug_id, flags, token):
    """Submit each train flag separately after a create rejected them.

    Return fields whose PUT returned successfully and names whose PUT raised. This is not a
    readback: an ambiguous network failure may have applied a change."""
    done, refused = {}, []
    for flag in sorted(flags or {}):
        try:
            _put_bug(bug_id, {flag: flags[flag]}, token)
            done[flag] = flags[flag]
        except Exception as exc:
            logger.warning("autofile: setting %s = %s on bug %s failed: %s",
                           flag, flags[flag], bug_id, exc)
            refused.append(flag)
    return done, refused


def _record_train_flags(result, flags, refused=()):
    """Record submitted train fields and fields whose fallback PUT raised.

    This records request outcomes, not a BMO readback. Omit empty result keys."""
    for flag, value in (flags or {}).items():
        if flag.startswith("cf_tracking_"):
            result["tracking_nominated"] = flag
        else:
            result.setdefault("status_flags", {})[flag] = value
    for flag in refused or ():
        if flag.startswith("cf_tracking_"):
            result["tracking_failed"] = flag
        else:
            result.setdefault("status_flags_failed", []).append(flag)


# Preview keys copied unchanged into the create request. `_create_payload` maps relations and
# train flags separately because their API field names differ from the preview's.
_CREATE_KEYS = ("product", "component", "version", "type", "keywords",
                "cf_crash_signature", "groups", "cc")


def _create_payload(preview, email, train_flags=None):
    """Build the create request shared by the ordinary and spike filers.

    Empty relations are omitted. Preview key ``blocked`` becomes API field ``blocks``; train
    flags already use their API ``cf_*`` names."""
    payload = {k: v for k, v in preview.items() if k in _CREATE_KEYS}
    # Empty ones would be sent as `[]`; drop them so an ordinary filing's payload is
    # byte-identical to what it was before this existed. `cf_crash_signature` is empty on a
    # BUCKET bug (the signature stays on the [meta] tracker) and is dropped for the same reason.
    for k in ("groups", "cc", "cf_crash_signature"):
        if not payload.get(k):
            payload.pop(k, None)
    payload["summary"] = preview["title"]
    payload["description"] = preview["comment"]
    # Created CONFIRMED. `clouseau-bot` has been in `canconfirm` since 2026-09-17; before that
    # every filing sat UNCONFIRMED until BugBot's crash-signature rule confirmed it, 5 h to 3
    # days later (2069800, 2067456 -- bug 2071727 comment 1 is what that looks like). Bugzilla
    # derives `is_confirmed` ("Ever confirmed") from the status, so this one key sets both. It
    # can never cost a bug: an account outside the group is not refused, it silently gets
    # UNCONFIRMED (proved on allizom, 2026-09-07), and BugBot confirms it later as before.
    payload["status"] = "NEW"
    if preview.get("blocked"):
        payload["blocks"] = list(preview["blocked"])
    if preview.get("regressed_by"):
        payload["regressed_by"] = list(preview["regressed_by"])
    payload.update(train_flags or {})
    if email:
        payload["flags"] = [{"name": "needinfo", "status": "?", "requestee": email}]
    return payload


_EDITBUGS_BY_TOKEN = {}


def _can_create_relationships(token):
    """Return whether the account has ``editbugs``, cached per token.

    BMO silently ignores create-time relationships without that group. A failed lookup returns
    ``False`` without being cached, so this filing uses the PUT fallback."""
    if token in _EDITBUGS_BY_TOKEN:
        return _EDITBUGS_BY_TOKEN[token]
    root = _bz_rest().rsplit("/bug", 1)[0]
    headers = {"X-Bugzilla-API-Key": token}
    try:
        r = net.get("{}/whoami".format(root), headers=headers, timeout=_HTTP_TIMEOUT)
        r.raise_for_status()
        groups = set((r.json() or {}).get("groups") or [])
    except Exception as exc:
        logger.warning("autofile: could not read the account's groups (%s); relationships go "
                       "by PUT this time", exc)
        return False
    _EDITBUGS_BY_TOKEN[token] = "editbugs" in groups
    if not _EDITBUGS_BY_TOKEN[token]:
        logger.warning("autofile: the account is not in editbugs; relationships go by PUT")
    return _EDITBUGS_BY_TOKEN[token]


def _create_bug_keeping_the_bug(payload, token):
    """Create a bug, removing optional fields after a 4xx refusal.

    Drop ``regressed_by``, ``blocks``, train fields, needinfo, then CC; return the bug ID
    and dropped categories. Omit relationships up front without ``editbugs``.
    Do not retry transport errors or 5xx responses: the POST may have succeeded.
    If all retries fail, raise the first refusal."""
    body, dropped = payload, frozenset()
    relations = [k for k in ("regressed_by", "blocks") if payload.get(k)]
    if relations and not _can_create_relationships(token):
        body = {k: v for k, v in payload.items() if k not in relations}
        dropped = frozenset(relations)
    rungs = [(body, dropped)]
    for name, keys in (("regressed_by", ("regressed_by",)),
                       ("blocks", ("blocks",)),
                       ("train_flags", tuple(k for k in body if _is_train_flag(k))),
                       ("needinfo", ("flags",)),
                       ("cc", ("cc",))):
        if not any(body.get(k) for k in keys):
            continue
        body = {k: v for k, v in body.items() if k not in keys}
        dropped = dropped | {name}
        rungs.append((body, dropped))
    first = None
    for i, (body, dropped) in enumerate(rungs):
        try:
            return _create_bug(body, token), set(dropped)
        except BugzillaRejected as exc:
            if first is None:
                first = exc
            elif str(exc) != str(first):
                logger.error("autofile: create refused again without %s: %s (first: %s)",
                             " and ".join(sorted(dropped)), exc, first)
            if not exc.is_client_error:
                raise exc               # This POST may have succeeded; preserve its ambiguity.
            if i == len(rungs) - 1:
                raise first
            logger.warning("autofile: create rejected (%s); retrying without %s rather than "
                           "losing the bug", exc, " and ".join(sorted(rungs[i + 1][1])))
    raise first  # pragma: no cover - the loop returns or raises


def _existing_needinfos(bug_id, token):
    """The logins that already have a pending ``needinfo?`` on *bug_id*, lowercased, or
    ``None`` when BMO could not be read.

    Authenticated, unlike the other reads here: to a logged-out client Bugzilla hides the
    requestee behind a masked login, and a masked address matches nobody, so an anonymous
    read would report every needinfo as somebody else's."""
    try:
        r = net.get(
            "{}/{}".format(_bz_rest(), bug_id),
            headers={"X-Bugzilla-API-Key": token},
            params={"include_fields": "flags"},
            timeout=_HTTP_TIMEOUT,
        )
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: flag lookup failed for bug %s: %s", bug_id, exc)
        return None
    return {
        f["requestee"].lower()
        for f in ((bugs[0] if bugs else {}).get("flags") or [])
        if f.get("name") == "needinfo" and f.get("status") == "?" and f.get("requestee")
    }


_NEEDINFO_ALREADY = "already_set"


def _set_needinfo(bug_id, email, token):
    """Ask *email* for information on an existing bug, unless somebody already has.

    Returns ``None`` when we set the flag, ``_NEEDINFO_ALREADY`` when *email* was already on
    the hook, and the exception on failure — it never raises, because every caller has
    already made a write it must not lose.

    Two people needinfo'd on one bug is normal and ``_needinfo_changes`` now adds rather than
    replaces, so the only thing left to avoid is asking the SAME person twice: our comment
    would put a second ``needinfo?(x)`` under a question x has not answered yet, which reads
    as a nag and tells them nothing new. The pending flag they already have covers our ask.

    Fails CLOSED when the flags cannot be read. ``new: true`` would keep the write safe for
    everyone else, but the point of the read is the duplicate, and there is no evidence for
    "not asked yet" if BMO would not say. A skipped needinfo is recorded and recoverable; the
    comment naming the regressor is posted either way."""
    existing = _existing_needinfos(bug_id, token)
    if existing is None:
        return RuntimeError("could not read the flags on bug {}".format(bug_id))
    if email.lower() in existing:
        logger.info("autofile: bug %s already has a needinfo on %s; not asking twice",
                    bug_id, email)
        return _NEEDINFO_ALREADY
    try:
        _put_bug(bug_id, _needinfo_changes(email), token)
        return None
    except Exception as exc:
        logger.warning("autofile: needinfo for %s on bug %s failed: %s", email, bug_id, exc)
        return exc


def _add_cc(bug_id, account, token):
    """Add an account to CC; return the update error, or ``None`` on success."""
    try:
        _put_bug(bug_id, {"cc": {"add": [account]}}, token)
        return None
    except Exception as exc:
        logger.warning("autofile: cc of %s on bug %s failed: %s", account, bug_id, exc)
        return exc


_SUMMARY_CRASH_FORMS = ("[@ {}]", "[@ {} ]")


def _summary_is_about(summary, signature):
    """Does this bug SUMMARY carry *signature* the way a crash bug carries it — ``[@ sig]``?

    Replaces a length-and-token gate (``len(sig) >= 16 and ("::" in sig or "|" in sig)``) read
    off two points, ``memcpy`` on one side and ``mozilla::MediaDecoder::SetCDMProxy`` on the
    other. On the top 200 Firefox-nightly signatures (SuperSearch facet 2026-08-07..08-21,
    15131 crashes) the LENGTH half decided only 2 of the 200 — ``OOM | small`` and
    ``js::IsProxy`` — the other 198 being settled by the ``::``/``|`` token alone; and
    ``nsAtom::IsStatic``, the signature this whole venue rule was written about, is exactly 16
    characters, so the panel's most consequential case sat ON the boundary. No test ever
    exercised the threshold: every negative in tests/test_autofile.py was rejected by the token
    test too.

    What the summary search needed was the FORM, not a size. Same 200 signatures: cf-plus-
    bracket adds a bug the ``cf_crash_signature`` search misses for 8/200 and moves the chosen
    venue for 2/200 — the same counts as the gated bare-substring rule — while swapping two
    false venues for two true ones. It DROPS bug 1891138 ("Crash in js::gc::HeaderWord::get
    when doing native allocation profiling of www.itemkey.co.uk/…", Core::Gecko Profiler) and
    bug 2009859 ("3% of doxbee-promise is nsCycleCollectingAutoRefCnt::incr from CallSetup and
    xpc::NativeGlobal", a performance bug) — prose mentions, exactly what the old gate existed
    to avoid. It GAINS bug 2016952 ("Crash in [@ OOM | small]") and bug 1960108 ("A Firefox 137
    tab crashed on YouTube [@ EMPTY: no frame data available; EmptyMinidump ]"), real crash bugs
    on generic signatures the length test refused to search for at all. On ``memcpy`` the bare
    summary substring returns 26 open bugs today (the retired docstring said 32) and the
    bracketed form returns 1, bug 1819825 — the precision the 16 was reaching for is delivered
    by the form.

    MUST NOT EAT bug 1990812, ``[Intermittent] Crash on canalplus.com … [@
    mozilla::MediaDecoder::SetCDMProxy ]`` — hence the TRAILING-SPACE variant, which is how that
    bug writes it in both its summary and its ``cf_crash_signature``. On the 51 filed-panel
    signatures plus the four counter-example ones this rule differs from the retired one for
    exactly ONE, ``mozilla::detail::MutexImpl::mutexLock``, where it removes both bad venues
    that filing 2064274 would otherwise have landed on (1695119 "Crash @ …mutexLock() |
    …WebProgressListener::OnStateChange" and 1777373 "Frequent Hit
    MOZ_CRASH(mozilla::detail::MutexImpl::mutexLock: pthread_mutex_lock failed)").

    Exact-form rather than the prefix BMO is asked for, and INSURANCE rather than a measured
    save. ``[@ sig`` over-matched a LONGER signature for 3 of the 200 —
    ``mozilla::widget::WlLogHandler`` against bug 1996736 ``Crash in [@
    mozilla::widget::WlLogHandler_UnknownObject]``, plus ``amdxx64.dll`` and
    ``IPCError-browser | ShutDownKill`` — but every one of those bugs ALSO carries the longer
    signature in its ``cf_crash_signature``, which the cf side accepted as a bare substring at
    the time, so the union the caller kept was identical: the exact form changed the keep-set
    for 0 of the 200 and moved the venue for 0. The cf side is an exact entry too now
    (``_row_is_about``), so those three rows drop on both sides -- a longer signature is a
    different signature. What this half guards is a shape the panel does not contain — a crash
    bug with an EMPTY ``cf_crash_signature`` (1891138, 2009859 and 1960108 each have one)
    whose summary carries a longer signature. Case-insensitive because BMO's ``substring``
    operator is, and anything this sees was already returned by that search."""
    low = (summary or "").lower()
    sig = (signature or "").strip().lower()
    return bool(sig) and any(form.format(sig) in low for form in _SUMMARY_CRASH_FORMS)


def _signature_field_entries(field):
    """The signatures a ``cf_crash_signature`` field carries, one per ``[@ ...]`` entry, bare.

    Split on the OPENING ``[@`` and take ONE closing bracket off each piece; never scan to the
    first ``]``, because a signature can end in one -- bug 1996583 carries two entries of the
    shape ``[@ mozilla::detail::InvalidArrayIndex_CRASH | mozilla::Array<T>::operator[] | ...]``
    and a regex to the first ``]`` reads them as ``... operator[``. Entries may be separated by
    newlines (BMO's own layout), CRLF or a space; the trailing-space form ``[@ sig ]`` (bug
    1990812) strips to the bare signature like any other. Text before the first ``[@`` -- a
    field somebody typed without brackets -- is kept as an entry too, so it can still match
    exactly."""
    return utils.bugzilla_signature_entries(field)


def _row_is_about(bug, signature):
    """Does this BMO row really carry *signature*, or did the OR over-match?

    One request asks ``cf_crash_signature`` for the bare signature as a SUBSTRING, OR
    ``short_desc`` for the prefix ``[@ sig``, and the response does not say which clause
    matched, so both are re-checked here -- and both re-checks are EXACT. The cf side is an
    exact ``[@ sig]`` entry (``_signature_field_entries``); the summary side demands the exact
    crash-bug form (``_summary_is_about``). The substring is the fetch, not the test.

    The cf side used to be a bare substring, on the argument that the field "only ever holds
    signatures". It does -- but one signature can be a PREFIX of another, and for
    ``AsyncShutdownTimeout`` it routinely is: the blockers are comma-joined, so the one-blocker
    ``AsyncShutdownTimeout | profile-before-change | CookiePersistentStorage: cookies.sqlite
    closing`` is contained in the two-blocker ``...cookies.sqlite closing,ServiceWorkerRegistrar:
    Flushing data`` (bug 2067456, our own nightly filing), and the substring took that bug as the
    venue for a release crash on the shorter signature (0027161c, 2026-09-06). Measured over
    every comment-on-existing filing ever made (17): 16 venues carried the exact signature and 1
    was substring-only -- bug 2068006 took the one-blocker ``ServiceWorkerRegistrar: Flushing
    data`` while carrying only multi-blocker supersets. Same shape both times, and only that
    direction exists: a longer search never substring-matches a shorter entry. On a ``skip``
    channel an over-matched venue is a FULL STOP ("open bug N exists"), so this decided release's
    only rung-70 finding of its first held week; on the fixed-after-build side, which shares this
    re-check, a FIXED bug about a longer signature would suppress a filing on the shorter one.

    Case-insensitive on both sides, because BMO's ``substring`` operator is and anything this
    sees was already returned by that search. Lambda demanglings are the CALLER's business:
    ``_open_bugs_for_signature`` asks once per ``utils.lambda_siblings`` spelling."""
    sig = (signature or "").strip().lower()
    if not sig:
        return False
    return _cf_is_about(bug, sig) or _summary_is_about(bug.get("summary"), sig)


def _cf_is_about(bug, signature):
    """Match an exact ``cf_crash_signature`` entry, ignoring case."""
    sig = (signature or "").strip().lower()
    return bool(sig) and any(entry.lower() == sig for entry in
                             _signature_field_entries(bug.get("cf_crash_signature")))


def _summary_only(venue, regressor_bug=None):
    """Reject summary-only comment venues, except the regressor's own bug."""
    venue = venue or {}
    return bool(venue.get("summary_only")) and venue.get("id") != regressor_bug


def _cf_first(rows):
    """Put summary-only rows last, preserving order within each group."""
    return sorted(rows or [], key=lambda b: bool(b.get("summary_only")))


def _first(rows):
    """Return the first row as a venue selection."""
    return (rows[0] if rows else None,)


def _row_for(rows, bug_id):
    return next((b for b in rows if b["id"] == bug_id), None) if bug_id is not None else None


def _venue_draft(uuid_info, stack, dossier, incomplete_fix=None):
    """Build the judge's draft; return ``""`` if no preview can be built."""
    from crashclouseau import report_bug

    try:
        preview = report_bug.build_bug_preview(uuid_info, stack, dossier,
                                               incomplete_fix=incomplete_fix)
        return (preview or {}).get("comment") or ""
    except Exception:
        logger.warning("autofile: venue judge draft failed", exc_info=True)
        return ""


def _pick_same_defect(pool, pick, draft):
    """Return ``(selection, rejected)`` after skipping venues judged ``different``.

    *pick* returns ``(venue, ...)``; a ``None`` venue ends selection. Preserve its extra
    fields and collect rejections as ``{bug, reason}``. Build *draft* at most once.
    Keep the venue on an empty draft, failed check or exhausted ``max_venues`` limit."""
    from crashclouseau.agent import venue_judge

    cfg = config.get_agent_venue_judge()
    rejected = []
    text = None
    pool = list(pool or [])
    while True:
        selection = pick(pool)
        venue = selection[0]
        if venue is None or not cfg["enabled"] or len(rejected) >= cfg["max_venues"]:
            return selection, rejected
        if text is None:
            text = draft() or ""
        if not text:
            return selection, rejected
        verdict = venue_judge.check(venue["id"], text, cfg)
        if not verdict or verdict["verdict"] != "different":
            return selection, rejected
        logger.info("autofile: bug %s tracks a different defect: %s", venue["id"],
                    verdict["reason"])
        rejected.append({"bug": venue["id"], "reason": verdict["reason"]})
        pool = [b for b in pool if b["id"] != venue["id"]]


def _summary_only_decline(venue):
    return {"filed": False, "bug": venue["id"], "summary_only": True,
            "skipped": ("open bug {} names this signature only in its summary, not in its "
                        "crash signature field; not commenting there").format(venue["id"])}


# How many other names of the crash the venue search may add to its OR. Each costs two clauses
# on the BMO query; the family of one signature is rarely more than four names (2070554's four
# `WaitOnAddress` spellings are the widest case measured).
_MAX_FAMILY_SPELLINGS = 8


def _family_spelling_map(signature, family):
    """``{spelling: {"via", "relation", "since"}}`` -- every OTHER name of this crash the venue
    search should ask for (``sigfamily``: handoff predecessors first, then the live siblings,
    each in every lambda demangling), minus the signature's own spellings. ``since`` is the
    ISO instant the crash took the new name (S's first build on the channel), set on handoff
    predecessors only: it is the ``venue_since`` clock a bug on the OLD name is dated by."""
    from crashclouseau import sigage, sigfamily

    own = {s.lower() for s in utils.lambda_siblings(signature)}
    fam = family or {}
    since = None
    build = fam.get("s_first_build")
    if build and fam.get("predecessors"):
        dt_ = sigage._buildid_to_dt(build)
        since = dt_.isoformat() if dt_ else None
    out = {}
    names = sigfamily.filing_spellings(fam, signature)
    for name, relation in islice(names, _MAX_FAMILY_SPELLINGS):
        for spelling in utils.lambda_siblings(name):
            if spelling.lower() in own or spelling in out:
                continue
            out[spelling] = {"via": name, "relation": relation,
                             "since": since if relation == "handoff" else None}
    return out


def _signature_search_params(spellings, fields, resolution=None, cf_only=()):
    """Search spellings in crash signatures and bracketed summaries; *cf_only* only in signatures."""
    params = {"include_fields": fields, "j_top": "OR"}
    if resolution is not None:
        params["resolution"] = resolution
    clauses = []
    for spelling in spellings:
        clauses.extend((("cf_crash_signature", spelling), ("short_desc", "[@ " + spelling)))
    clauses.extend(("cf_crash_signature", spelling) for spelling in cf_only)
    for i, (field, value) in enumerate(clauses, start=1):
        params["f{}".format(i)] = field
        params["o{}".format(i)] = "substring"
        params["v{}".format(i)] = value
    return params


_MAX_TRUNCATIONS = 4
_MIN_FRAME_KEY = 8
_CALLS_RE = re.compile(r"(?:::\s*(?:operator\(\)|\{\{closure\}\}|\{closure#\d+\}))+")
# Generic thread entry points do not distinguish callers.
_THREAD_ENTRY_RE = re.compile(r"^(?:BaseThreadInitThunk|RtlUserThreadStart|start_thread"
                              r"|thread_start|__?clone3?|_?_pthread_(?:start|body))$")


def _signature_truncations(signature):
    """Map code-bearing prefixes to an omitted frame, keeping the longest few.

    Prefer the first specific omitted frame, falling back to the first symbol.
    Exclude thread entries, keys already in the prefix and AsyncShutdownTimeout signatures.
    Keep the IPC annotation on each prefix and choose the omitted frame from the stack.
    """
    from crashclouseau import sigfamily

    if not sigfamily.family_eligible(signature):
        return {}
    parts = sigfamily.frames(signature)
    annotation = sigfamily.ipc_message_annotation(parts)
    frames = [part for part in parts if part != annotation]
    suffix = [annotation] if annotation else []
    truncations = {}
    for boundary in range(len(frames) - 1, 0, -1):
        kept = {_frame_key(f) for f in frames[:boundary]}
        omitted = [f for f in frames[boundary:]
                   if not _THREAD_ENTRY_RE.match(f) and _frame_key(f) not in kept]
        cut = next((f for f in omitted if sigfamily.specific_frame(f)), None) \
            or next((f for f in omitted if sigfamily.symbol_frames(f)), None)
        prefix = frames[:boundary]
        if cut is None or len(_frame_key(cut)) < _MIN_FRAME_KEY \
                or not sigfamily.symbol_frames(" | ".join(prefix)):
            continue
        truncations[" | ".join(prefix + suffix)] = cut
        if len(truncations) >= _MAX_TRUNCATIONS:
            break
    return truncations


def _fold_frames(text):
    """Normalize symbols, fold nested lambda/closure calls and lowercase the result."""
    from crashclouseau import sigfamily

    return _CALLS_RE.sub("::operator()", sigfamily.normalize_frame(text)).lower()


def _frame_key(frame):
    """Keep two scope components, plus the call operator for lambdas and closures."""
    parts = _fold_frames(frame).strip().split("::")
    width = 3 if parts[-1] == "operator()" else 2
    return "::".join(p.strip() for p in parts[-width:])


def _summary_parts(summary):
    """Split a summary into bracketed signatures and surrounding prose.

    Balance brackets to keep ``operator[]`` in the signature and trailing tags in prose.
    """
    first, *pieces = re.split(r"\[@\s*", summary or "")
    signatures, prose = [], [first]
    for piece in pieces:
        depth, end = 1, len(piece)
        for bracket in re.finditer(r"[\[\]]", piece):
            depth += 1 if bracket[0] == "[" else -1
            if depth == 0:
                end = bracket.start()
                break
        signatures.append(piece[:end].strip())
        prose.append(piece[end + 1:])
    return signatures, " ".join(prose)


_PROSE_IPC_MESSAGE_RE = re.compile(r"IPC_Message_Name=([^\s|\[\],;()]+)"
                                   r"|\b(P[A-Z]\w*::(?:Msg|Reply)_\w+)")


def _truncation_venue(bug, short, cut):
    """Require the shorter signature and same-message evidence of the omitted frame."""
    from crashclouseau import sigfamily

    key = _frame_key(cut)
    if len(key) < _MIN_FRAME_KEY or not _cf_is_about(bug, short):
        return False
    message = sigfamily.ipc_message_name(short)
    pattern = re.compile(r"(?<!\w){}(?!\w)".format(re.escape(key)))
    signatures, prose = _summary_parts(bug.get("summary"))
    summary_messages = {annotation or name for annotation, name in _PROSE_IPC_MESSAGE_RE.findall(prose)}
    for signature in signatures:
        summary_message = sigfamily.ipc_message_name(signature)
        summary_messages.add(summary_message)
        if summary_message == message and any(pattern.search(_fold_frames(frame))
                                              for frame in sigfamily.frames(signature)):
            return True
    # Prose can describe any message in the summary.
    if summary_messages <= {message} and pattern.search(_fold_frames(prose)):
        return True
    return any(_frame_key(f) == key
               for entry in _signature_field_entries(bug.get("cf_crash_signature"))
               if sigfamily.ipc_message_name(entry) == message
               for f in sigfamily.frames(entry))


def _open_bugs_for_signature(signature, timeout=_HTTP_TIMEOUT, family=None, product=None,
                             extra=()):
    """Return public open venues for the signature and its family, sorted by bug ID.

    *extra* contains internal-frame spellings for R8 helper signatures. Matches record
    ``carries_frame`` and use ``outline`` unless a family relation already exists.
    A frame match outside the foreign products drops own-signature rows lacking that frame.

    Recheck substring results against exact signature entries or bracketed signatures
    in summaries, including lambda variants. Direct family matches record ``via_signature``
    and ``via_relation``; handoffs use the new name's first build as ``venue_since``.
    Mark direct matches ``summary_only`` when no searched name is in ``cf_crash_signature``.
    Truncation matches record ``via_relation="truncation"`` and the omitted ``via_frame``.
    Duplicate searches exclude truncations.

    Merge duplicate targets, then prefer own-signature venues (including metas) in
    ``product``'s application over sibling-only and shorter-signature matches. Keep handoff
    matches.

    Return ``None`` if the direct search fails; duplicate lookup failures leave direct
    matches intact."""
    if not signature:
        return []
    sig = signature.strip()
    # EVERY SPELLING OF THE LAMBDA, not just the one this crash came in under: the `<T>` and `$`
    # demanglings of one lambda are one defect (`utils.lambda_siblings`), and a bug filed on the
    # Windows spelling is the venue for the Linux crash too. Two clauses per spelling, same
    # `j_top: OR`.
    own = sorted(utils.lambda_siblings(sig))
    others = _family_spelling_map(sig, family)
    # Preserve family relations without losing internal-frame provenance.
    frames = [s for s in extra or () if s and s not in own]
    for spelling in frames:
        others.setdefault(spelling, {"via": spelling, "relation": "outline", "since": None})
    spellings = own + sorted(others)
    known = {s.lower() for s in spellings}
    truncations = {s: cut for t, cut in _signature_truncations(sig).items()
                   for s in sorted(utils.lambda_siblings(t)) if s.lower() not in known}
    params = _signature_search_params(
        spellings, "id,summary,status,resolution,creation_time,product,keywords,"
                   "cf_crash_signature,regressed_by", resolution="---",
        cf_only=truncations)
    try:
        r = net.get(_bz_rest(), params=params, timeout=timeout)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        # Fail CLOSED: if we cannot tell whether a bug exists, do not file a possible
        # duplicate. A missed filing is recoverable; a duplicate on BMO is not.
        logger.warning("autofile: signature bug lookup failed for %r: %s", signature, exc)
        return None
    # ``regressed_by`` rides along because it decides whether a venue wants our comment at
    # all — see the gate in ``autofile_bug``. Free: same request, one more field.
    rows = []
    ranked_others = sorted(others, key=lambda s: (_relation_rank(others[s]["relation"]), s))
    for b in sorted(bugs, key=lambda b: b.get("id", 0)):
        if not b.get("id"):
            continue
        row = _venue_row(b)
        if not any(_row_is_about(b, s) for s in own):
            via = next((s for s in ranked_others if _row_is_about(b, s)), None)
            if via is not None:
                match = others[via]
                row["via_signature"] = match["via"]
                row["via_relation"] = match["relation"]
                if match["since"]:
                    row["venue_since"] = match["since"]
            else:
                short = next((t for t in truncations
                              if _truncation_venue(b, t, truncations[t])), None)
                if short is None:
                    continue
                row["via_signature"] = short
                row["via_relation"] = "truncation"
                row["via_frame"] = truncations[short]
        if any(_row_is_about(b, s) for s in frames):
            row["carries_frame"] = True
        if not any(_cf_is_about(b, s) for s in spellings) \
                and row.get("via_relation") != "truncation":
            row["summary_only"] = True
        rows.append(row)
    relations = {s: v["relation"] for s, v in others.items()}
    merged = _merge_duplicate_targets(
        rows, _duplicate_targets_for_signature(sig, timeout=timeout, spellings=spellings,
                                               relations=relations, frames=frames))
    # Foreign frame matches must not suppress eligible outline-only venues.
    foreign = config.get_other_app_products(product)
    if any(r.get("carries_frame") and _evicts(r) and (r.get("product") or "") not in foreign
           for r in merged):
        merged = [r for r in merged if r.get("carries_frame") or r.get("via_relation")]
    return _prefer_own_signature(merged, product)


def _evicts(row):
    """Summary-only rows cannot displace other venues unless they are metas."""
    return not row.get("summary_only") or "meta" in (row.get("keywords") or [])


def _prefer_own_signature(rows, product):
    """Prefer same-application own-signature venues over siblings and truncations.

    Keep handoff matches. Summary-only rows qualify only if they are metas."""
    foreign = config.get_other_app_products(product)
    if any(not r.get("via_relation") and _evicts(r) and (r.get("product") or "") not in foreign
           for r in rows):
        return [r for r in rows if r.get("via_relation") not in ("sibling", "truncation")]
    return rows


def _venue_row(bug):
    """The row shape every venue consumer reads, from one BMO bug dict."""
    return {"id": bug["id"], "creation_time": bug.get("creation_time"),
            "product": bug.get("product"), "keywords": bug.get("keywords") or [],
            "regressed_by": bug.get("regressed_by") or []}


_RELATION_RANK = {None: 0, "handoff": 1, "sibling": 2, "truncation": 3}


def _relation_rank(relation):
    return _RELATION_RANK.get(relation, len(_RELATION_RANK))


def _merge_duplicate_targets(rows, targets):
    """Merge direct matches and duplicate targets by bug ID.

    For shared IDs, keep the latest valid ``venue_since``, union ``via_duplicates``,
    and take the stronger relation. A stronger duplicate relation clears ``via_signature``.
    Return rows sorted by bug ID."""
    from crashclouseau import sigage

    by_id = {r["id"]: r for r in rows or []}
    for t in targets or []:
        row = by_id.get(t["id"])
        if row is None:
            by_id[t["id"]] = dict(t)
            continue
        # A matching duplicate links the signature to this target.
        row.pop("summary_only", None)
        if _relation_rank(t.get("via_relation")) < _relation_rank(row.get("via_relation")):
            row.pop("via_signature", None)
            row.pop("via_relation", None)
            if t.get("via_relation"):
                row["via_relation"] = t["via_relation"]
        dated = [(sigage.to_datetime(s), s) for s in (row.get("venue_since"), t.get("venue_since"))
                 if s]
        dated = [(d, s) for d, s in dated if d is not None]
        if dated:
            row["venue_since"] = max(dated)[1]
        via = {*(row.get("via_duplicates") or []), *(t.get("via_duplicates") or [])}
        if via:
            row["via_duplicates"] = sorted(via)
        if t.get("carries_frame"):
            row["carries_frame"] = True
    return [by_id[k] for k in sorted(by_id)]


# Bound lookup rounds; cached hops handle revisits and cycles.
_DUP_CHAIN_MAX_HOPS = 5


def _duplicate_targets_for_signature(signature, timeout=_HTTP_TIMEOUT, spellings=None,
                                     relations=None, frames=()):
    """Return public open targets of exact-signature duplicates, sorted by bug ID.

    Follow duplicate chains; omit closed or unavailable targets. Return ``[]`` on lookup
    failure. ``venue_since`` is the latest valid resolution timestamp across merged paths;
    ``via_duplicates`` records their duplicate IDs.

    Preserve the strongest relation and internal-frame provenance across duplicate paths.
    ``frames`` and ``outline`` relations set ``carries_frame``. Own-signature matches omit
    ``via_relation``; all targets omit ``via_signature`` and do not request attachment."""
    sig = (signature or "").strip()
    if not sig:
        return []
    # Search own lambda variants and any family spellings supplied by the caller.
    spellings = sorted(set(spellings or ()) | utils.lambda_siblings(sig))
    params = _signature_search_params(
        spellings, "id,summary,cf_crash_signature,dupe_of,cf_last_resolved",
        resolution="DUPLICATE")
    try:
        r = net.get(_bz_rest(), params=params, timeout=timeout)
        r.raise_for_status()
        dups = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: duplicate lookup failed for %r: %s", signature, exc)
        return []

    relations = relations or {}
    sources = []
    for bug in dups:
        if not bug.get("id") or not bug.get("dupe_of"):
            continue
        matched = [s for s in spellings if _row_is_about(bug, s)]
        if not matched:
            continue
        rels = {relations.get(s) for s in matched}
        if any(s in frames for s in matched):
            rels.add("outline")
        sources.append((bug["id"], bug["dupe_of"], bug.get("cf_last_resolved"), rels))
    return _follow_duplicate_venues(sources, timeout=timeout)


def _follow_duplicate_venues(sources, timeout=_HTTP_TIMEOUT):
    """Find open public targets for (duplicate ID, target ID, resolution date, relations) tuples.

    Skip missing rows and return an empty list on request failure.
    """
    from crashclouseau import sigage

    def tie(into, target, since, via, rels):
        cur = into.setdefault(target, {"since": None, "via": [], "rels": set()})
        if since is not None and (cur["since"] is None or since > cur["since"]):
            cur["since"] = since
        cur["via"] = sorted({*cur["via"], *via})
        cur["rels"] |= set(rels)

    def later(a, b):
        return max((x for x in (a, b) if x is not None), default=None)

    pending = {}
    for source, target, resolved, relations in sources:
        tie(pending, target, sigage.to_datetime(resolved), [source], relations)
    out = {}
    out_rels = {}
    hops = {}
    seen = set()
    for _hop in range(_DUP_CHAIN_MAX_HOPS):
        # Forward new provenance through cached duplicate hops; stop at cycles.
        for k in [k for k in pending if k in hops]:
            t = pending.pop(k)
            since, via, walked = t["since"], list(t["via"]), set()
            while k in hops and k not in walked:
                walked.add(k)
                via.append(k)
                k, resolved = hops[k]
                since = later(since, resolved)
            if k not in walked:
                tie(pending, k, since, via, t["rels"])
        # Merge additional paths into targets already found.
        for k in [k for k in pending if k in out]:
            t = pending.pop(k)
            row = out[k]
            since = sigage.to_datetime(row.get("venue_since"))
            if t["since"] is not None and (since is None or t["since"] > since):
                row["venue_since"] = t["since"].isoformat()
            row["via_duplicates"] = sorted({*row["via_duplicates"], *t["via"]})
            out_rels[k] |= t["rels"]
        pending = {k: v for k, v in pending.items() if k not in seen}
        if not pending:
            break
        seen.update(pending)
        fetched = _bugs_by_id(sorted(pending), timeout=timeout)
        if fetched is None:
            return []
        following = {}
        for b in fetched:
            t = pending.get(b.get("id"))
            if t is None:
                continue
            resolution = (b.get("resolution") or "").upper()
            if not resolution:
                row = _venue_row(b)
                if t["since"] is not None:
                    row["venue_since"] = t["since"].isoformat()
                row["via_duplicates"] = t["via"]
                out[b["id"]] = row
                out_rels[b["id"]] = set(t["rels"])
            elif resolution == "DUPLICATE" and b.get("dupe_of"):
                resolved = sigage.to_datetime(b.get("cf_last_resolved"))
                hops[b["id"]] = (b["dupe_of"], resolved)
                tie(following, b["dupe_of"], later(t["since"], resolved), [*t["via"], b["id"]],
                    t["rels"])
        pending = following
    for k, row in out.items():
        rel = min(out_rels[k], key=_relation_rank)
        if rel:
            row["via_relation"] = rel
        if "outline" in out_rels[k]:
            row["carries_frame"] = True
    return [out[k] for k in sorted(out)]


def _bugs_by_id(ids, timeout=_HTTP_TIMEOUT, fields=None):
    """Fetch public bugs by ID; return ``None`` on read errors."""
    if not ids:
        return []
    params = {
        "id": ",".join(str(i) for i in ids),
        "include_fields": fields or "id,status,resolution,dupe_of,cf_last_resolved,creation_time,"
                                    "product,keywords,regressed_by",
    }
    try:
        r = net.get(_bz_rest(), params=params, timeout=timeout)
        r.raise_for_status()
        return (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: bug lookup failed for %s: %s", ids, exc)
        return None


# A FIXED endpoint passes this guard; the later filing gates still apply.
# DUPLICATE must be followed to an endpoint before its resolution can be judged.
_REFILEABLE_RESOLUTIONS = ("FIXED",)


def _own_bug_out_of_sight(prior, existing):
    """Return a skip result for a prior filing, or ``None`` to continue.

    If *existing* contains our bug or lists it in ``via_duplicates``, leave it to the
    venue selection and comment guards without another lookup.

    Otherwise, read our bug anonymously and follow ``dupe_of``. Only a FIXED endpoint
    passes this guard. Skip missing/unreadable rows, open bugs, other resolutions,
    and incomplete chains (hop limit, cycles or missing ``dupe_of``). A missing row
    is treated as restricted: anonymous lookups omit restricted bugs.

    Called for prior filings on ``comment`` channels; other modes skip them earlier.
    """
    bug = (prior or {}).get("bug")
    try:
        bug = int(bug)
    except (TypeError, ValueError):
        # A failed prior-filing lookup or invalid bug ID must prevent another filing.
        return {"filed": False, "skipped": "prior-filing lookup failed; not risking a duplicate",
                "prior_signature_filing": prior}
    for row in existing or []:
        if row.get("id") == bug or bug in (row.get("via_duplicates") or []):
            return None
    rows = _bugs_by_id([bug])
    row = next((r for r in rows or [] if r.get("id") == bug), None)
    target = None
    for _hop in range(_DUP_CHAIN_MAX_HOPS):
        if row is None or (row.get("resolution") or "").upper() != "DUPLICATE" \
                or not row.get("dupe_of"):
            break
        target = row["dupe_of"]
        rows = _bugs_by_id([target])
        row = next((r for r in rows or [] if r.get("id") == target), None)
    if rows is None:
        state, why = "unreadable", "could not be read from Bugzilla"
    elif row is None:
        state, why = "restricted", "is restricted, so the venue search cannot see it"
    else:
        resolution = (row.get("resolution") or "").upper()
        if resolution in _REFILEABLE_RESOLUTIONS:
            return None
        if not resolution:
            state, why = "open", ("is open but was not found by the venue search" if target
                                  else "is open but no longer carries the signature")
        elif resolution == "DUPLICATE":
            # The hop limit or missing dupe_of left the endpoint unknown.
            state, why = "unresolved", "has a duplicate chain that was not followed to its end"
        else:
            state, why = resolution, "was resolved {}".format(resolution)
    if target:
        # Omit restricted or unreadable target IDs from the skip message.
        dup = "bug {}".format(target) if state not in ("restricted", "unreadable") else "a bug"
        state, why = "duplicate_" + state, "was resolved as a duplicate of {} that {}".format(
            dup, why)
    return {"filed": False, "bug": bug,
            "skipped": "already filed bug {} for this signature; it {} — not filing "
                       "again".format(bug, why),
            "prior_signature_filing": prior, "own_bug_state": state}


def _via_clause(venue):
    """`` (on this crash's earlier name `P`)`` / `` (on its sibling spelling `P`)``, for a venue
    row reached through another name of the crash; ``""`` otherwise."""
    via = (venue or {}).get("via_signature")
    if not via:
        return ""
    kind = {"handoff": "earlier name", "outline": "first internal frame",
            "truncation": "shorter signature"}.get(venue.get("via_relation"), "sibling spelling")
    return " (on this crash's {} `{}`)".format(kind, via)


def _attaches_signature(venue, signature):
    """Check whether an alternate-name match permits signature attachment.

    Exclude R8 helper signatures and internal-frame matches."""
    venue = venue or {}
    return (bool(venue.get("via_signature")) and venue.get("via_relation") != "outline"
            and not venue.get("carries_frame") and not utils.is_outline_signature(signature))


def _via_fields(venue):
    """The audit keys of a decline about a venue reached through another name."""
    via = (venue or {}).get("via_signature")
    if not via:
        return {}
    return {"venue_via_signature": via, "venue_via_relation": venue.get("via_relation")}


def _bucket_of(dossier):
    """The awaited-work bucket key of this crash (``hang.bucket_key`` via the orchestrator's
    ``hang_awaited_work`` record), or ``""`` when the crash is not a hang whose awaited thread
    was found."""
    work = ((dossier or {}).get("corroborations") or {}).get("hang_awaited_work") or {}
    return str(work.get("bucket") or "")


def _different_bucket(prior, bucket):
    """Was our earlier filing on this signature about a DIFFERENT bucket than *bucket*? Only
    when both KEYS are known: an unknown on either side reads as the same bucket, so the one-
    bug-per-signature stop keeps applying wherever the cohort cannot be told apart.

    THE KEY ALONE, NEVER THE TITLE. A bucket title is the model's sentence (or the mechanism's
    first sentence) and two runs on one cause write two of them, so "the titles differ" is not
    "the causes differ"; read as a difference it would file the same cause twice. A non-hang
    bucket bug has no key and is therefore one bug per signature (the lookup in
    ``models.Dossier.already_filed_for_signature`` matches any prior filing for it)."""
    previous = str((prior or {}).get("bucket") or "")
    bucket = str(bucket or "")
    return bool(previous and bucket and previous != bucket)


def _split_by_application(bugs, product):
    """``(venues, other_app)`` — the open bugs that can be about a *product* crash, and the
    ones that belong to a different application built on Gecko.

    Gecko is shared, so the signature is shared; the crash is not. Crash
    ``05381864-aa6e-402f-a1fd-56a3e0260816`` (Firefox nightly 155) had exactly ONE open bug
    anywhere on BMO for its signature — 2057980, ``MailNews Core :: Networking: Exchange``, a
    Thunderbird 153 crash triggered by a proprietary Exchange add-on and already understood
    there — and the age test happily accepted it, so the regression was reported into a
    Thunderbird bug, needinfo included. Same Gecko assertion, different application, different
    cause, and a team with no reason to read it.

    Not a duplicate risk either, which is what makes this a clean drop rather than a trade: a
    Firefox crash bug and a Thunderbird crash bug on one shared signature are two bugs by
    construction. The new bug cross-references what it filed past
    (``report_bug.build_other_app_bugs_note``).

    A bug with NO product counts as a venue. The caller's every default is to comment, so this
    may only drop what it can positively identify as somebody else's."""
    foreign = config.get_other_app_products(product)
    ours = [b for b in bugs or [] if (b.get("product") or "") not in foreign]
    theirs = [b for b in bugs or [] if (b.get("product") or "") in foreign]
    return ours, theirs


def _split_out_metas(bugs):
    """``(venues, metas)`` — the open bugs that can hold a crash report, and the ``[meta]``
    trackers that cannot.

    A meta bug is a list of other bugs. Posting a stack, a needinfo and a regressor claim into
    one buries the analysis among dozens of unrelated dependencies and asks the question of
    whoever happens to own the tracker. On the top 200 Firefox-nightly signatures (SuperSearch
    facet 2026-08-07..08-21) the oldest open same-application bug is a meta for 9/200 = 4.5%
    (95% CI 2.4–8.3), four distinct trackers: 1279293 ``[meta] Crash in [@ IPCError-browser |
    ShutDownKill]``, 858032 ``[meta] crashes in EnterBaseline / EnterJit``, 1472062 and 1588498.

    THE OBVIOUS DETECTOR IS THE WRONG ONE, and it is worth saying because it is the diagnosis
    this rule arrived with: tightening the summary search fixes NOTHING here. All nine arrive
    through ``cf_crash_signature`` — bug 1279293's own ``cf_crash_signature`` IS ``[@
    IPCError-browser | ShutDownKill]`` — and the count is 9/200 either way with the summary
    clause removed. The ``[meta]`` summary prefix is a convention, not a field; the ``meta``
    KEYWORD is set on all four, so that is what this reads.

    COST MEASURED ZERO: no meta appears among the 10 top-200 signatures where a two-day-old
    regressor SHOULD comment on an open bug, nor among the 6 venues the filer has ever
    accepted. It cannot: all four metas were filed 2013–2019, so ``_bug_for_this_regression``
    already rejects them for any recent candidate. The hole is only reachable through a path
    that SKIPS that test — which is why this ships with the unresolved-landing-date rule, where
    metas were 9 of the 96 wrong venues. Cross-referenced in the new bug
    (``report_bug.build_meta_bugs_note``) rather than silently dropped, for the same reason
    ``_split_by_application``'s bucket is, and because a new meta filed inside the 30-day window
    is the case this would otherwise get wrong in the other direction."""
    ours = [b for b in bugs or [] if "meta" not in (b.get("keywords") or [])]
    metas = [b for b in bugs or [] if "meta" in (b.get("keywords") or [])]
    return ours, metas


def _candidate_landed(dossier, channel):
    """When the suspected regressor landed, as a UTC datetime, or ``None``.

    Not read off the persisted candidate: ``Candidate.pushdate`` is ``null`` on every dossier
    in prod (nothing fills it once the seed's per-node map is gone) and ``Candidate.channel``
    is likewise always ``""`` — hence ``uuid_info``'s channel, the same one
    ``resolve_product_component`` is given.

    Free online, which is why this can sit on the filing path at all: the orchestrator already
    resolved this node's hg ``json-rev`` during the run (the backout gate and the git-commit
    link both go through it) and ``sigage`` caches per ``(node, channel)``, so this is a dict
    hit rather than hg's measured 8-13s.

    NOT best-effort any more. ``None`` now costs every open bug its venue
    (``_bug_for_this_regression``), so it is worth knowing how reachable ``None`` is. Replayed
    offline over the 52 candidate nodes of the 52 bugs filed since 2026-08-05, this function
    answered 52/52 (median 11.6 s cold). But the cache it rides on is a NEGATIVE cache —
    ``sigage.json_rev`` stores ``{}`` on failure (``_JSON_REV_CACHE[key] = out``, sigage.py:491)
    — so ONE hg 406 anywhere earlier in the run makes this return ``None`` in 0.00 s with hg
    healthy again. The exposure is "did any json-rev read for this node fail earlier in the
    run", not "did this read fail". Prod-time witness: the ``(gh)`` link comes from the SAME
    ``json_rev`` dict (``orchestrator._resolve_candidate_git_commit``), so a filed comment with
    an hg link and no ``[gh]`` is a run where it returned nothing. 5 of the 52 filings have no
    ``[gh]``; 4 are pre-git-migration nodes with no ``git_commit`` in hg at all (2020-01,
    2022-04, 2022-12, 2024-12), and the fifth — bug 2060924, node 74675cc139d9 — has
    ``git_commit=9d7faea5127c…`` today. Witnessed 1/48 = 2.1% (95% CI 0.4–10.9)."""
    node = ((dossier or {}).get("candidate") or {}).get("node")
    if not node:
        return None
    from crashclouseau import sigage

    try:
        return sigage.to_datetime(sigage.pushdate_for_node(node, channel))
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: landing date for %s unresolved: %s", node, exc)
        return None


_CLOSED_STATUSES = {"RESOLVED", "VERIFIED", "CLOSED"}


def _last_reopened(bug_id):
    """When *bug_id* was last REOPENED, or ``None`` if it never was (or we could not tell).

    A crash bug's creation time stops describing it the moment somebody reopens it: bug 1990812
    was filed in September, fixed in October and reopened in November because the crash came
    back, and it is the November date that says whether it is the venue for a November cause.
    BMO exposes this nowhere in a search — only in ``/rest/bug/<id>/history`` — so this is a
    second request, and it is only ever made for a bug the cheap creation-time test has already
    rejected (2 of the canary's first 20 filings saw ANY open bug at all).

    Matches on the status LEAVING a closed state rather than on the string ``REOPENED``: bugs
    are routinely reopened straight to NEW or ASSIGNED.

    Unauthenticated, like the search that produced ``bug_id``. Raises nothing — this is a rescue
    for a bug we have already decided against, so a failure simply leaves that decision standing
    rather than flipping it."""
    history = _bug_history(bug_id)
    if history is None:
        return None
    from crashclouseau import sigage

    last = None
    for entry in history:
        for change in entry.get("changes") or []:
            reopen = change.get("field_name") == "status" \
                and change.get("removed") in _CLOSED_STATUSES
            if not reopen:
                continue
            when = sigage.to_datetime(entry.get("when"))
            if when is not None and (last is None or when > last):
                last = when
    return last


def _bug_history(bug_id):
    """``/rest/bug/<id>/history`` as BMO returns it, or ``None`` when it could not be read.
    Shared by the two history rescues so each stays a one-line question."""
    try:
        r = net.get("{}/{}/history".format(_bz_rest(), bug_id), timeout=_HTTP_TIMEOUT)
        r.raise_for_status()
        return ((r.json() or {}).get("bugs") or [{}])[0].get("history") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: history lookup failed for bug %s: %s", bug_id, exc)
        return None


def _signature_attached(bug_id, signature):
    """When *signature* was last ADDED to *bug_id*'s ``cf_crash_signature`` after the bug already
    existed, or ``None`` if it was there from the start, never there, or we could not tell.

    THE SECOND HISTORY RESCUE, and the same argument as the reopen: a bug's creation time stops
    dating its relationship to a signature the moment somebody attaches that signature to it.
    Bug 1976766 was filed 2025-07-10 for ``WebGPUParent::MapCallback``; on 2026-09-07 11:39
    :teoxoy added ``[@ wgpu_bindings::server::wgpu_server_buffer_get_mapped_range]`` to it,
    three days AFTER the regressor that produced that signature landed — a human who had looked
    at the new crashes and filed them under the old bug. Two days later the age test rejected
    1976766 by fourteen months and we filed 2070711 past it. The signature was attached after
    the cause landed, so the bug is live for the cause, whatever year it was opened in.

    Read off ``cf_crash_signature`` changes whose ``added`` value carries an EXACT entry for the
    signature (any lambda spelling, ``_signature_field_entries``) and whose ``removed`` value
    does not — BMO records the whole old and new field, so that is "this change attached it",
    and a change that merely reshuffles a field already carrying it is not. Latest such change
    wins, as with reopens. Only ever asked about a bug the creation-time test has already
    rejected, and only from the filer (``_bug_for_this_regression`` needs the signature passed
    to ask it), so the extra request rides on the rare path. Raises nothing, for the same
    rescue-not-gate reason as ``_last_reopened``."""
    sig = (signature or "").strip()
    if not sig:
        return None
    history = _bug_history(bug_id)
    if history is None:
        return None
    from crashclouseau import sigage

    spellings = {s.lower() for s in utils.lambda_siblings(sig)}
    last = None
    for entry in history:
        for change in entry.get("changes") or []:
            if change.get("field_name") != "cf_crash_signature":
                continue
            added = {e.lower() for e in _signature_field_entries(change.get("added"))}
            removed = {e.lower() for e in _signature_field_entries(change.get("removed"))}
            if not (spellings & added) or (spellings & removed):
                continue
            when = sigage.to_datetime(entry.get("when"))
            if when is not None and (last is None or when > last):
                last = when
    return last


def _bug_for_this_regression(bugs, landed, max_age_days, candidate_bug=None, signature=None):
    """Which open bug this crash belongs in: ``(bug_id or None, ids that predate the cause)``.

    The oldest open bug for a signature is the canonical one only when it can be about the same
    crash, and it often cannot. ``nsAtom::IsStatic`` has had bug 1798397 open since 2022 — a
    bug whose own comments propose adding ``nsAtom`` to the irrelevant-signature list — while
    the regressor named for ``ddeac1a4-64d1-4413-b03b-f79540260809`` landed 1375 days later.
    Commenting there filed a fresh Nightly regression under four years of unrelated discussion,
    where nobody watching that bug had any reason to read it as new.

    THE TEST IS THE SAME ONE THE STALE-SIGNATURE GATE MAKES, against a different clock. A bug
    that already existed before the candidate landed describes crashes the candidate cannot
    have caused, so it is not this crash's venue. Signature reuse is exactly why: an old
    signature acquiring a new cause is a real and common thing, and the new cause deserves a
    bug someone will actually look at. ``max_age_days`` of slack keeps a bug filed at around
    the same time as the regressor — plausibly about it — as the venue.

    THE CLOCK IS THE LAST TIME A HUMAN TIED THIS SIGNATURE TO THE BUG, when that is later than
    the bug's creation. Three things record such a tie, and each is the reopen argument again on
    a different field: a REOPEN (below); a DUPLICATE on the signature resolved into this bug
    (``venue_since``, set by ``_duplicate_targets_for_signature``); and the signature being ADDED
    to the bug's ``cf_crash_signature`` (``_signature_attached``, asked when *signature* is
    given). Bug 2070711 is the case all three of the missing ones would have caught: our 2069647
    duped into 1976766 on 2026-09-07 and the signature attached there two minutes later, both
    after the regressor landed on 09-04, both invisible to a creation-time test that read
    1976766 as fourteen months too old and filed the same analysis a second time.

    TWO THINGS OUTRANK THE AGE TEST, and both were found by replaying it over every filing the
    canary had already made:

    * ``candidate_bug`` — the bug the suspected regressor was written FOR. If that bug is one of
      the open ones, it is the venue whatever the dates say: the crash is that work coming back.
      Crash b66819b5's candidate ``e6335c6fffd3`` is literally "Bug 1990812 - handle the case
      where switching the decoder state machine fails due to shutdown", and 1990812 was open.
    * a REOPEN after the candidate landed (``_last_reopened``). A bug's creation stops
      describing it once someone reopens it, and crash bugs get reopened all the time when a
      signature comes back. 1990812 again: filed September, fixed by the candidate in October,
      reopened that November. On creation time alone it missed the 30-day window by ONE day.

    Creation time is otherwise a deliberately CONSERVATIVE proxy for "crashes were already
    happening": a bug is always filed at or after the crash it reports, so it can only
    understate the gap, and understating it means commenting rather than filing.

    ONE-SIDED ON PURPOSE; THE TWO-SIDED VERSION IS MEASURED DEAD. A bug created long AFTER the
    candidate landed is accepted unconditionally, which reads like a hole. It is not reachable
    from the direction it looks reachable from — BMO cannot return a future ``creation_time`` —
    and the direction it really exercises is a candidate that landed long BEFORE the bug, which
    is the mechanism working. The one real venue acceptance that decides it is bug 1830323,
    ``Crash in [@ mozilla::EbmlComposer::WriteSimpleBlock]``, ASSIGNED, created 2023-04-27,
    where we commented on 2026-08-20 with candidate 7dfc286be921 ("Bug 1577198 - Don't write
    cluster sizes…") that landed 2021-02-11 — 805 days before the bug existed, same signature,
    still open and owned, and the right venue. Every bound tried (±30, ±90, ±180, ±365) eats it
    and files a duplicate of an assigned bug, and with n=1 there is no panel to fit one on.

    AN UNKNOWN LANDING DATE IS NOT A LICENCE TO COMMENT — the one unknown that does NOT fail
    toward commenting, and the change that stopped it. Replaying the chooser over the top 200
    Firefox-nightly signatures (SuperSearch facet 2026-08-07..08-21, 15131 crashes), 102 have at
    least one open same-application bug; with a two-day-old regressor it files new for 92 of
    them and comments on 10, and with the date withheld it comments on 102/102 and picks a
    DIFFERENT venue for 96/102 = 94.1% (95% CI 87.8–97.3) — median age 1022 days (p25 327, p75
    2500, max 6264), 74% older than a year, 48% older than three, 9% of them ``[meta]``. On the
    52 real filings that is 5 hg-blind comments instead of 1, and 4 of the 5 are wrong:
    2062219→1798397 (+1377 d, the nsAtom::IsStatic bug this docstring opens on), 2063003→1863599
    (+1005 d, a JS Engine bug that merely lists ``nsCharTraits<T>::copy``), 2063364→1874575
    (+836 d) and 2064274→1695119 (+1964 d). Failing CLOSED is wrong for the other 10/102 = 9.8%
    (CI 5.4–17.1) — 9.6x less often — and its wrong outcome is a duplicate that NAMES what it
    filed past (``report_bug.build_related_bugs_note``) instead of a needinfo'd analysis buried
    in a median-2.8-year-old stranger's bug.

    IT MUST NOT EAT the three legitimate comment venues, and it does not: all three resolve a
    landing date, so they never reach this branch — bug 1898399 (gap −9 d), 1999518 (−4 d) and
    1830323 (−805 d) get the same venue as before. Nor bug 1990812, which the ``candidate_bug``
    shortcut above answers before any date logic, with or without a date.

    The other unknowns still fail toward COMMENTING, because there a duplicate on BMO is the
    worse noise: a creation time BMO did not return or that will not parse keeps the bug, and so
    does an unreachable reopen history — that one is a rescue and not a gate, so a BMO blip
    leaves the age verdict standing rather than flipping it.

    Scan summary-only rows last, preserving input order within each group."""
    from crashclouseau import sigage

    bugs = sorted(bugs or [], key=lambda b: bool(b.get("summary_only")))
    ids = [b["id"] for b in bugs]
    if candidate_bug and candidate_bug in ids:
        return candidate_bug, []
    if landed is None:
        # No clock, no verdict. Returned as `predating` so the caller files a new bug that
        # cross-references these and says WHY (`report_bug.build_related_bugs_note`), rather
        # than skipping: a silent skip loses the analysis, and this is a hg blip, not evidence.
        return None, ids

    def within(clock):
        return (landed - clock).total_seconds() / 86400.0 <= max_age_days

    predating = []
    for bug in bugs:
        created = sigage.to_datetime(bug.get("creation_time"))
        if created is None:
            return bug["id"], []
        # A dup resolved into this bug dates the tie, not the bug's own filing.
        tied = sigage.to_datetime(bug.get("venue_since"))
        if within(max(created, tied) if tied is not None else created):
            return bug["id"], predating
        reopened = _last_reopened(bug["id"])
        if reopened is not None and within(reopened):
            return bug["id"], predating
        attached = _signature_attached(bug["id"], signature) if signature else None
        if attached is not None and within(attached):
            return bug["id"], predating
        predating.append(bug["id"])
    return None, predating


def _fixed_after_build_bug(signature, buildid, product, spellings=None):
    """Return the lowest bug ID resolved FIXED after the build, or ``None``.

    Checked before filing a new bug. Include signature/spelling matches and their duplicate
    chains' FIXED targets, excluding other applications. Targets need not carry the signature.
    Older resolutions do not suppress filing: a signature can be reused by a new defect.

    Resolution time is a proxy for fix landing time. Delayed closure can suppress a crash
    from a build that already contains the fix. Lookups are public and unauthenticated;
    lookup failures and invalid build dates do not suppress filing.
    """
    sig = (signature or "").strip()
    if not sig or buildid is None or buildid == "":
        return None
    from crashclouseau import sigage

    # ``uuid_info["buildid"]`` is a tz-aware datetime in prod (``UUID.get_bid_chan_by_uuid``
    # converts the column), a ``YYYYMMDDHHMMSS`` string everywhere a crash is described by hand.
    build_dt = sigage.to_datetime(buildid if isinstance(buildid, datetime) else str(buildid))
    if build_dt is None:
        return None
    for bug, resolved in _fixed_bugs_about(sig, product, spellings=spellings,
                                           follow_duplicates=True):
        if resolved is not None and resolved > build_dt:
            return bug["id"]
    return None


def _hidden_duplicate_bug(signature, product, spellings=None, max_age_days=None, now=None):
    """Find the newest recent same-application duplicate with an unreadable endpoint.

    Return ``{"via": source_id, "resolved": datetime}``, or ``None`` on no match or
    lookup failure. Ignore chains that exceed the hop limit.
    """
    sig = (signature or "").strip()
    if not sig or not max_age_days:
        return None
    from crashclouseau import sigage

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max_age_days)
    names = sorted(set(spellings or ()) | utils.lambda_siblings(sig))
    params = _signature_search_params(
        names, "id,summary,product,cf_crash_signature,dupe_of,cf_last_resolved",
        resolution="DUPLICATE")
    try:
        r = net.get(_bz_rest(), params=params, timeout=_HTTP_TIMEOUT)
        r.raise_for_status()
        dups = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: hidden-duplicate lookup failed for %r: %s", signature, exc)
        return None
    resolved_at = {}
    duplicates = []
    for d in _split_by_application(dups, product)[0]:
        if not d.get("id") or not d.get("dupe_of"):
            continue
        if not any(_row_is_about(d, name) for name in names):
            continue
        resolved = sigage.to_datetime(d.get("cf_last_resolved"))
        if resolved is None or not cutoff <= resolved <= now:
            continue
        resolved_at[d["id"]] = resolved
        duplicates.append(d)
    endpoints = _duplicate_endpoints(duplicates, include_missing=True)
    if endpoints is None:
        return None
    hidden = [source for row, source in endpoints if row is None]
    if not hidden:
        return None
    via = max(hidden, key=lambda source: (resolved_at[source], source))
    return {"via": via, "resolved": resolved_at[via]}


def _hidden_duplicate_result(hidden):
    """Build the filing decline without naming the unreadable bug."""
    via, resolved = hidden["via"], hidden["resolved"]
    return {
        "filed": False, "bug": via,
        "hidden_duplicate": {"via": via, "resolved": resolved.isoformat()},
        "skipped": ("bug {} on this signature was resolved on {} as a duplicate of a bug that "
                    "is not public; the crash is tracked there, and a new bug would duplicate it"
                    .format(via, resolved.strftime("%Y-%m-%d"))),
    }


_FIXED_BUGS_CACHE: dict = {}


class LookupFailed(RuntimeError):
    """A failed Bugzilla lookup in strict mode."""


def _fixed_bugs_about(signature, product, use_cache=False, major=None,
                      resolutions=("FIXED",), spellings=None, strict=False,
                      follow_duplicates=False):
    """Return ``[(bug_row, resolved_datetime), ...]``, sorted by bug ID.

    Match ``signature`` or ``spellings``, exclude other applications, and retain
    ``resolutions`` (FIXED by default). With ``follow_duplicates``, also include matching
    duplicate chains' targets with an allowed resolution and application. These targets
    need not carry the signature; ``via_duplicate`` records the source duplicate's ID.

    Lookups are public and unauthenticated. Request or JSON errors raise ``LookupFailed``
    in strict mode; otherwise the failed lookup contributes no rows. Caching is opt-in
    via ``use_cache=True``."""
    sig = (signature or "").strip()
    if not sig:
        return []
    from crashclouseau import sigage

    names = [sig] + sorted(s for s in set(spellings or ()) if s and s != sig)

    # Keep the suppression check live: a cached miss could allow a duplicate filing.
    # `_incomplete_fix_bug` opts into caching to reuse lookups across dossiers.
    key = (sig, product or "", major, tuple(resolutions), tuple(names[1:]), follow_duplicates)
    if use_cache and key in _FIXED_BUGS_CACHE:
        return _FIXED_BUGS_CACHE[key]

    fields = ("id,summary,status,resolution,product,component,"
              "cf_crash_signature,cf_last_resolved,creation_time,"
              "assigned_to,assigned_to_detail,dupe_of")
    if major:
        # The crash's own train's status flag (`cf_status_firefox155`): the one field that says
        # whether a FIXED bug's fix is on THIS train. See `_known_on_train_bug`.
        fields += ",{}".format(_train_flag_field(major))
    # Request both assignee fields for owner routing.
    params = _signature_search_params(names, fields)
    try:
        r = net.get(_bz_rest(), params=params, timeout=_HTTP_TIMEOUT)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: fixed-bug lookup failed for %r: %s", signature, exc)
        if strict:
            raise LookupFailed("fixed-bug lookup failed for {!r}: {}".format(signature, exc))
        return []
    ours, _theirs = _split_by_application(bugs, product)
    out = []
    wanted = {r.upper() for r in resolutions}
    duplicates = []
    for bug in sorted((b for b in ours if b.get("id")), key=lambda b: b["id"]):
        if not any(_row_is_about(bug, name) for name in names):
            continue
        resolution = (bug.get("resolution") or "").upper()
        if resolution in wanted:
            out.append((bug, sigage.to_datetime(bug.get("cf_last_resolved"))))
        elif follow_duplicates and resolution == "DUPLICATE" and bug.get("dupe_of"):
            duplicates.append(bug)
    if duplicates:
        endpoints = _duplicate_endpoints(duplicates)
        if endpoints is None:
            if strict:
                raise LookupFailed("duplicate lookup failed for {!r}".format(signature))
            endpoints = []
        seen = {bug["id"] for bug, _ in out}
        ends = _split_by_application([e for e, _src in endpoints], product)[0]
        kept = {e["id"] for e in ends}
        for end, source in endpoints:
            if end["id"] in kept and end["id"] not in seen and \
                    (end.get("resolution") or "").upper() in wanted:
                seen.add(end["id"])
                out.append((dict(end, via_duplicate=source),
                            sigage.to_datetime(end.get("cf_last_resolved"))))
        out.sort(key=lambda pair: pair[0]["id"])
    if use_cache:
        _FIXED_BUGS_CACHE[key] = out
    return out


def _duplicate_endpoints(duplicates, include_missing=False):
    """Return ``[(endpoint_row, source_duplicate_id), ...]`` or ``None`` on lookup failure.

    Stop after ``_DUP_CHAIN_MAX_HOPS`` links. With ``include_missing``, also return
    ``(None, source_id)`` for targets omitted from a successful lookup.
    """
    pending = {b["id"]: b["dupe_of"] for b in duplicates}
    out = []
    for _hop in range(_DUP_CHAIN_MAX_HOPS):
        if not pending:
            break
        rows = _bugs_by_id(sorted(set(pending.values())))
        if rows is None:
            return None
        by_id = {r["id"]: r for r in rows}
        following = {}
        for source, target in pending.items():
            row = by_id.get(target)
            if row is None:
                if include_missing:
                    out.append((None, source))
                continue
            if (row.get("resolution") or "").upper() == "DUPLICATE" and row.get("dupe_of"):
                following[source] = row["dupe_of"]
            else:
                out.append((row, source))
        pending = following
    return out


# The `cf_status_firefox<N>` values that say "this train has the bug and not the fix". `fixed`,
# `verified` and `unaffected` say the opposite; `---` says nothing.
_TRAIN_HAS_THE_BUG = frozenset({"affected", "wontfix", "fix-optional", "disabled"})


def _train_flag_field(major):
    return "cf_status_firefox{}".format(major)


def _upstream_clause(upstream):
    """Explain a skip caused by the upstream trend check."""
    if upstream is None:
        return "; its trend on the upstream channel could not be read"
    return "; it dropped on {} {} ({} in {} crash reports, against {} in {} on {})".format(
        upstream["channel"], upstream["major"], upstream["count"], upstream["total"],
        upstream["base_count"], upstream["base_total"], upstream["base_major"])


def _major_version(version):
    """``"155.0.1"`` -> ``155``; ``None`` when there is no leading number to read."""
    m = re.match(r"\s*(\d+)", str(version or ""))
    return int(m.group(1)) if m else None


def _known_on_train_bug(signature, product, major, spellings=None):
    """The RESOLVED bug that already tracks this signature ON THIS TRAIN, or ``None``:
    ``{"id", "field", "flag", "resolution"}``.

    In one line: somebody fixed (or declined to fix) this, the fix is NOT on the train this crash
    came from, and their bug says so in the crash's own status flag -- so this crash is that bug.

    THE GAP IT CLOSES. Bug 2070489 (2026-09-09): a release 155.0.1 crash on `AsyncShutdownTimeout
    | quit-application | newtabTrainhopAddon scheduleUpdateTrainhopAddonState shutting down`,
    filed as a NEW bug naming a regressor, while bug 2016440 -- the exact signature, RESOLVED
    FIXED on 09-01 with `cf_status_firefox155 = wontfix` and 156/157 = fixed -- sat there with
    Ryan's April comment "we're still seeing this spike every time a new trainhop addon ships".
    All three existing gates let it through, each by design: the venue lookup is open-only
    (``_open_bugs_for_signature``), ``_fixed_after_build_bug`` compares the RESOLUTION date
    (09-01) with the build date (09-03) and reads the fix as older than the build, and
    ``_incomplete_fix_bug`` asks whether the bug OWNS the signature (filed within a week of it),
    which a 206-day-later bug does not. None of them reads the per-train flag, which is the one
    field Mozilla maintains for exactly this question.

    A STATUS-FLAG RULE, NOT A THRESHOLD. The flag is set by the people who decided where the fix
    ships; `wontfix` on the crash's train means "known here, deliberately not fixed here", and
    `affected` means "known here, fix pending". Either way the crash belongs to that bug and a
    new bug is a duplicate. ``fixed``/``verified`` on this train is the incomplete-fix question
    (``_incomplete_fix_bug``) and ``---``/``unaffected``/absent says nothing, so both fall
    through to the ordinary rules.

    FIXED and WONTFIX resolutions only: an INVALID/WORKSFORME/INCOMPLETE bug's flags describe a
    bug nobody confirmed. Same application split and exact-signature re-check as its siblings.
    FAILS OPEN like ``_fixed_after_build_bug``, and for the same reason: the venue lookup
    already fails closed for the whole path."""
    sig = (signature or "").strip()
    if not sig or not major:
        return None
    field = _train_flag_field(major)
    for bug, _resolved in _fixed_bugs_about(sig, product, major=major,
                                            resolutions=("FIXED", "WONTFIX"),
                                            spellings=spellings):
        flag = str(bug.get(field) or "").strip().lower()
        if flag in _TRAIN_HAS_THE_BUG:
            return {"id": bug["id"], "field": field, "flag": flag,
                    "resolution": bug.get("resolution")}
    return None


# How far apart a signature's first appearance and its bug's filing may be and still count as
# THAT BUG'S OWN signature. Not a tuned number and not read off the motivating case: it is the
# same contemporaneity unit the stale-signature gate already uses for "did this land near when
# the signature appeared". The prod panel's firing case is 0 days and its nearest miss is 28.
_OWN_SIGNATURE_GRACE = timedelta(days=7)


def _incomplete_fix_bug(signature, buildid, product, channel, first_seen=None, strict=False):
    """The bug whose FIX IS ALREADY IN THIS BUILD and whose crash is still happening — the
    mirror of ``_fixed_after_build_bug`` across the same inequality. ``None``, or
    ``{"id", "resolved", "node", "pushdate", "component", "assigned_to", "predates_days"}``.

    In one line: somebody fixed this, the fix shipped, and it is still crashing — so there is
    something to investigate whether or not we can name a changeset.

    THREE CONDITIONS, and the third is what makes it a rule rather than a nuisance.

    1. A bug on this signature is RESOLVED FIXED and its resolution predates this build
       (``_fixed_bugs_about``).
    2. Its fix actually LANDED on this channel before this build, from our own pushlog
       (``models.Node.landing_for_bug``) — not inferred from ``cf_last_resolved``, which is the
       resolution clock. Requiring the node is why this can say "the fix is in this build"
       instead of "the bug was closed before it". It also bounds the rule to
       ``Node.clean``'s 30-day retention, so an older fix answers ``None``: a conservative miss,
       logged, never a false claim.
    3. THE BUG OWNS THE SIGNATURE: the bug was filed within ``_OWN_SIGNATURE_GRACE`` of the
       signature first appearing, so that bug exists BECAUSE this signature appeared, rather
       than being one of several defects that happen to share a generic frame.

       SYMMETRIC, and the second direction is not hypothetical. A signature predating its bug
       is the reuse case below. A BUG predating its SIGNATURE by years is a triager adding a
       new signature to an old bug — the same "these crash alike" judgement, and just as far
       from "this bug is why that signature exists". One condition covers both.

    Condition 3 is the whole rule, and dropping it is measurably wrong rather than merely
    noisy. Over 21 days of prod, 26 (signature, FIXED bug) pairs pass conditions 1-2 across 22
    signatures — about 1.2 a day. The counter-example that decides it is ``nsAtom::IsStatic``
    (bug 2062219, fixed 2026-08-12): still crashing on post-fix builds, and the fix plainly
    WORKED — 50 reports / 8 installations per build before, 1-2 / 1-2 after. Filing that is
    filing a bug about a fixed crash. Its signature predates its bug by 3,073 days, so
    condition 3 drops it. The rest of what condition 3 drops is the same shape:
    ``mozilla::ipc::FatalError | IProtocol`` (1,030 d, 4-6 bugs), ``<unknown in ntdll.pdb>``
    (5 bugs across 3 products), ``nsHttpChannel::OnStartRequest`` (26 bugs across 5 products).

    It is also exactly the population ``_fixed_after_build_bug``'s docstring already warns must
    not be eaten — "a post-fix crash on a REUSED signature": our 2064066 carries bug 2054485
    FIXED 22.4 days BEFORE its build, plus 2048851 at -43.9 d, 1823765 at -1238 d and 1809003 at
    -1310 d; 2063234 carries 1897201 at -808 d; 2060924 carries 1983101 at -334.7 d. All six
    fail condition 3, so this gate cannot resurrect what that one is careful to allow through.

    NO DAY COUNT WAS FITTED. The 12 pairs in that panel with a measurable first-seen predate
    their bug by 0, 28, 162, 190, 1030, 1054, 1055, 1069, 3073, 4599, 4892 and 4906 days, so
    condition 3 is deciding the SIGN of a gap with a 28-day nearest miss, not a threshold read
    off the one case that motivated it (``libc.so.6 | cuEGLApiInit`` / bug 2063678, gap 0 — the
    bug was filed the day the signature first appeared).

    ``first_seen`` is a buildid or datetime the caller already has (the dossier records both
    signature clocks); looked up only when absent. An UNKNOWN first-seen answers ``None`` —
    ``SignatureFirstDate``'s cron has not minted a row for the newest signatures, which is this
    rule's own target class, so a missing clock must never read as "brand new".

    Returns ``None`` when no qualifying fix is found. With ``strict=True``, Bugzilla
    lookup failures raise ``LookupFailed``."""
    sig = (signature or "").strip()
    if not sig or buildid is None or buildid == "":
        return None
    from crashclouseau import sigage

    build_dt = sigage.to_datetime(buildid if isinstance(buildid, datetime) else str(buildid))
    if build_dt is None:
        return None
    seen_dt = sigage.to_datetime(first_seen) if first_seen else None
    if seen_dt is None:
        return None

    for bug, resolved in _fixed_bugs_about(sig, product, use_cache=True, strict=strict):
        if resolved is None or resolved >= build_dt:
            continue
        filed = sigage.to_datetime(bug.get("creation_time"))
        if filed is None or abs(filed - seen_dt) > _OWN_SIGNATURE_GRACE:
            continue                      # not contemporaneous: not this bug's own signature
        landing = models.Node.landing_for_bug(bug["id"], channel)
        if not landing or landing["pushdate"] >= build_dt:
            logger.info("autofile: bug %s fixed %s owns %r but no landing of it is in our "
                        "pushlog before build %s — not claiming the fix is in this build",
                        bug["id"], (bug.get("cf_last_resolved") or "")[:10], sig, build_dt)
            continue
        return {
            "id": bug["id"],
            "resolved": bug.get("cf_last_resolved"),
            "node": landing["node"],
            "pushdate": landing["pushdate"],
            "component": bug.get("component"),
            "product": bug.get("product"),
            "assigned_to": ((bug.get("assigned_to_detail") or {}).get("email") or ""),
            "predates_days": max(0, (filed - seen_dt).days),
        }
    return None


def _execute(action, token):
    atype = action.get("type")
    params = action.get("params") or {}
    bug_id = params.get("bug_id")
    if not bug_id:
        raise ValueError("action missing bug_id")
    if atype == "bugzilla.add_comment":
        return _post_comment(
            bug_id, params.get("text", ""), params.get("is_private", False), token
        )
    if atype == "bugzilla.update_bug":
        return _put_bug(bug_id, params.get("changes") or {}, token)
    raise ValueError("unsupported action type: {}".format(atype))


_BARE_ADDR = re.compile(r"^@?0x[0-9a-fA-F]+$")


def _is_unsymbolicated(signature):
    """True when NO component of the signature names code: every part is a bare address, a
    module name, a generic crash word or an OS lock/heap primitive (``sigfamily.
    is_unsymbolicated``).

    Bare addresses alone were the rule until 2026-09-19, and it let three module-only names
    file: ``libxul.so (deleted) | ... | libnspr4.so (deleted)`` (2069648, a DUP of our own
    2065373 -- :jld, "Duplicate of 2065373, but with missing symbols"), ``xul.dll |
    _PR_MD_UNLOCK | PR_Unlock | xul.dll`` (2061962, a DUP of our own 2061960) and
    ``libvulkan_radeon.so``. Such a name cannot be searched, blamed or deduplicated; the
    symbolicated sibling files. A partly-symbolicated signature still files: ``OOM | unknown |
    memcpy_repmovs_Intel | mozilla::dom::RTCEncodedFrameBase::...`` is perfectly actionable,
    and a prefix-listed frame standing alone (``mozilla::detail::MutexImpl::mutexLock``) is
    still a symbol."""
    from crashclouseau import sigfamily

    parts = [p.strip() for p in (signature or "").split("|") if p.strip()]
    if parts and all(_BARE_ADDR.match(p) for p in parts):
        return True
    return sigfamily.is_unsymbolicated(signature)


def _signature_family(dossier):
    """The crash's other names, as the run RECORDED them: the persisted corroborations first
    (`sigfamily.family_from_corroborations`), else the seed the dossier carries. Never a fresh
    lookup from the filer: a run that recorded no lookup is a run made before the instrument
    existed or with it switched off, and the filer must not spend Socorro requests -- or reach
    the network from a test -- to second-guess it. ``{}`` when there is nothing."""
    from crashclouseau import sigfamily

    d = dossier or {}
    fam = sigfamily.family_from_corroborations(d.get("corroborations"))
    if fam is None and (d.get("crash") or {}).get("signature_family_lookup"):
        fam = sigfamily.family_from_seed(d.get("crash"))
    return fam or {}


def _family_spellings(signature, family):
    """Every name the crash goes by, this signature's own spellings first -- what the FIXED and
    known-on-train lookups are asked with."""
    from crashclouseau import sigfamily

    out = sorted(utils.lambda_siblings((signature or "").strip()))
    for name in sigfamily.spellings(family, signature):
        for spelling in sorted(utils.lambda_siblings(name)):
            if spelling not in out:
                out.append(spelling)
    return out


def _signature_field(bug_id, timeout=_HTTP_TIMEOUT, token=None):
    """Read ``cf_crash_signature`` with an optional token; return ``None`` on failure."""
    try:
        r = net.get(_bz_rest(), params={"id": str(bug_id),
                                        "include_fields": "id,cf_crash_signature"},
                    timeout=timeout, headers=_auth(token))
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: cf_crash_signature read failed for bug %s: %s", bug_id, exc)
        return None
    row = next((b for b in bugs if b.get("id") == bug_id), None)
    return None if row is None else (row.get("cf_crash_signature") or "")


def _attach_signature(bug_id, signature, token, comment=None, read_token=None):
    """Append a signature and optional comment in one PUT.
    Return ``attached``, ``already`` (including lambda variants), or ``failed``.
    Reads are anonymous unless ``read_token`` is supplied. An existing signature
    suppresses the comment.
    """
    sig = (signature or "").strip()
    if not sig or not bug_id:
        return "failed"
    current = _signature_field(bug_id, token=read_token)
    if current is None:
        return "failed"
    present = {e.lower() for e in _signature_field_entries(current)}
    if present & {s.lower() for s in utils.lambda_siblings(sig)}:
        return "already"
    entry = "[@ {}]".format(sig)
    new = (current.rstrip() + "\n" + entry) if current.strip() else entry
    changes = {"cf_crash_signature": new}
    if comment:
        changes["comment"] = {"body": comment}
    try:
        _put_bug(bug_id, changes, token)
    except Exception as exc:
        logger.warning("autofile: could not attach %r to bug %s: %s", sig, bug_id, exc)
        return "failed"
    return "attached"


def _venue_via_signature_note(signature, venue, family):
    """Explain an alternate-name match and its attachment policy; otherwise return ``""``."""
    from crashclouseau import sigage, sigfamily

    via = (venue or {}).get("via_signature")
    if not via:
        return ""
    fam = family or {}
    change = ""
    for p in fam.get("predecessors") or []:
        if p.get("signature") == via and p.get("change"):
            change = p["change"]
    if not change:
        change = sigfamily.describe_change(signature, via)
    build = fam.get("s_first_build")
    if not _attaches_signature(venue, signature):
        what = ("first internal frame" if venue.get("carries_frame")
                or venue.get("via_relation") == "outline" else "other name")
        return ("_Posted here because this crash's {} `{}` is on this bug. Its signature `{}` "
                "is an R8 outline frame shared by unrelated crashes, so it was not added to "
                "this bug._".format(what, via, signature))
    if (venue or {}).get("via_relation") == "truncation":
        return ("_This bug carries the shorter signature `[@ {}]` and names `{}` from this "
                "crash's signature `{}`._".format(via, venue.get("via_frame") or via, signature))
    if (venue or {}).get("via_relation") == "handoff":
        since = (" since build {} ({})".format(build, sigage.buildid_day(build)) if build else "")
        return ("_Posted here because this crash reports under the signature `{}`{}: {}. This "
                "bug carried the earlier name `{}`; `[@ {}]` has been added to its crash "
                "signatures._".format(signature, since, change, via, signature))
    return ("_Posted here because `{}` is another spelling of this bug's signature `{}` ({}); "
            "`[@ {}]` has been added to its crash signatures._".format(
                signature, via, change, signature))


def _needinfo_changes(email):
    """The PUT body that ADDS a needinfo flag to an existing bug.

    ``new`` is the whole point, and it cost a bug. A flag change identified only by ``name``
    is an UPDATE: BMO looks for a flag of that type already on the bug and rewrites it, so
    ``{"name": "needinfo", "requestee": <us>}`` silently reassigns somebody else's pending
    question instead of asking our own. On bug 2068006 (2026-09-01) release-mgmt-account-bot
    needinfo'd jjalkanen at 09:43 to review the regressor and set severity; our comment's PUT
    at 10:27 moved that flag to jstutte, who cleared it 50 minutes later — the release ask was
    gone, and nothing in our result dict knew it had ever existed. ``new: true`` makes it an
    addition, which is what we always meant.

    Not used on the create path: a bug that does not exist yet has no flag to collide with,
    and create validates its ``flags`` differently."""
    return {"flags": [{"name": "needinfo", "status": "?", "requestee": email, "new": True}]}


def _regression_ids(regressor, timeout=_HTTP_TIMEOUT):
    """Read regression IDs; return ``[]`` for an absent bug, ``None`` on request failure."""
    try:
        r = net.get(_bz_rest(), params={"id": str(regressor), "include_fields": "id,regressions"},
                    timeout=timeout)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: regressions read failed for bug %s: %s", regressor, exc)
        return None
    row = next((b for b in bugs if str(b.get("id")) == str(regressor)), None)
    return [int(b) for b in (row or {}).get("regressions") or []]


def _crash_bug_rows(ids, timeout=_HTTP_TIMEOUT, token=None, extra_fields=""):
    """Read candidate fields with an optional token; return ``None`` on failure.

    *extra_fields* adds fields such as ``description`` (comment 0)."""
    if not ids:
        return []
    params = {
        "id": ",".join(str(i) for i in ids),
        "include_fields": "id,summary,status,resolution,dupe_of,creation_time,product,keywords,"
                          "cf_crash_signature,cf_last_resolved" + (
                              "," + extra_fields if extra_fields else ""),
    }
    try:
        r = net.get(_bz_rest(), params=params, timeout=timeout, headers=_auth(token))
        r.raise_for_status()
        return (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: bug lookup failed for %s: %s", ids, exc)
        return None


def _auth(token):
    return {"X-Bugzilla-API-Key": token} if token else None


def _is_automation(email):
    email = (email or "").lower()
    return "bot@" in email or email.endswith(".tld")


def _bug_comments(bug_id, timeout=_HTTP_TIMEOUT, token=None):
    """Read ``(first text, later comments)`` with an optional token.
    Later comments have ``author`` and ``text`` keys; omit automation accounts.
    Return ``None`` on failure or ``("", [])`` when comment data is missing.
    """
    try:
        r = net.get("{}/{}/comment".format(_bz_rest(), bug_id), timeout=timeout,
                    headers=_auth(token))
        r.raise_for_status()
        comments = (((r.json() or {}).get("bugs") or {}).get(str(bug_id)) or {}).get("comments")
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: comment read failed for bug %s: %s", bug_id, exc)
        return None
    comments = comments or []
    first = (comments[0].get("text") or "") if comments else ""
    later = [{"author": c.get("creator") or "", "text": c.get("text") or ""}
             for c in comments[1:] if not _is_automation(c.get("creator"))]
    return first, later


def _filing_analysis(filing, public=False):
    """Load dossier or spike prompt fields; return ``{}`` if unavailable or
    withheld for a public comparison.
    """
    from crashclouseau import report_bug
    from crashclouseau.agent import same_defect
    spike = filing.get("escalation")
    try:
        if spike:
            esc = models.SpikeEscalation.get(spike)
            payload = (esc.payload if esc is not None else None) or {}
            findings = payload.get("findings") or {}
            withheld = not disclosure.public_findings(payload.get("filing"))
        else:
            d = models.Dossier.get_by_uuid(filing["uuid"])
            payload = (d.payload if d is not None else None) or {}
            dossier = payload.get("dossier") or {}
            withheld = disclosure.withheld_filing(payload.get("filed_bug"))
        if public and withheld:
            return {}
        stack, _info = models.CrashStack.get_by_uuid(filing["uuid"])
    except Exception:
        logger.warning("autofile: cannot read the analysis of %s", filing.get("uuid"),
                       exc_info=True)
        return {}
    if not (findings.get("summary") if spike else dossier.get("verdict")):
        return {}
    details = report_bug.fetch_crash_reason(filing["uuid"])
    frames = (stack or {}).get("frames")
    if spike:
        crash = same_defect.crash_from_spike(filing.get("signature"), findings, frames, details)
    else:
        crash = same_defect.crash_from_dossier(filing.get("signature"), dossier, frames,
                                               details.get("ipc_fatal_error_msg"))
    return {k: crash[k] for k in ("title", "mechanism", "data_flow", "crash_reason",
                                  "ipc_fatal_error_msg", "frames")}


def _own_filing_records():
    """Return our successful dossier and spike filings, or ``None`` on query failure."""
    dossiers = models.Dossier.filing_records()
    spikes = models.SpikeEscalation.filing_records()
    return None if dossiers is None or spikes is None else dossiers + spikes


def _own_filings_sharing_frames(frames, cfg, filings):
    """Rank recent filings by shared top frames.

    Return ``(score, function names, filing)`` tuples, best first, or ``None``
    on query failure. Frame rarity uses all *filings*, not just recent ones.
    """
    from crashclouseau import sigage
    from crashclouseau.agent import same_defect

    depth = cfg["stack_depth"]
    keys = same_defect.frame_keys(frames, depth)
    if not keys:
        return []
    stacks = models.CrashStack.top_frames([f["uuid"] for f in filings], depth)
    if stacks is None:
        return None
    since = datetime.now(timezone.utc) - timedelta(days=cfg["lookback_days"])
    corpus, recent, seen = [], [], set()
    for f in filings:
        f = dict(f, keys=same_defect.frame_keys(stacks.get(f["uuid"]), depth),
                 at=sigage.to_datetime(f["at"]))
        if not f["keys"]:
            continue
        # Count each crash once for frame rarity.
        if f["uuid"] not in seen:
            seen.add(f["uuid"])
            corpus.append(f)
        if f["at"] is not None and f["at"] >= since:
            recent.append(f)
    # Break score ties by recency.
    recent.sort(key=lambda f: f["at"], reverse=True)
    return [(score, [k[1] for k in shared], f)
            for score, shared, f in same_defect.rank_by_shared_frames(keys, corpus, recent)]


def _same_defect_candidates(regressor, signature, product, max_bugs, buildid=None, token=None,
                            frames=None, cfg=None):
    """Select regressor bugs by recency, then our filings by shared-frame score.

    Follow one duplicate hop. Keep same-application, non-meta crash bugs that are
    unresolved or were FIXED after *buildid*; this does not check fix landings.
    Exclude bugs carrying *signature* or with prior filings for it.
    Return up to *max_bugs* with analysis or description, comments and selection
    reasons; return ``None`` on lookup failure.
    """
    filings, listed = {}, []
    if not (regressor or (frames and cfg)):
        return []
    records = _own_filing_records()
    if records is None:
        return None
    spellings = {s.lower() for s in utils.lambda_siblings(signature)}
    family = utils.lambda_family(signature).lower()
    # Prior filings for this signature; exclude them below if it is now absent.
    removed = {f["bug"] for f in records
               if utils.lambda_family(f["signature"] or "").lower() == family}
    if regressor:
        ours = models.Dossier.filings_for_regressor(regressor)
        listed = _regression_ids(regressor)
        if ours is None or listed is None:
            return None
        for f in ours:
            filings.setdefault(f["bug"], f)
    attributed = set(filings) | set(listed)
    shared = {}
    if frames and cfg:
        ranked = _own_filings_sharing_frames(frames, cfg, records)
        if ranked is None:
            return None
        for _score, names, f in ranked:
            if f["bug"] not in shared:
                shared[f["bug"]] = names
                filings.setdefault(f["bug"], f)
    rows = _crash_bug_rows(sorted(set(filings) | set(listed)))
    if rows is None:
        return None
    # Retry our missing filings with the token to include restricted bugs.
    hidden = sorted(set(filings) - {b["id"] for b in rows}) if token else []
    if hidden:
        own = _crash_bug_rows(hidden, token=token)
        if own is None:
            return None
        rows += own
    known = {b["id"] for b in rows}
    targets = sorted({b["dupe_of"] for b in rows
                      if b.get("resolution") == "DUPLICATE" and b.get("dupe_of")} - known)
    extra = _crash_bug_rows(targets)
    if extra is None:
        return None
    by_id = {b["id"]: b for b in rows + extra}
    from crashclouseau import sigage

    build_dt = sigage.to_datetime(buildid if isinstance(buildid, datetime) else str(buildid or ""))
    picked, sources = {}, {}
    for b in rows:
        source = b["id"]
        if b.get("resolution") == "DUPLICATE":
            b = by_id.get(b.get("dupe_of"))
            if b is None:
                continue
        sigs = {s.lower() for s in _signature_field_entries(b.get("cf_crash_signature"))}
        if b["id"] in removed and not spellings & sigs:
            logger.info("autofile: bug %s no longer carries %r, which we wrote on it for; "
                        "not a same-defect candidate", b["id"], signature)
            continue
        resolved = sigage.to_datetime(b.get("cf_last_resolved"))
        if b.get("resolution") == "FIXED":
            usable = bool(build_dt and resolved and resolved > build_dt)
        else:
            usable = not b.get("resolution")
        if usable and "meta" not in (b.get("keywords") or []) and sigs and not spellings & sigs:
            picked[b["id"]] = b
            sources.setdefault(b["id"], []).append(source)
    kept = _split_by_application(list(picked.values()), product)[0]
    kept.sort(key=lambda b: b.get("creation_time") or "", reverse=True)
    rank = {bug: i for i, bug in enumerate(shared)}
    regressed = {b["id"] for b in kept if attributed & set(sources[b["id"]])}
    by_stack = sorted((b for b in kept if b["id"] not in regressed),
                      key=lambda b: min(rank.get(s, len(rank)) for s in sources[b["id"]]))
    out = []
    for b in ([b for b in kept if b["id"] in regressed] + by_stack)[:max_bugs]:
        entry = {"bug": b["id"], "summary": b.get("summary") or "",
                 "status": "RESOLVED FIXED" if b.get("resolution") else (b.get("status") or ""),
                 "signatures": _signature_field_entries(b.get("cf_crash_signature"))}
        if b["id"] in regressed:
            entry["by_regressor"] = True
        names = next((shared[s] for s in sources[b["id"]] if s in shared), None)
        if names:
            entry["shared_frames"] = names
        analysis = (_filing_analysis(filings[b["id"]], public=b["id"] not in hidden)
                    if b["id"] in filings else {})
        comments = _bug_comments(b["id"], token=token if b["id"] in hidden else None)
        if comments is None:
            return None
        first, entry["comments"] = comments
        if analysis:
            entry.update(analysis)
        else:
            entry["description"] = first
        if b["id"] in hidden:
            entry["restricted"] = True
        out.append(entry)
    return out


_CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}


def _dossier_crash(uuid, signature, dossier, stack):
    """Build same-defect prompt fields from a dossier and the crash's IPC error."""
    from crashclouseau import report_bug
    from crashclouseau.agent import same_defect

    return same_defect.crash_from_dossier(
        signature, dossier, (stack or {}).get("frames"),
        report_bug.fetch_crash_reason(uuid).get("ipc_fatal_error_msg"))


def _same_defect_bug(uuid, uuid_info, stack, dossier, signature, cfg, token=None):
    """Run ``_match_same_defect`` for a crash with a dossier."""
    candidate = (dossier or {}).get("candidate") or {}
    frames = (stack or {}).get("frames") or ((dossier or {}).get("crash") or {}).get("frames")
    return _match_same_defect(signature, frames, candidate, uuid_info, cfg,
                              lambda: _dossier_crash(uuid, signature, dossier, stack),
                              token=token)


def _match_same_defect(signature, frames, regressor, info, cfg, describe, token=None, bugs=None):
    """Compare public and restricted candidates separately.

    *describe()* supplies prompt fields; *bugs* replaces the candidate lookup.
    Return ``(bug or None, check record or None)``.
    """
    import asyncio
    from crashclouseau.agent import same_defect

    reg = (regressor or {}).get("bug") or None
    if bugs is None:
        bugs = _same_defect_candidates(reg, signature, info.get("product"), cfg["max_bugs"],
                                       buildid=info.get("buildid"), token=token, frames=frames,
                                       cfg=cfg)
    if bugs is None:
        return None, {"regressor": reg, "error": "bug lookup failed"}
    if not bugs:
        return None, None
    public = [b for b in bugs if not b.get("restricted")]
    hidden = [b for b in bugs if b.get("restricted")]
    crash = describe()
    floor = _CONFIDENCE_RANK.get(cfg["min_confidence"], 2)

    def compare(group):
        try:
            return asyncio.run(same_defect.run_same_defect(
                crash, {"bug": reg, "node": regressor.get("node")} if reg else None, group,
                channel=info.get("channel") or "nightly",
                build_rev=info.get("node") or "", product=info.get("product")))
        except Exception:
            logger.warning("autofile: same-defect check raised for %r", signature, exc_info=True)
            return None

    def accepted(answer):
        return answer.bug is not None and _CONFIDENCE_RANK.get(answer.confidence, 0) >= floor

    def listed(group):
        out = {"regressor": reg, "bugs": [b["bug"] for b in group]}
        by_stack = [b["bug"] for b in group
                    if not (b.get("by_regressor") or b.get("by_tracker"))]
        if by_stack:
            out["by_stack"] = by_stack
        by_tracker = [b["bug"] for b in group if b.get("by_tracker")]
        if by_tracker:
            out["by_tracker"] = by_tracker
        return out

    check = None
    if public:
        check = listed(public)
        answer = compare(public)
        if answer is None:
            check["error"] = "no usable answer"
        else:
            check.update(answer.model_dump())
            if accepted(answer):
                return answer.bug, check
    # Discard unmatched restricted reasoning.
    if hidden:
        answer = compare(hidden)
        if answer is not None and accepted(answer):
            return answer.bug, dict(answer.model_dump(), restricted=True, **listed(hidden))
        logger.info("autofile: no same-defect match among restricted bugs %s for %r",
                    [b["bug"] for b in hidden], signature)
    return None, check


_TRACKER_LOOKUP_FAILED = "tracker dependency lookup failed"


def _tracker_dependencies(meta_ids, timeout=_HTTP_TIMEOUT):
    """Map each bug blocking *meta_ids* to the first tracker it blocks; ``None`` on failure."""
    params = {"id": ",".join(str(i) for i in meta_ids), "include_fields": "id,depends_on"}
    try:
        r = net.get(_bz_rest(), params=params, timeout=timeout)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: dependency lookup failed for %s: %s", meta_ids, exc)
        return None
    out = {}
    for meta in sorted(bugs, key=lambda b: meta_ids.index(b["id"]) if b["id"] in meta_ids
                       else len(meta_ids)):
        for dep in meta.get("depends_on") or []:
            out.setdefault(dep, meta["id"])
    return out


_ROWS_PER_READ = 200


def _rows_with_description(ids):
    """Read candidate fields and comment 0 in batches; return ``None`` on failure."""
    out = []
    for i in range(0, len(ids), _ROWS_PER_READ):
        rows = _crash_bug_rows(ids[i:i + _ROWS_PER_READ], extra_fields="description")
        if rows is None:
            return None
        out += rows
    return out


def _bucket_candidates(meta_ids, product, buildid):
    """Read public dependency candidates and comment 0, newest first.

    Follow one duplicate hop; exclude meta and other-application bugs. Keep unresolved bugs
    or bugs resolved FIXED after *buildid*. Return ``None`` on lookup failure.
    """
    from crashclouseau import sigage

    trackers = _tracker_dependencies(meta_ids)
    if trackers is None:
        return None
    rows = _rows_with_description(sorted(trackers))
    if rows is None:
        return None
    known = {b["id"] for b in rows}
    targets = sorted({b["dupe_of"] for b in rows
                      if b.get("resolution") == "DUPLICATE" and b.get("dupe_of")} - known)
    extra = _rows_with_description(targets)
    if extra is None:
        return None
    by_id = {b["id"]: b for b in rows + extra}
    build_dt = sigage.to_datetime(buildid if isinstance(buildid, datetime) else str(buildid or ""))
    picked = {}
    for b in rows:
        tracker = trackers.get(b["id"])
        if b.get("resolution") == "DUPLICATE":
            b = by_id.get(b.get("dupe_of"))
            if b is None:
                continue
        resolved = sigage.to_datetime(b.get("cf_last_resolved"))
        if b.get("resolution") == "FIXED":
            usable = bool(build_dt and resolved and resolved > build_dt)
        else:
            usable = not b.get("resolution")
        if usable and "meta" not in (b.get("keywords") or []):
            picked.setdefault(b["id"], (b, trackers.get(b["id"], tracker)))
    kept = _split_by_application([b for b, _ in picked.values()], product)[0]
    kept.sort(key=lambda b: b.get("creation_time") or "", reverse=True)
    return [{"bug": b["id"], "summary": b.get("summary") or "",
             "status": "RESOLVED FIXED" if b.get("resolution") else (b.get("status") or ""),
             "signatures": _signature_field_entries(b.get("cf_crash_signature")),
             "by_tracker": picked[b["id"]][1], "description": b.get("description") or ""}
            for b in kept]


def _later_comments(ids, timeout=_HTTP_TIMEOUT):
    """Read ``{bug: later comments}`` anonymously in one request; ``None`` on failure.

    Skip comment 0 and authors matching ``_is_automation``."""
    if not ids:
        return {}
    params = {"ids": [str(i) for i in ids[1:]], "include_fields": "creator,text"}
    try:
        r = net.get("{}/{}/comment".format(_bz_rest(), ids[0]), params=params, timeout=timeout)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or {}
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: comment read failed for bugs %s: %s", ids, exc)
        return None
    return {int(bug): [{"author": c.get("creator") or "", "text": c.get("text") or ""}
                       for c in ((data or {}).get("comments") or [])[1:]
                       if not _is_automation(c.get("creator"))]
            for bug, data in bugs.items()}


_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{5,}")
_CODE_RE = re.compile(r"`([^`]+)`")


def _squashed(text):
    """Match identifiers across spaces and punctuation, preserving underscores."""
    return re.sub(r"[^a-z0-9_]", "", (text or "").lower())


def _stem(path):
    """Return the basename before its first dot."""
    return os.path.basename(str(path or "")).split(".")[0]


def _bucket_terms(crash, work):
    """Extract identifiers from stacks, files and code spans, excluding wait target/name terms."""
    parts = []
    for key in ("title", "mechanism", "data_flow"):
        parts += _CODE_RE.findall(crash.get(key) or "")
    frames = (crash.get("awaited") or {}).get("frames") or crash.get("frames") or []
    for f in frames:
        parts += [f.get("function") or "", _stem(f.get("module")), _stem(f.get("filename"))]
    parts += [_stem(p) for p in (work or {}).get("files") or []]
    wait = " ".join(str((work or {}).get(key) or "") for key in ("target", "name"))
    common = {t.lower() for t in _TERM_RE.findall(wait)}
    return {t.lower() for t in _TERM_RE.findall(" ".join(parts))} - common


def _rank_bucket_candidates(terms, bugs):
    """Rank by rare terms in summaries, then comment 0; preserve ties.

    Ignore terms found in more than half the summaries or descriptions, respectively."""
    import math

    def scores(texts):
        hits = [{t for t in terms if t in text} for text in texts]
        df = {t: sum(t in h for h in hits) for t in terms}
        n = len(texts)
        return [sum(math.log((n + 1) / df[t]) for t in h if 2 * df[t] <= n) for h in hits]

    summary = scores([_squashed(b.get("summary")) for b in bugs])
    body = scores([_squashed(b.get("description")) for b in bugs])
    return [bugs[i] for i in sorted(range(len(bugs)), key=lambda i: (-summary[i], -body[i]))]


def _awaited_thread(work):
    """Select busy-thread, exited-thread or main-thread frames from ``hang.awaited_summary``."""
    for key in ("thread", "exited_thread", "main"):
        thread = (work or {}).get(key) or {}
        if thread.get("frames"):
            return {"name": thread.get("name") or "", "frames": thread["frames"]}
    return None


def _bucket_bug(signature, frames, meta_bugs, work, title, info, cfg, describe):
    """Compare this bucket with the trackers' dependency candidates.

    Return ``(bug or None, check or None)``. Matches record ``tracker`` in the check;
    failed dependency or comment reads set its ``error`` to ``_TRACKER_LOOKUP_FAILED``."""
    bugs = _bucket_candidates([b["id"] for b in meta_bugs], info.get("product"),
                              info.get("buildid"))
    if bugs is None:
        return None, {"regressor": None, "error": _TRACKER_LOOKUP_FAILED}
    if not bugs:
        return None, None
    crash = dict(describe(), title=title)
    awaited = _awaited_thread(work)
    if awaited:
        crash["awaited"] = awaited
    bugs = _rank_bucket_candidates(_bucket_terms(crash, work), bugs)[:cfg["max_bugs"]]
    later = _later_comments([b["bug"] for b in bugs])
    if later is None:
        return None, {"regressor": None, "error": _TRACKER_LOOKUP_FAILED}
    bugs = [dict(b, comments=later.get(b["bug"], [])) for b in bugs]
    bug, check = _match_same_defect(signature, frames, None, info, cfg, lambda: crash, bugs=bugs)
    if bug is not None:
        check["tracker"] = next(b["by_tracker"] for b in bugs if b["bug"] == bug)
    return bug, check


def _tracked_clause(bug, check):
    return "bug {} already tracks this cause of [meta] bug {}".format(bug, check.get("tracker"))


def _same_defect_clause(bug, check):
    if check.get("regressor") and bug not in (check.get("by_stack") or []):
        return "bug {} is the same defect, with the same regressor (bug {})".format(
            bug, check["regressor"])
    return "bug {} is the same defect".format(bug)


def _add_to_same_defect_bug(bug, signature, check, mode, token, why=None):
    """Add the signature without a comment in comment mode; otherwise decline.

    Return filing fields, including ``error`` on write failure. Restricted matches
    use authenticated reads and set ``findings_withheld``. *why* overrides the skip suffix.
    """
    restricted = bool(check.get("restricted"))
    out = {"filed": False, "bug": bug, "same_defect": check}
    if restricted:
        out["findings_withheld"] = True
    if mode != "comment":
        return dict(out, skipped=_same_defect_clause(bug, check) + (
            why or "; this channel does not write on existing bugs"))
    attached = _attach_signature(bug, signature, token, read_token=token if restricted else None)
    if attached == "already":
        return dict(out, skipped="bug {} already carries this signature".format(bug))
    if attached != "attached":
        return dict(out, error="adding the signature to bug {} failed".format(bug),
                    skipped="bugzilla write failed: adding the signature to bug {}".format(bug))
    return dict(out, filed=True, mode="same_defect", needinfo=None)


def _file_on_same_defect(uuid, uuid_info, signature, bug, check, mode, token, why=None):
    """Add the signature and record successful filings or write errors on the dossier."""
    out = _add_to_same_defect_bug(bug, signature, check, mode, token, why=why)
    withheld = {"findings_withheld": True} if out.get("findings_withheld") else {}
    error = out.pop("error", None)
    if error:
        noted = _note_filing_error(uuid, {
            "at": datetime.now(timezone.utc).isoformat(), "error": error,
            "signature": signature, "mode": "same_defect", **withheld})
        return dict(out, **noted)
    if not out["filed"]:
        return out
    result = dict(out, uuid=uuid, signature=signature, channel=uuid_info.get("channel"),
                  product=uuid_info.get("product"),
                  buildid=utils.get_buildid(uuid_info.get("buildid")),
                  at=datetime.now(timezone.utc).isoformat())
    models.Dossier.record_filed_bug(uuid, result)
    logger.info("autofile: %s -> bug %s (same defect, regressor bug %s)",
                uuid, bug, check.get("regressor") or "none")
    return result


_CLOUSEAU_LINK = "github.com/mozilla/crash-clouseau"


def _is_ours(comment):
    """Match ``clouseau`` in the creator login or our repository URL in the text."""
    if "clouseau" in (comment.get("creator") or "").lower():
        return True
    return _CLOUSEAU_LINK in (comment.get("text") or "")


def _bug_activity(bug_id, timeout=_HTTP_TIMEOUT):
    """Return ``{last_human, ours, discussion}``; ``None`` if comments are unreadable or empty.

    ``last_human`` uses the last comment not matched by ``_is_automation``, falling back to
    comment 0; an unparseable date is ``None``. ``ours`` means any comment matches ``_is_ours``.
    ``discussion`` counts the comments after comment 0 not matched by ``_is_automation``.
    Only anonymously visible comments are read."""
    from crashclouseau import sigage

    try:
        r = net.get("{}/{}/comment".format(_bz_rest(), bug_id), timeout=timeout)
        r.raise_for_status()
        comments = (((r.json() or {}).get("bugs") or {}).get(str(bug_id)) or {}).get("comments")
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: comment read failed for bug %s: %s", bug_id, exc)
        return None
    if not comments:
        return None
    human = [c for c in comments if not _is_automation(c.get("creator"))] or comments[:1]
    ours = any(_is_ours(c) for c in comments)
    discussion = sum(1 for c in comments[1:] if not _is_automation(c.get("creator")))
    return {"last_human": sigage.to_datetime(human[-1].get("creation_time")), "ours": ours,
            "discussion": discussion}


_PATCH_TYPES = frozenset({"text/x-phabricator-request", "text/x-github-pull-request",
                          "text/x-review-board-request"})
# Bugzilla omits collapsed comments by default.
_HOLD_FIELDS = ",".join(("id", "attachments.id", "attachments.is_obsolete", "attachments.is_patch",
                         "attachments.content_type", "comments.creator", "comments.creation_time",
                         "history.who", "history.when", "_collapsed_comments"))


def _needinfo_hold(bug_id, token, days, timeout=_HTTP_TIMEOUT):
    """Return a needinfo hold reason, or ``None``.

    Hold on a failed read, a visible non-obsolete patch, or visible comments or
    field changes within *days* days by accounts outside the bot filter.
    """
    from crashclouseau import sigage
    from crashclouseau.agent.experts import _is_bot

    try:
        r = net.get("{}/{}".format(_bz_rest(), bug_id), headers=_auth(token), timeout=timeout,
                    params={"include_fields": _HOLD_FIELDS})
        r.raise_for_status()
        bug = ((r.json() or {}).get("bugs") or [None])[0]
    except Exception as exc:
        logger.warning("autofile: activity read failed for bug %s: %s", bug_id, exc)
        bug = None
    if not bug:
        return "could not read bug {}".format(bug_id)
    for a in bug.get("attachments") or []:
        if not a.get("is_obsolete") and (a.get("is_patch") or a.get("content_type") in _PATCH_TYPES):
            return "bug {} has a patch (attachment {})".format(bug_id, a.get("id"))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    events = [(c.get("creator"), c.get("creation_time")) for c in bug.get("comments") or []]
    events += [(h.get("who"), h.get("when")) for h in bug.get("history") or []]
    for who, when in events:
        at = sigage.to_datetime(when)
        if at is not None and at >= since and not _is_bot(who or ""):
            return "bug {} has human activity from {}".format(bug_id, at.date().isoformat())
    return None


def _our_duplicates(bug_id, timeout=_HTTP_TIMEOUT):
    """Return public duplicate IDs with ``clouseau`` in the creator login.

    Return ``None`` if the bug is missing or either lookup fails.
    """
    bugs = _bugs_by_id([bug_id], timeout=timeout, fields="id,duplicates")
    row = next((b for b in bugs or [] if str(b.get("id")) == str(bug_id)), None)
    if row is None:
        return None
    duplicates = _bugs_by_id(row.get("duplicates") or [], timeout=timeout, fields="id,creator")
    if duplicates is None:
        return None
    return sorted(b["id"] for b in duplicates if _is_ours(b))


def _bug_owners(bug_id, timeout=_HTTP_TIMEOUT):
    """Return bug owners and component; absent fields are ``""``, read errors ``None``."""
    fields = ("triage_owner", "assigned_to", "product", "component")
    try:
        r = net.get(_bz_rest(), params={"id": str(bug_id),
                                        "include_fields": ",".join(("id",) + fields)},
                    timeout=timeout)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs") or []
    except Exception as exc:                                   # pragma: no cover - network
        logger.warning("autofile: owner read failed for bug %s: %s", bug_id, exc)
        return None
    row = next((b for b in bugs if str(b.get("id")) == str(bug_id)), None) or {}
    return {f: (row.get(f) or "").strip() for f in fields}


def _recent_origin(dossier, days):
    if not days:
        return True
    corro = (dossier or {}).get("corroborations") or {}
    age = corro.get("origin_days_before_build")
    if age is None:
        # Older dossiers may only have a rounded age.
        age = (corro.get("actionable_origin_age") or {}).get("days_before_build")
    try:
        return 0 <= float(age) <= float(days)
    except (TypeError, ValueError):
        return False


def _stale_bug_requestee(owners, dossier, channel, cfg):
    """Return ``(person, role)`` for an eligible assignee, then origin author, else ``(None, None)``."""
    from crashclouseau import report_bug

    away = cfg.get("needinfo_away_days")

    def usable(person):
        account = (person or {}).get("account")
        if not account or report_bug._is_bot(account):
            return False
        # Failed lookups retain the address without caching it; recheck askability.
        user = report_bug._bugzilla_user(account)
        return not user.get("unverified") and report_bug._askable(user) \
            and not report_bug._away(person, away)

    assignee = owners.get("assigned_to") or ""
    if assignee and not assignee.startswith("nobody@"):
        person = report_bug._person_for_account(assignee)
        if usable(person):
            return person, "assignee"
    if not _recent_origin(dossier, cfg.get("wake_author_days")):
        return None, None
    author = report_bug._needinfo_person((dossier or {}).get("candidate"), channel)
    if not usable(author) or report_bug._inactive_author(
            author, cfg.get("author_fixed_days"), cfg.get("author_fixed_min")):
        return None, None
    days = cfg.get("author_active_days")
    product, component = owners.get("product"), owners.get("component")
    if days and not (product and component and report_bug._component_activity(
            author["account"], product, component, days)):
        return None, None
    return author, "author"


def _actionable_decline(venue):
    """Build an actionable decline for the open venue."""
    return {"filed": False, "bug": venue["id"],
            "skipped": "open bug {}{} exists; an actionable crash is filed only where no bug "
                       "is".format(venue["id"], _via_clause(venue)),
            **_via_fields(venue)}


def _crash_spike(uuid_info):
    """Return spike facts for the crash's signature rate or build day, or ``None``.

    Return ``None`` for missing fields or unavailable spike data."""
    from crashclouseau import sigtrend, spikes

    signature = (uuid_info.get("signature") or "").strip()
    product, channel = uuid_info.get("product"), uuid_info.get("channel")
    buildid = utils.get_buildid(uuid_info.get("buildid"))
    if not (signature and product and channel and buildid):
        return None
    try:
        trend = sigtrend.trend_facts(product, channel, signature)
        return spikes.crash_spike(signature, product, channel, buildid, trend)
    except LookupError as exc:
        logger.info("autofile: %s; not judged a spike", exc)
    except Exception:
        logger.warning("autofile: spike lookup failed for %s", signature, exc_info=True)
        try:
            models.db.session.rollback()
        except Exception:                                  # pragma: no cover - defensive
            pass
    return None


def _wake_stale_bug(uuid, uuid_info, stack, dossier, existing, cfg, token, family,
                    rejected=None):
    """Comment on an eligible stale bug, or return a decline.

    Prefer the most-discussed venue; ties keep input order. Only the origin bug may be
    a summary-only venue. Append different-defect verdicts to *rejected*. Remaining
    matches must be stale and have no Clouseau comment or public Clouseau-filed duplicate.

    Require a public origin if known, screened text and no memory-safety signal. Ask the assignee,
    origin author or triage owner, in that order. Require novelty unless a spike is detected.
    ``shadow`` records a preview; ``comment`` posts it, or returns ``{"file_new": True}``
    if all venues were rejected.
    """
    mode = config.wake_mode(cfg.get("wake_stale"))
    venue = existing[0]
    if mode == "off":
        return _actionable_decline(venue)

    def no(reason):
        return dict(_actionable_decline(venue),
                    wake_stale={"mode": mode, "bug": venue["id"], "skipped": reason})

    if sensitive.is_withheld((dossier or {}).get("corroborations")):
        return no("the crash report shows a memory-safety signal")
    origin = ((dossier or {}).get("candidate") or {}).get("bug")
    activities = {}
    for bug in existing:
        activity = _bug_activity(bug["id"])
        if activity is None or activity["last_human"] is None:
            return no("could not read the comments on bug {}".format(bug["id"]))
        activities[bug["id"]] = activity

    def pick(rows):
        return (min(rows, default=None, key=lambda b: (
            _summary_only(b, origin), -activities[b["id"]]["discussion"])),)

    (chosen,), different = _pick_same_defect(
        existing, pick, lambda: _venue_draft(uuid_info, stack, dossier))
    if rejected is not None:
        rejected.extend(different)
    if chosen is None:
        if mode == "shadow":
            return no("every open bug on this signature tracks a different defect")
        return {"file_new": True}
    venue = chosen
    ruled_out = {d["bug"] for d in different}
    days = cfg.get("wake_stale_days") or 15
    now = datetime.now(timezone.utc)
    for bug in existing:
        activity = activities[bug["id"]]
        if bug["id"] in ruled_out:
            continue
        if activity["ours"]:
            return no("bug {} already has a Clouseau comment".format(bug["id"]))
        ours = _our_duplicates(bug["id"])
        if ours is None:
            return no("could not read the duplicates of bug {}".format(bug["id"]))
        if ours:
            return no("bug {} has a duplicate filed by Clouseau (bug {})".format(
                bug["id"], ours[0]))
        if now - activity["last_human"] < timedelta(days=days):
            return no("bug {} has a human comment from {}".format(
                bug["id"], activity["last_human"].date().isoformat()))
    if _summary_only(venue, origin):
        return no("bug {} names the signature only in its summary, not in its crash "
                  "signature field".format(venue["id"]))
    since = activities[venue["id"]]["last_human"].date().isoformat()
    if origin:
        hidden = disclosure.nonpublic([origin])
        if hidden is None:
            return no("could not check whether the origin bug is public")
        if hidden:
            return no("the origin bug is not public")
    from crashclouseau import report_bug

    owners = _bug_owners(venue["id"])
    if owners is None:
        return no("could not read the owners of bug {}".format(venue["id"]))
    owner = owners["triage_owner"]
    try:
        person, role = _stale_bug_requestee(owners, dossier, uuid_info.get("channel"), cfg)
    except Exception:
        logger.warning("autofile: stale-bug requestee lookup failed for %s", uuid, exc_info=True)
        person, role = None, None
    if person is None:
        # _person_for_account retains addresses on lookup failure.
        if owner and report_bug._bugzilla_user(owner).get("unverified"):
            return no("could not check whether the triage owner of bug {} can be asked".format(
                venue["id"]))
        # Keep an away triage owner as the final fallback.
        person, role = report_bug._person_for_account(owner), "triage owner"
        if not person.get("account"):
            return no("bug {} has no triage owner who can be asked".format(venue["id"]))
    try:
        preview = report_bug.build_bug_preview(
            uuid_info, stack, dossier,
            stale={"since": since, "person": person, "bug": venue["id"],
                   "role": "triage owner" if role == "triage owner" else ""},
            pings=True)
    except Exception as exc:
        logger.error("autofile: stale-bug comment failed for %s", uuid, exc_info=True)
        return no("comment build failed: {}".format(exc))
    if not preview:
        return no("no origin changeset to describe")
    screened = disclosure.screen(preview["comment"])
    if screened is None:
        return no("could not check whether the bugs the analysis names are public")
    if screened["left"]:
        return no("the analysis names a bug that is not public")
    signature = (uuid_info.get("signature") or "").strip()
    via_note = _venue_via_signature_note(signature, venue, family)
    text = screened["text"] + ("\n\n" + via_note if via_note else "")
    email = person["account"] if cfg["needinfo"] else ""
    wake = {"mode": mode, "bug": venue["id"], "since": since, "triage_owner": owner,
            "asked": person["account"], "asked_as": role}
    if role == "triage owner" and report_bug._away(person, cfg.get("needinfo_away_days")):
        wake["asked_away"] = True
    # One update prevents a rejected needinfo from leaving the comment behind.
    pending = _existing_needinfos(venue["id"], token) if email else set()
    if pending is None:
        return no("could not read the flags on bug {}".format(venue["id"]))
    ask = bool(email) and email.lower() not in pending
    # The novelty check excludes crash statistics; spikes bypass it.
    spike = _crash_spike(uuid_info)
    if spike:
        wake["spike"] = spike
    else:
        from crashclouseau.agent import comment_novelty

        novelty = comment_novelty.check(venue["id"], text)
        if novelty is None:
            return no("could not check whether the comment adds to bug {}".format(venue["id"]))
        wake["novelty"] = novelty
        if not novelty["new_information"]:
            reason = "the comment adds nothing to bug {}: {}".format(
                venue["id"], novelty["reason"].rstrip("."))
            return dict(_actionable_decline(venue), wake_stale=dict(wake, skipped=reason))
    if mode == "shadow":
        return dict(_actionable_decline(venue),
                    wake_stale=dict(wake, comment=text, needinfo=email or None))
    changes = {"comment": {"body": text}}
    if ask:
        changes.update(_needinfo_changes(email))
    try:
        _put_bug(venue["id"], changes, token)
    except Exception as exc:
        logger.error("autofile: Bugzilla write failed for %s: %s", uuid, exc)
        noted = _note_filing_error(uuid, {
            "at": datetime.now(timezone.utc).isoformat(), "error": str(exc)[:500],
            "signature": signature, "mode": "wake_stale"})
        return {"filed": False, "skipped": "bugzilla write failed: {}".format(exc), **noted}
    result = {"filed": True, "bug": venue["id"], "mode": "comment_on_existing", "uuid": uuid,
              "signature": signature, "channel": uuid_info.get("channel"),
              "product": uuid_info.get("product"),
              "buildid": utils.get_buildid(uuid_info.get("buildid")),
              "at": datetime.now(timezone.utc).isoformat(), "wake_stale": wake,
              "needinfo": email or None}
    if email and not ask:
        result["needinfo_already_set"] = email
    if via_note:
        result["venue_via_signature"] = venue.get("via_signature")
        if _attaches_signature(venue, signature):
            result["signature_attached"] = _attach_signature(venue["id"], signature, token)
    if screened["withdrawn"]:
        result["withdrawn_refs"] = len(screened["withdrawn"])
    models.Dossier.record_filed_bug(uuid, result)
    logger.info("autofile: %s -> bug %s (stale since %s, needinfo=%s)",
                uuid, venue["id"], since, result["needinfo"])
    return result


_SKIPPED_REGRESSOR = "regressor bug {} is excluded from filing (agent.autofile.skip_regressor_bugs)"

# Public restriction reasons omit the referenced bug IDs.
_RESTRICTED_SHORT = {
    "regressor": "the regressor bug is not public",
    "analysis": "the analysis names a bug that is not public",
}


def _with_restricted(res, restricted, withdrawn=()):
    """Copy the result with its restriction reason and count of withdrawn bug IDs."""
    out = dict(res, restricted=restricted) if restricted else dict(res)
    if withdrawn:
        out["withdrawn_refs"] = len(withdrawn)
    return out


def _restricted_note(reason, bugs):
    """Explain why the bug is restricted."""
    ids = sorted({int(b) for b in bugs if b})
    names = ", ".join("bug {}".format(b) for b in ids)
    if reason == "regressor":
        why = "{}, the bug of the changeset named above, is not public".format(names)
    else:
        why = "the analysis above names {}, which {} not public".format(
            names, "is" if len(ids) == 1 else "are")
    return "_Filed restricted because {}._".format(why)


def _as_companion(preview, declined, reason=None, bugs=()):
    """Prefix the preview title and description with the public venue and restriction."""
    from crashclouseau import report_bug
    ids = sorted({int(b) for b in bugs if b})
    names = ", ".join("bug {}".format(b) for b in ids)
    if reason == "regressor":
        why = "{}, the bug of the changeset it names, is not public".format(names)
    elif reason:
        why = "it names {}, which {} not public".format(names, "is" if len(ids) == 1 else "are")
    else:
        why = "the crash report shows a memory-safety fault"
    lead = "Restricted analysis of bug {}: ".format(declined)
    title = preview.get("title") or ""
    room = report_bug._BMO_SUMMARY_MAX - len(lead)
    if len(title) > room:
        title = title[:room - 3].rstrip() + "..."
    opening = ("Bug {} tracks this crash. This bug holds Clouseau's analysis of it, which is "
               "restricted because {}.".format(declined, why))
    return dict(preview, title=lead + title,
                comment="{}\n\n{}".format(opening, preview.get("comment") or ""))


def skipped_regressor(bug):
    """*bug* as an int when no filing may name it (``config.autofile_skip_regressor_bugs``)."""
    try:
        bug = int(str(bug).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None
    return bug if bug in config.autofile_skip_regressor_bugs() else None


def _suppressions(dossier):
    """Return sorted active suppression flags."""
    flags = (dossier or {}).get("corroborations") or {}
    return sorted(k for k in corroborations.suppressions() if flags.get(k))


def _unreachable_state_decline(uuid, uuid_info, dossier, cfg):
    """Check the signature's age or Raptor Lake share and the shared filing exceptions."""
    from crashclouseau import report_bug, sigage
    dossier = dossier or {}
    origin = (dossier.get("verdict") or {}).get("state_origin")
    if origin not in ("unreachable_unknown", "unreachable_suspect"):
        return None
    corro = dossier.get("corroborations") or {}
    min_age = cfg.get("unreachable_min_age_days")
    age = corro.get("signature_age_days_ever")
    old = origin == "unreachable_unknown" and min_age and age is not None and age >= min_age
    rate = cfg.get("unreachable_broken_cpu_rate")
    if not (old or rate) or corro.get("frequency_regression"):
        return None
    if report_bug.fresh_origin_days(corro, cfg.get("fresh_origin_days")) is not None:
        return None

    if old:
        reason = f"The signature was first seen {age:.0f} days ago and no suspect is named."
    else:
        signature = uuid_info.get("signature")
        if not signature:
            return None
        noise = sigage.all_channel_hardware_noise(signature, product=uuid_info.get("product"))
        broken, reports = noise.get("broken_cpu_reports"), noise.get("reports")
        min_count = cfg.get("unreachable_broken_cpu_min_count") or 0
        share = sigage.broken_cpu_share(broken, reports, min_share=rate, min_count=min_count)
        if share is None:
            return None
        reason = (f"{broken} ({share:.0%}) of the signature's {reports} reports over "
                  f"{sigage.ALL_CHANNEL_DAYS} days (all channels) came from the affected "
                  f"Raptor Lake CPU model (meta bug {sigage.RAPTOR_LAKE_META}).")

    recent = report_bug.fetch_recent_channel_stats(uuid_info, cfg.get("population_days") or 30)
    if recent is None:
        return None
    onsets, rising = report_bug.recent_onsets(uuid_info, recent, cfg.get("onset"))
    if onsets is None or rising:
        return None
    skipped = f"no path in correct code reaches the failing state and no channel is rising. {reason}"
    logger.info("autofile: %s -- %s", uuid, skipped)
    return {"filed": False, "skipped": skipped}


def _actionable_floor_decline(uuid, uuid_info, dossier, product, channel, cfg, floor_waiver):
    """Return a population decline, or ``None`` if the floor is met or waived."""
    from crashclouseau import report_bug
    floor = config.get_spike("real_installs", product, channel)
    _first, stats = report_bug.fetch_signature_stats(uuid, uuid_info)
    installs = (stats or {}).get("installs")
    if installs is None:
        return {"filed": False,
                "skipped": "population unknown; an actionable crash is filed on its volume"}
    if installs >= floor:
        return None
    # Use the same fresh-origin eligibility check as the bug comment.
    fresh = report_bug.fresh_origin_days(
        (dossier or {}).get("corroborations"), cfg.get("fresh_origin_days"))
    below = "{} installation{} on this signature, below the actionable floor of {}".format(
        installs, "" if installs == 1 else "s", floor)
    if fresh is not None:
        logger.info("autofile: %s -- %s, waived: the failing code landed %.1f days "
                    "before the build and no available first-seen build predates it",
                    uuid, below, fresh)
        return None
    if floor_waiver in ("agreed", "same_line"):
        logger.info("autofile: %s -- %s, waived: the confirming pass reached the same "
                    "actionable verdict and %s", uuid, below,
                    "origin" if floor_waiver == "agreed" else "failing line")
        return None
    if floor_waiver == "pending" and _DRY_RUN.get():
        logger.info("autofile: %s -- %s, waived if the confirming pass agrees", uuid, below)
        return None
    unconfirmed = ("; the confirming pass did not reach the same actionable verdict on the "
                   "same origin or failing line" if floor_waiver == "disagreed" else "")
    # Recent counts can qualify on any channel of this product.
    days = cfg.get("population_days")
    if not days:
        return {"filed": False, "skipped": below + unconfirmed}
    recent = report_bug.fetch_recent_channel_stats(uuid_info, days)
    if recent is None:
        return {"filed": False, "skipped": "{}; the last {} days of reports could "
                                           "not be read{}".format(below, days, unconfirmed)}
    over = report_bug.channels_over_floor(recent, product)
    if not over:
        # A channel-wide rise can qualify below the installation floors.
        onsets, rising = report_bug.recent_onsets(uuid_info, recent, cfg.get("onset"))
        if rising:
            logger.info("autofile: %s -- %s, passed on a sudden rise on %s (%s)", uuid, below,
                        ", ".join(rising), ", ".join(
                            "{} {} reports from {} installs, busiest earlier day {}".format(
                                ch, onsets[ch]["reports"], onsets[ch]["installs"],
                                onsets[ch]["busiest_day"]) for ch in rising))
            return None
        return {"filed": False, "skipped": "{}, and no channel reached its floor in "
                                           "the last {} days{}".format(below, days,
                                                                       unconfirmed)}
    logger.info("autofile: %s -- %s, passed on %s over the last %s days (%s)",
                uuid, below, ", ".join(over), days,
                ", ".join("{} {}".format(ch, recent[ch]["installs"]) for ch in over))
    return None


def passes_local_filing_gates(uuid, uuid_info, dossier, verdict, confidence):
    """Check local eligibility for filing on the verdict, without network requests.

    The orchestrator follows this with ``autofile_bug(dry_run=True)`` for the remaining
    checks. ``TestLocalFilingGates`` checks agreement with the filer's local gates."""
    channel = uuid_info.get("channel")
    product = uuid_info.get("product")
    if config.autofile_product_held(product):
        return False
    if models.Dossier.run_options(uuid).get("autofile") is False:
        return False
    cfg = config.get_agent_autofile(channel, product=product)
    if not (config.autofile_product_declared(product)
            and config.autofile_channel_declared(channel) and cfg["enabled"]):
        return False
    if skipped_regressor(((dossier or {}).get("candidate") or {}).get("bug")):
        return False
    if not (verdict in cfg["verdicts"]
            and confidence is not None and confidence >= cfg["min_confidence"]):
        return False
    if ((dossier or {}).get("corroborations") or {}).get("offstack_observe_only"):
        return False
    if _is_unsymbolicated(uuid_info.get("signature")):
        return False
    if models.Dossier.already_filed(uuid):
        return False
    cap = cfg["daily_cap"]
    if cap is not None:
        since = datetime.now(timezone.utc) - timedelta(days=1)
        try:
            if models.Dossier.filed_bugs_since(since, channel=channel, product=product) >= cap:
                return False
        except Exception:                                   # pragma: no cover - defensive
            return False
    return bool(config.get_bugzilla_token())


# Both filers share a lock from duplicate checks through recording the filing.
# Renew the lease because filing can outlast its initial TTL.
_FILING_LOCK_KEY = "clouseau:filing:lock"
_FILING_LOCK_TTL_S = 120
_FILING_LOCK_RENEW_S = 30
_FILING_LOCK_WAIT_S = 300
_PING_PREFETCH_MIN_S = 30
FILING_LOCK_BUSY = "another filing held the filing lock for {:.0f}s; not risking a duplicate"


def filing_lock_wait(wait=None):
    """Use the default lock wait for None; clamp explicit waits to zero or above."""
    return _FILING_LOCK_WAIT_S if wait is None else max(0.0, wait)


def _keep_filing_lock(lock, stop):
    """Periodically renew the lease until stopped or ownership is lost."""
    import redis

    while not stop.wait(_FILING_LOCK_RENEW_S):
        try:
            lock.reacquire()
        except redis.exceptions.LockError:
            logger.error("autofile: lost the filing lock while filing; another filing may run "
                         "alongside this one")
            return
        except redis.exceptions.RedisError as exc:
            logger.warning("autofile: could not renew the filing lock (%s)", exc)


@contextlib.contextmanager
def filing_lock(wait=None):
    """Acquire and renew the shared filing lock; yield False on acquisition timeout.

    Redis errors during acquisition allow filing without the lock."""
    import redis
    from crashclouseau import worker

    wait = filing_lock_wait(wait)
    # Share the ownership token with the renewal thread.
    lock = worker.conn.lock(_FILING_LOCK_KEY, timeout=_FILING_LOCK_TTL_S, sleep=0.5,
                            blocking_timeout=wait, thread_local=False)
    try:
        held = lock.acquire()
    except redis.exceptions.RedisError as exc:
        logger.warning("autofile: filing lock unavailable (%s); filing without it", exc)
        held = None
    if not held:
        if held is False:
            logger.warning("autofile: filing lock busy for %.0fs", wait)
        yield held is None
        return
    stop = threading.Event()
    keeper = threading.Thread(target=_keep_filing_lock, args=(lock, stop),
                              name="filing-lock", daemon=True)
    keeper.start()
    try:
        yield True
    finally:
        stop.set()
        keeper.join(timeout=10)
        try:
            lock.release()
        except redis.exceptions.LockError:
            logger.warning("autofile: the filing lock was gone at release")
        except redis.exceptions.RedisError as exc:
            logger.warning("autofile: could not release the filing lock (%s)", exc)


def _autofile_dry_run(uuid, uuid_info, stack, dossier, verdict, confidence, *, floor_waiver, planning):
    """Run filing checks until a decline or the first screened Bugzilla write.

    Return the decline or a ``would_publish`` action (``new_bug``, ``comment``, ``update``),
    without writing to Bugzilla or recording filing results in the DB."""
    token = _DRY_RUN.set(True)
    try:
        res = _autofile_bug(uuid, uuid_info, stack, dossier, verdict, confidence,
                            floor_waiver=floor_waiver, planning=planning)
    except _WouldPublish as stop:
        return {"filed": False, "dry_run": True, "would_publish": stop.action, "bug": stop.bug}
    finally:
        _DRY_RUN.reset(token)
    return dict(res or {}, dry_run=True)


def autofile_bug(uuid, uuid_info, stack, dossier, verdict, confidence, dry_run=False,
                 floor_waiver=None, lock_wait=None, planning=False):
    """File a crash analysis under the configured policy and return filing or decline details.

    Check product/channel policy, run options, verdict eligibility, prior filings and the
    daily cap before choosing a venue. Existing bugs may receive a comment; resolved bugs,
    prior comments and duplicate checks can prevent filing. Eligible crashes with remaining
    nonpublic references or memory-safety signals use a restricted bug. An incomplete-fix report can
    qualify independently of the verdict.

    ``dry_run`` stops before the first screened Bugzilla write and returns filing errors
    without recording them in the DB. The orchestrator uses it to decide whether to confirm
    the analysis. Errors outside the write handlers can propagate to the caller.

    ``floor_waiver="agreed"`` or ``"same_line"`` bypasses the actionable installation floor
    when population is known. ``"pending"`` does so only during a dry run.

    ``lock_wait`` overrides the default lock acquisition wait.

    ``planning`` is a dry run made before the confirming pass: gates on fields that pass may
    revise (``state_origin``) are left to the final verdict.
    """
    if dry_run or planning:
        return _autofile_dry_run(uuid, uuid_info, stack, dossier, verdict, confidence,
                                 floor_waiver=floor_waiver, planning=planning)
    if _DRY_RUN.get():
        # Dry runs do not need the filing lock.
        return _autofile_bug(uuid, uuid_info, stack, dossier, verdict, confidence,
                             floor_waiver=floor_waiver)
    from crashclouseau import report_bug

    # Prefetch outside the filing lock, budgeting from time above the default lock wait.
    spare = None if lock_wait is None else lock_wait - _FILING_LOCK_WAIT_S
    if spare is None or spare >= _PING_PREFETCH_MIN_S:
        started = time.monotonic()
        report_bug.prefetch_ping_counts(uuid, uuid_info, timeout_s=spare)
        if lock_wait is not None:
            lock_wait -= time.monotonic() - started
    with filing_lock(lock_wait) as held:
        if not held:
            return {"filed": False, "skipped": FILING_LOCK_BUSY.format(filing_lock_wait(lock_wait))}
        return _autofile_bug(uuid, uuid_info, stack, dossier, verdict, confidence,
                             floor_waiver=floor_waiver)


def _autofile_bug(uuid, uuid_info, stack, dossier, verdict, confidence, floor_waiver=None,
                  *, planning=False):
    """Run filing checks and writes, subject to the dry-run context."""
    channel = uuid_info.get("channel")
    product = uuid_info.get("product")
    # THE PRODUCT HOLD OUTRANKS EVERYTHING, the operator's per-run instruction included. Fenix
    # ships triaged with its filing held (`agent.autofile.products.Fenix.enabled: false`,
    # plans/16 D4) and the hold has to bind a `POST /api/tasks/trigger` with `file_bug: true`
    # as much as the sweep: `run_options` is read right below because `file_bug: false` must
    # beat an armed channel, so a hold placed after that read would be one HTTP call away from
    # a bug in `Firefox for Android` in a reader's eyes -- a `True` there is only "no
    # instruction", but the ORDER is what gets checked, so the hold comes first. Its string is
    # distinct from "autofile disabled" so `orchestrator._autofile` RECORDS the decline: a
    # week of held Fenix verdicts at the filing rung is the number the arm decision needs, and
    # a hold that leaves no trace measures nothing (beta's hold was the same instrument).
    if config.autofile_product_held(product):
        return {"filed": False, "channel": channel, "product": product,
                "skipped": "autofile held for product {!r} (triage-only)".format(product)}
    # THE OPERATOR'S INSTRUCTION FOR THIS CRASH comes next: a run triggered through
    # `/api/tasks/trigger` with `file_bug: false` writes nothing whatever the channel's policy
    # says, and this is the reason its Bug column should carry. Sticky on the dossier, so the
    # reaper's re-run and a retrigger click honour it too (`Dossier._STICKY_PAYLOAD_KEYS`).
    if models.Dossier.run_options(uuid).get("autofile") is False:
        return {"filed": False, "channel": channel,
                "skipped": "filing disabled for this run (triggered with file_bug: false)"}
    # The crash's own channel AND product: `product=None` is byte-identical to the one-argument
    # call, and a product overlay may one day tighten a channel's policy (`daily_cap`, `skip`)
    # the day Fenix is armed -- read now so arming is a config edit, not a code edit.
    cfg = config.get_agent_autofile(channel, product=product)
    # THE PRODUCT GATE, and it fails CLOSED like the channel gate under it: a product nobody
    # has DECIDED about -- Focus the day it is ingested, or a `uuid_info` with no product at
    # all -- files nothing. It is needed even with the hold above because Fenix nightly and
    # Firefox nightly share the channel label: `autofile_channel_declared("nightly")` says yes
    # to a Fenix dossier, so without a product predicate any new product would inherit
    # nightly's ARMED policy by default (`config.autofile_product_declared`).
    if not config.autofile_product_declared(product):
        return {"filed": False, "channel": channel, "product": product,
                "skipped": "product {!r} has no autofile configuration".format(product)}
    # THE CHANNEL GATE, and it fails CLOSED. `get_agent_channels()` inside `enqueue_agent` was
    # the ONLY thing keeping filing nightly-only -- and `enqueue_agent(..., force=True)` bypasses
    # it by design, which is precisely what `retrigger_agent` (a tasks.html click, and a BULK
    # retrigger) calls. With `AUTOFILE_BUGS=1` live in prod, the day `INGEST_CHANNELS` gained a
    # channel -- no deploy, no code change -- one retrigger would have filed on it under
    # nightly's rules, `comment_on_existing: comment`, i.e. a comment on somebody's open bug.
    #
    # A channel with no `agent.autofile.channels.<ch>` entry and no explicit `enabled` files
    # NOTHING, in the same direction as every other gate in this function.
    if not config.autofile_channel_declared(channel):
        return {"filed": False,
                "skipped": "channel {!r} has no autofile configuration".format(channel)}
    if not cfg["enabled"]:
        # TWO DIFFERENT SILENCES, and only one of them is worth hearing about. The global
        # switch being off is the ordinary observe-only state, so `_maybe_autofile` suppresses
        # that log line — otherwise every run on every channel prints one. A channel held by
        # an explicit `channels.<ch>.enabled: false` is a DECISION about that channel, and it
        # is the whole instrument of plan #18's Phase 4 ("beta triaged, beta filing held"):
        # a hold that leaves no trace cannot tell anyone how much it would have filed, which
        # makes the phase measure nothing. Distinguished by the STRING, because that is what
        # the caller keys on.
        if config.autofile_channel_held(channel):
            return {"filed": False, "channel": channel,
                    "skipped": "autofile held for channel {!r} (triage-only)".format(channel)}
        return {"filed": False, "skipped": "autofile disabled"}
    excluded = skipped_regressor(((dossier or {}).get("candidate") or {}).get("bug"))
    if excluded:
        return {"filed": False, "channel": channel, "skipped": _SKIPPED_REGRESSOR.format(excluded)}
    # TWO REASONS TO FILE, and the verdict is only the first. The second — a bug on this
    # signature whose fix is already in this build — is checked LATER (it costs a BMO request),
    # after every cheap gate below has had its chance to stop the run for free.
    over_floor = confidence is not None and confidence >= cfg["min_confidence"]
    fileable = bool(verdict in cfg["verdicts"] and over_floor)
    # A DELIBERATE SUPPRESSION OUTRANKS THE SECOND REASON, and is checked before every other
    # gate so its message is the one the reader gets. Each `suppression`-kind flag in
    # `corroborations.REGISTRY` turned the verdict into an abstain for a reason about THIS
    # CRASH rather than about the verdict's strength: a probable hardware bit flip, a
    # misbehaving machine, a candidate that is a backout, a mechanism compiled out of this
    # build. None of those become worth filing because a bug on the signature was fixed once.
    # This is the one place a suppressed run could reach a Bugzilla write, because the second
    # reason does not read the verdict at all.
    if not fileable:
        suppressed = _suppressions(dossier)
        if suppressed:
            return {"filed": False,
                    "skipped": "suppressed by {}".format(", ".join(suppressed))}

    # OFF-STACK OBSERVE-ONLY. `_apply_offstack_observe_only` empties `result.actions`
    # precisely to "SUPPRESS any outward action" while the off-stack canary's calibration is
    # being watched. This filer does not read `result.actions` — it builds its own payload —
    # so without this check it walks straight through that suppression. 14 of the 66 rung-70
    # verdicts in the last 30 days carry the flag, i.e. ~1 filed bug in 5.
    if (dossier or {}).get("corroborations", {}).get("offstack_observe_only"):
        return {"filed": False, "skipped": "off-stack run is observe-only"}

    # An unsymbolicated signature is a bare address: "@0xe2ba40f948". Filing it produces a
    # bug titled "Crash in [@ @0xe2ba40f948]" whose `cf_crash_signature` matches nothing and
    # dedupes against nothing, because the address differs per crash — and if no frame
    # resolves to code, nothing ties the crash to the candidate anyway.
    if _is_unsymbolicated(uuid_info.get("signature")):
        return {"filed": False, "skipped": "signature is unsymbolicated ({})".format(
            uuid_info.get("signature"))}

    prior = models.Dossier.already_filed(uuid)
    if prior:
        return {"filed": False, "skipped": "already filed", "prior": prior,
                "bug": (prior or {}).get("bug") if isinstance(prior, dict) else None}

    since = datetime.now(timezone.utc) - timedelta(days=1)
    try:
        # PER CHANNEL AND PER PRODUCT. A shared cap lets one channel's burst spend another's
        # budget, and beta's selections are 48% concentrated in the 4 days after a merge --
        # exactly when a freshly uplifted regression is worth filing. The product because Fenix
        # nightly and Firefox nightly share the channel label, so without it the two would
        # spend one cap of 10 in both directions the day Fenix files (plans/16 §6.2).
        recent = models.Dossier.filed_bugs_since(since, channel=channel, product=product)
    except Exception as exc:                                # pragma: no cover - defensive
        return {"filed": False, "skipped": "cap check failed: {}".format(exc)}
    cap = cfg["daily_cap"]
    # `null` in config is NO cap (Calixte, 2026-09-17). At 2 on release the bound dropped a
    # culprit at 85 (0015b3bf, CheckLogMessage, no bug anywhere) behind two lesser filings, and
    # a capped finding is never revisited: this gate runs before the venue search and nothing
    # retries it. The knob stays -- a number here re-arms it without a code change.
    if cap is not None and recent >= cap:
        logger.warning("autofile: daily cap %s reached for %s/%s (%s in 24h) — not filing for %s",
                       cap, product or "?", channel or "?", recent, uuid)
        return {"filed": False, "skipped": "daily cap {} reached on {}".format(
            cap, channel or "?")}

    token = config.get_bugzilla_token()
    if not token:
        return {"filed": False, "skipped": "no Bugzilla API token configured"}

    signature = (uuid_info.get("signature") or "").strip()

    # Actionable verdicts require a population floor or waiver. Check open venues below.
    actionable = fileable and verdict == "actionable"
    floor_decline = None
    if actionable:
        if not planning:
            floor_decline = _unreachable_state_decline(uuid, uuid_info, dossier, cfg)
        if not floor_decline:
            floor_decline = _actionable_floor_decline(uuid, uuid_info, dossier, product,
                                                      channel, cfg, floor_waiver)
        if floor_decline:
            if _suppressions(dossier):
                return floor_decline
            # Check for an incomplete fix even when the actionable population gate fails.
            fileable = actionable = False

    # An incomplete fix can qualify independently of the verdict or population.
    incomplete_fix = None
    if not fileable:
        corro = (dossier or {}).get("corroborations") or {}
        first_seen = corro.get("signature_first_seen_ever") or corro.get(
            "signature_first_seen_windowed")
        incomplete_fix = _incomplete_fix_bug(
            signature, uuid_info.get("buildid"), uuid_info.get("product"), channel,
            first_seen=first_seen)
        if not incomplete_fix:
            if floor_decline:
                return floor_decline
            if verdict not in cfg["verdicts"]:
                return {"filed": False, "skipped": "verdict {} not fileable".format(verdict)}
            return {"filed": False, "skipped": "confidence {} below {}".format(
                confidence, cfg["min_confidence"])}
        logger.info("autofile: %s — bug %s owns this signature, its fix %s landed %s and the "
                    "crash is still here; filing on that rather than on the verdict (%s/%s)",
                    uuid, incomplete_fix["id"], incomplete_fix["node"],
                    incomplete_fix["pushdate"], verdict, confidence)

    # ONE BUG PER SIGNATURE, in two halves that differ by the channel's policy.
    #
    # It is the only guard that survives the bug we filed being CLOSED or RESTRICTED.
    # `_open_bugs_for_signature` is unauthenticated and filters `resolution: "---"`, so a bug we
    # filed and a human then resolved INVALID/WORKSFORME -- or that WE filed restricted, or that
    # a human restricted afterwards -- is invisible below, `_bug_for_this_regression` is never
    # asked, and `already_commented` is only consulted for a CHOSEN venue. Measured on our own
    # 60 filings: 4 of the 18 nightly-filed signatures that also crash on beta would collect a
    # second bug (DUPLICATE / INVALID / INVALID / WORKSFORME). And on nightly itself, 2026-09-16:
    # FIVE restricted bugs in five hours on one signature of one build (2072488, 2072492,
    # 2072493, 2072502, 2072521), one per proto-signature cluster, each needinfo'ing the same
    # developer, because this query was then asked only on a `skip` channel.
    #
    # The one DB query is made on every channel; what differs is what a hit means.
    # On a channel that never writes on existing bugs a prior filing is a FULL STOP, before the
    # venue search is even made. A derivation and not a new knob: a policy of "never touch an
    # existing bug" cannot also want a SECOND bug for a signature it has already filed one for
    # -- that is the same duplicate the policy exists to avoid, wearing our own bug number.
    # CHANNEL-BLIND, and that is the entire point: the 22.2% above is nightly-filed bugs that a
    # beta run would file a second time; scoping the lookup to the crash's own channel would
    # make it blind to exactly that population and leave it asserting nothing.
    # Include recorded family names in venue, FIXED and known-on-train lookups.
    family = _signature_family(dossier)
    spellings = _family_spellings(signature, family)
    own_count = len(utils.lambda_siblings(signature))
    widened = {"spellings": spellings} if len(spellings) > own_count else {}
    # Also search by the internal caller when the signature names an R8 helper.
    outline = utils.outline_signature(signature, (stack or {}).get("frames"))
    existing = _open_bugs_for_signature(signature, family=family, product=product,
                                        extra=(outline,) if outline else ())
    if existing is None:
        return {"filed": False, "skipped": "signature lookup failed; not risking a duplicate"}
    # A BUCKET-HOLDER SIGNATURE -- one an open ``[meta]`` tracker carries -- takes one bug PER
    # BUCKET, not one per signature (:jstutte, bugs 2073349 c1 and 2069191 c5, 2026-09-18): the
    # main-thread wait it names is shared by every cause under it, and the tracker exists so
    # that each cause gets its own bug, without the signature, blocking it. So a prior filing of
    # ours on the signature is a stop only when it was about THIS bucket -- or when neither
    # bucket is known, which fails toward the stop as every dedup here does. The bucket is the
    # awaited thread's key (``hang.bucket_key``, stamped by the orchestrator as
    # ``hang_awaited_work``) and was recorded on the earlier filing (``bucket`` below); on
    # 2071528 the second analysis was a different cohort (`nsSegmentedBuffer::Clear`) and went
    # onto the audio-session bucket bug as a comment, which is the mix-up this avoids.
    held_by_meta = bool(_split_out_metas(
        _split_by_application(existing, uuid_info.get("product"))[0])[1])
    this_bucket = _bucket_of(dossier)
    from crashclouseau import report_bug

    this_bucket_title = report_bug.bucket_title(dossier) if held_by_meta else ""
    # On a bucket-holder signature, ask the database for THIS bucket. The old signature-only
    # query always returned the oldest filing, so after A and B had both been filed a second B
    # compared itself with A and was filed again. Unknown historical identities still fail
    # closed inside the query.
    prior_sig = models.Dossier.already_filed_for_signature(
        signature, bucket=this_bucket or None, bucket_title=this_bucket_title or None
    ) if held_by_meta else models.Dossier.already_filed_for_signature(signature)
    if not prior_sig and not held_by_meta:
        # ...OR UNDER ONE OF ITS OTHER NAMES. 2072875 and 2073159 were DUPs of our own 2072488,
        # the Linux and Fenix spellings of the Windows name we had filed restricted two days
        # earlier -- invisible to the anonymous venue search AND to this exact-signature query.
        for other in spellings[own_count:]:
            hit = models.Dossier.already_filed_for_signature(other)
            if hit:
                prior_sig = dict(hit, via_signature=other) if isinstance(hit, dict) else hit
                break
    if prior_sig and held_by_meta and _different_bucket(prior_sig, this_bucket):
        logger.info("autofile: our bug %s on %r is bucket %r; this crash is bucket %r of a "
                    "signature held by a [meta] tracker -- a bucket bug may be filed for %s",
                    prior_sig.get("bug"), signature, prior_sig.get("bucket"), this_bucket, uuid)
        prior_sig = None
    if prior_sig and (actionable or config.comment_mode(cfg["comment_on_existing"]) != "comment"):
        logger.info("autofile: already filed bug %s for %r on %s (from %s) — not filing "
                    "again for %s", prior_sig.get("bug") or "?", signature, channel or "?",
                    prior_sig.get("uuid") or "?", uuid)
        under = ("this crash under its other name `{}`".format(prior_sig["via_signature"])
                 if isinstance(prior_sig, dict) and prior_sig.get("via_signature")
                 else "this signature")
        return {"filed": False, "bug": prior_sig.get("bug"),
                "skipped": "already filed bug {} for {} on {}".format(
                    prior_sig.get("bug") or "?", under, channel or "?"),
                "prior_signature_filing": prior_sig}
    # Check prior filings the venue search missed, including their duplicate targets.
    if prior_sig:
        out_of_sight = _own_bug_out_of_sight(prior_sig, existing)
        if out_of_sight:
            logger.info("autofile: %s — not filing for %s (our filing was from %s)",
                        out_of_sight["skipped"], uuid, prior_sig.get("uuid") or "?")
            return out_of_sight
    # An open bug on this signature that belongs to ANOTHER application built on Gecko is not
    # a venue, however well it matches (``_split_by_application``) — and it must not read as
    # "an open bug exists" to the check below either, or a Thunderbird-only match would skip
    # the filing outright.
    existing, other_app = _split_by_application(existing, uuid_info.get("product"))
    if other_app:
        logger.info("autofile: open bug(s) %s reference this signature but belong to another "
                    "application (%s) — not a venue for a %s crash",
                    [b["id"] for b in other_app],
                    ", ".join(sorted({b.get("product") or "?" for b in other_app})),
                    uuid_info.get("product") or "?")
    # A ``[meta]`` tracker is not a venue either, for the same reason and with the same
    # treatment: it is dropped BEFORE the kill-switch below, because "an open bug exists, do
    # not write" means an open bug we could have written IN (``_split_out_metas``).
    existing, meta_bugs = _split_out_metas(existing)
    if meta_bugs:
        logger.info("autofile: open bug(s) %s reference this signature but are [meta] trackers "
                    "— not a venue for a crash report", [b["id"] for b in meta_bugs])
    # Actionable crashes with an open venue use `wake_stale` or decline, regardless of
    # `comment_on_existing`. Other applications and meta bugs have already been excluded.
    different = []
    if actionable and existing:
        res = _wake_stale_bug(uuid, uuid_info, stack, dossier, existing, cfg, token, family,
                              rejected=different)
        if not res.get("file_new"):
            return dict(res, different_defect=different) if different else res
        existing = []
    # `skip` writes nothing past an open public bug; `file_new` files separately and
    # references it. Restricted filings bypass these policies below.
    mode = config.comment_mode(cfg["comment_on_existing"])
    # Missing upstream data must skip, just like a significant drop.
    upstream = None
    comment_only = asked_upstream = False
    if mode == "comment_unless_dropped" and existing:
        asked_upstream = True
        from crashclouseau import spikes

        upstream = spikes.upstream_drop(spellings, product, channel, uuid_info.get("version"))
        comment_only = bool(upstream) and not upstream["dropped"]
        mode = "comment" if comment_only else "skip"
    comment_allowed = mode == "comment"
    # Check memory-safety signals before skip mode can decline a public venue.
    withheld = sensitive.is_withheld((dossier or {}).get("corroborations"))
    # Nonpublic regressors use the security filing path. Preserve the reason separately
    # from memory-safety signals; later gates may still decline the filing.
    restricted = None
    regressor = ((dossier or {}).get("candidate") or {}).get("bug")
    if regressor and not withheld:
        hidden = disclosure.nonpublic([regressor])
        if hidden is None:
            return {"filed": False, "skipped": "could not check whether the regressor bug is "
                                               "public; not risking a disclosure"}
        if hidden:
            restricted, withheld = "regressor", True
    if existing and mode == "skip" and not withheld:
        _, different = _pick_same_defect(
            _cf_first(existing), _first,
            lambda: _venue_draft(uuid_info, stack, dossier, incomplete_fix))
        rejected = {d["bug"] for d in different}
        existing = [b for b in existing if b["id"] not in rejected]
    if existing and mode == "skip" and not withheld:
        # `bug` on a `filed: False` result is the bug the decision was ABOUT -- the open venue
        # this crash was not written into -- as on every other decline shape below that names
        # one; the tasks view renders it as "not filed (bug N)".
        # A venue reached through the crash's other name says so: on a `skip` channel nothing
        # is written, not even the new name onto the old bug, so the decline is the only trace
        # (2073210 -> 1737467 on release).
        return {"filed": False, "bug": existing[0]["id"],
                "skipped": "open bug {}{} exists{}".format(
                    existing[0]["id"], _via_clause(existing[0]),
                    _upstream_clause(upstream) if asked_upstream else ""),
                **_via_fields(existing[0]), **({"upstream": upstream} if upstream else {}),
                **({"different_defect": different} if different else {})}
    # WHICH of those open bugs, if any, can be about this regression — the oldest one often
    # cannot, and with no landing date NONE of them can be shown to
    # (``_bug_for_this_regression``). Resolved before the preview is built so a new bug filed
    # past an older one can say so, and say which of the two reasons it was.
    landed = _candidate_landed(dossier, channel)

    def choose(pool):
        bug_id, predating = _bug_for_this_regression(
            pool, landed, cfg["comment_max_bug_age_days"],
            candidate_bug=((dossier or {}).get("candidate") or {}).get("bug"),
            signature=signature)
        return _row_for(pool, bug_id), predating

    if comment_allowed and existing and not withheld:
        (venue, predating), different = _pick_same_defect(
            existing, choose, lambda: _venue_draft(uuid_info, stack, dossier, incomplete_fix))
    else:
        venue, predating = choose(existing)
    bug_id = venue["id"] if venue else None
    landing_unresolved = landed is None and bug_id is None and bool(predating)
    all_different = bool(existing) and {d["bug"] for d in different} >= {b["id"] for b in existing}
    if comment_only and bug_id is None and not withheld and not all_different:
        # No suitable venue: skip rather than file a new public bug.
        return {"filed": False, "bug": existing[0]["id"], "upstream": upstream,
                "skipped": "open bug {}{} exists and none can be about this regression".format(
                    existing[0]["id"], _via_clause(existing[0])),
                **_via_fields(existing[0])}
    # ...AND THEN THE MODE OVERRIDES THE VENUE. Computed in this order on purpose:
    # ``landing_unresolved`` must describe what the EVIDENCE said, so a bug filed because of the
    # policy is not reported as one filed because an hg lookup failed. A venue we are not
    # allowed to use becomes a bug the new one references instead.
    never_comment = not comment_allowed
    # Preserve withheld venues for the restriction branch, which records
    # public_venue_declined and adds the companion title and description.
    if never_comment and bug_id is not None and not withheld:
        predating = sorted({*(predating or []), bug_id})
        logger.info("autofile: bug %s could be the venue for %s but this channel (%s) is "
                    "%s — filing a new bug that references it instead",
                    bug_id, uuid, channel or "?", mode)
        bug_id = None
        landing_unresolved = False
    chosen = next((b for b in existing if b["id"] == bug_id), None)
    if chosen and not withheld and _summary_only(chosen, regressor):
        logger.info("autofile: bug %s names %r only in its summary — not commenting there "
                    "for %s", bug_id, signature, uuid)
        return dict(_summary_only_decline(chosen), **_via_fields(chosen))
    if predating and bug_id is None:
        if landing_unresolved:
            # WARNING, not info: this is the only path on which a filing is routed by a fact
            # the run never established, and ``_candidate_landed`` itself is silent when the
            # poisoned ``json_rev`` cache serves the ``None``. If the rule is ever wrong, this
            # line and ``venue_landing_unresolved`` below are how we would find out.
            #
            # It also costs this run the one-bug-one-analysis protection, and that is the
            # honest price rather than a bug: ``already_commented`` is only asked about a
            # CHOSEN venue, so two proto-signature clusters of the same crash that both go
            # hg-blind file two new bugs where one would have filed and the other skipped
            # (3 of 31 bugs were proto-split). At a ~2% blind rate that is ~0.2% of writes,
            # against the 94% wrong-venue rate this replaces.
            logger.warning(
                "autofile: could not resolve when %s landed — open bug(s) %s on this signature "
                "cannot be shown to be about it, filing a new bug for %s instead",
                ((dossier or {}).get("candidate") or {}).get("node") or "?", predating, uuid)
        else:
            logger.info("autofile: open bug(s) %s all predate the suspected regressor — filing "
                        "a new bug for %s rather than commenting there", predating, uuid)

    # ALREADY FIXED, AFTER THIS BUILD WAS PRODUCED. Only on the file-a-NEW-bug branch: an open
    # venue still gets its comment, because a bug someone is working on wants to know the crash
    # is still arriving. Our 2064537 was the textbook case — bug 2063862 was
    # RESOLVED FIXED 2026-08-17T08:07:20, the crash's build was 20260816083833, and we filed a
    # duplicate on 2026-08-18. Invisible for exactly one reason: ``resolution="---"``.
    if bug_id is None:
        fixed_by = _fixed_after_build_bug(
            signature, uuid_info.get("buildid"), uuid_info.get("product"), **widened)
        if fixed_by:
            bid = utils.get_buildid(uuid_info.get("buildid"))
            logger.info("autofile: bug %s was FIXED after build %s, so %s is a pre-fix report "
                        "of an already-fixed defect — not filing", fixed_by, bid, uuid)
            return _with_restricted({
                "filed": False, "bug": fixed_by,
                "skipped": "already fixed by bug {} (the fix postdates build {})".format(
                    fixed_by, bid)}, restricted)
        # KNOWN ON THIS TRAIN, AND NOT FIXED HERE. A RESOLVED bug on the exact signature whose
        # status flag for the crash's own train reads affected/wontfix/disabled/fix-optional
        # already IS this crash (bug 2016440 for our 2070489: FIXED in 156/157, wontfix for 155,
        # filed as a new bug anyway). Skipped rather than commented: the venue lookup's `skip`
        # policy on this channel applies to a closed venue as much as to an open one.
        known = _known_on_train_bug(
            signature, uuid_info.get("product"), _major_version(uuid_info.get("version")),
            **widened)
        if known:
            logger.info("autofile: bug %s already tracks %r on this train (%s = %s), so %s is "
                        "that bug and not a new one — not filing", known["id"], signature,
                        known["field"], known["flag"], uuid)
            return _with_restricted({
                "filed": False, "bug": known["id"], "known_on_train": known,
                "skipped": "bug {} already tracks this signature on this train ({} = {}); "
                           "the fix is not here and this crash is that bug".format(
                               known["id"], known["field"], known["flag"])}, restricted)
        # Treat recent duplicates with unreadable targets as tracked.
        # Exempt meta signatures, which can cover multiple causes.
        hidden = None if meta_bugs else _hidden_duplicate_bug(
            signature, uuid_info.get("product"), max_age_days=cfg.get("hidden_duplicate_days"),
            **widened)
        if hidden:
            decline = _hidden_duplicate_result(hidden)
            logger.info("autofile: %s -- not filing for %s", decline["skipped"], uuid)
            return _with_restricted(decline, restricted)

    # ALREADY HAS A REGRESSOR, so there is nothing for us to say. Our comment makes ONE claim
    # -- this changeset caused it -- and a venue whose `regressed_by` is already set has
    # answered that question. Bug 2068006, 2026-09-01: yjuglaret set `regressed_by = 2056841`
    # at 09:19, read off a three-thread ABBA deadlock cycle in the stacks, and release
    # management had needinfo'd the regressor's author by 09:43. We commented at 10:27 naming a
    # DIFFERENT bug at 72% -- noise laid over a solved question, on a bug somebody was already
    # driving. It is the same failure the `regressed_by` PUT is already withheld for ("on
    # somebody else's open bug the field is often already curated", and on bug 2057980 ours
    # would have contradicted it); the comment is the louder half of it, and was ungated.
    #
    # THE FIELD, NOT THE `regression` KEYWORD. The keyword says a regression happened, which is
    # the question we answer; `regressed_by` says somebody has answered it. Gating on the
    # keyword would silence us on every bug bugbot has ever touched.
    #
    # Two exemptions, both because the comment is then not the claim this gate is about:
    #
    # * `incomplete_fix` -- that comment says a shipped fix did not hold and the crash is still
    #   arriving, which is news to whoever named the original cause. The new-bug half of that
    #   path strips `regression`/`regressed_by` from its payload for the same reason.
    # * `withheld` -- a memory-safety crash does not comment here at all; the security branch
    #   below declines the public venue and files a RESTRICTED bug. Skipping first would
    #   produce nothing, which is the regression the carve-out above this was written to stop.
    venue = next((b for b in existing if b["id"] == bug_id), {}) if bug_id is not None else {}
    named = venue.get("regressed_by") or []
    if named and not incomplete_fix and not withheld:
        logger.info("autofile: bug %s already names its regressor (%s) — %s has nothing to add",
                    bug_id, named, uuid)
        return {"filed": False, "bug": bug_id, "regressor_already_named": named,
                "skipped": "bug {} already names its regressor ({})".format(
                    bug_id, ", ".join("bug {}".format(b) for b in named))}

    # Said it once already. `already_filed` above is keyed on the UUID, which is the wrong
    # grain: one (signature, build) splits into one cluster per distinct stack, each analysed
    # and filed on its own, and they all resolve to the SAME bug here. Bug 2062934 collected
    # two identical analyses 80 seconds apart from two crashes on one machine. Skipping
    # entirely rather than falling through to a new bug — a duplicate on BMO is the worse of
    # the two noises.
    prior_comment = (models.Dossier.already_commented(bug_id, signature)
                     if bug_id is not None else None)
    # ...OR IT SITS THERE UNDER OUR OWN BUG NUMBER. A bug we filed on this signature that a
    # human then resolved DUPLICATE of the venue IS our analysis on the venue: it is in the
    # venue's duplicate list, its needinfo was answered by the dup, and the person who duped it
    # has read it. 2070711 restated 2069647's regressor claim word for word two days after
    # :teoxoy had duped 2069647 into 1976766. Same (bug, signature) grain as above, one hop out.
    via_duplicate = None
    if bug_id is not None and not prior_comment:
        for dup in venue.get("via_duplicates") or []:
            prior_comment = models.Dossier.already_commented(dup, signature)
            if prior_comment:
                via_duplicate = dup
                break
    if prior_comment:
        logger.info("autofile: bug %s already carries our analysis of %r (from %s%s) — not "
                    "commenting again for %s", bug_id, signature,
                    prior_comment.get("uuid") or "?",
                    ", via its duplicate bug {}".format(via_duplicate) if via_duplicate else "",
                    uuid)
        skipped = "already commented on bug {} for this signature".format(bug_id)
        if via_duplicate:
            skipped = "our bug {} on this signature is a duplicate of bug {}, which already " \
                      "carries the analysis".format(via_duplicate, bug_id)
        out = {"filed": False, "bug": bug_id, "skipped": skipped, "prior_comment": prior_comment}
        if via_duplicate:
            out["via_duplicate"] = via_duplicate
        return _with_restricted(out, restricted)

    # A NEW bug on a bucket-holder signature is a BUCKET BUG or nothing (`report_bug.
    # build_bug_preview`'s bucket mode: named for its cause, no `cf_crash_signature`, blocks the
    # tracker). An actionable bucket needs the deterministic awaited-work title; without it we
    # would file another catch-all. Other verdicts retain `report_bug.bucket_title`'s fallbacks.
    if bug_id is None and meta_bugs and not report_bug.bucket_title(dossier):
        tracker = meta_bugs[0]["id"]
        logger.info("autofile: %r is held by [meta] bug %s and the verdict names no bucket to "
                    "file -- not filing a signature-titled bug for %s", signature, tracker, uuid)
        return _with_restricted({
            "filed": False, "bug": tracker, "meta_bugs": [b["id"] for b in meta_bugs],
            "skipped": "signature is held by [meta] bug {}; the verdict names no bucket to "
                       "file, and a bug titled by the signature would be a second "
                       "catch-all".format(tracker)}, restricted)
    same_defect_check = None
    sd_cfg = config.get_agent_same_defect()
    # Bucket bugs omit the signature, so check the tracker's dependencies for an existing cause.
    if bug_id is None and meta_bugs and sd_cfg["enabled"] and not (withheld or incomplete_fix):
        tracked, same_defect_check = _bucket_bug(
            signature, (stack or {}).get("frames"), meta_bugs,
            ((dossier or {}).get("corroborations") or {}).get("hang_awaited_work"),
            report_bug.bucket_title(dossier), uuid_info, sd_cfg,
            lambda: _dossier_crash(uuid, signature, dossier, stack))
        metas = [b["id"] for b in meta_bugs]
        if (same_defect_check or {}).get("error") == _TRACKER_LOOKUP_FAILED:
            return _with_restricted({
                "filed": False, "meta_bugs": metas,
                "skipped": "could not read the bugs blocking [meta] bug {}; not risking a "
                           "duplicate".format(metas[0])}, restricted)
        if tracked is not None:
            logger.info("autofile: bug %s already tracks this cause of [meta] bug %s -- not "
                        "filing a bucket bug for %s", tracked, same_defect_check["tracker"], uuid)
            return _with_restricted({
                "filed": False, "bug": tracked, "meta_bugs": metas,
                "same_defect": same_defect_check,
                "skipped": _tracked_clause(tracked, same_defect_check)}, restricted)
    # Compare before creating a bug, except on withheld, incomplete-fix or meta-bucket paths.
    if bug_id is None and sd_cfg["enabled"] and not (withheld or incomplete_fix or meta_bugs):
        unless_dropped = mode == "comment_unless_dropped"
        # Include restricted candidates when the channel may comment.
        same_bug, same_defect_check = _same_defect_bug(
            uuid, uuid_info, stack, dossier, signature, sd_cfg,
            token=token if comment_allowed or unless_dropped else None)
        if same_bug is not None:
            why = None
            if unless_dropped:
                # Skip on an upstream drop or missing data, as for open bugs.
                from crashclouseau import spikes

                upstream = spikes.upstream_drop(spellings, product, channel,
                                                uuid_info.get("version"))
                if upstream and not upstream["dropped"]:
                    mode = "comment"
                else:
                    mode, why = "skip", _upstream_clause(upstream)
            return _file_on_same_defect(uuid, uuid_info, signature, same_bug, same_defect_check,
                                        mode, token, why=why)
    try:
        preview = report_bug.build_bug_preview(
            uuid_info, stack, dossier,
            related_bugs=predating if bug_id is None else None,
            landing_unresolved=landing_unresolved,
            other_app_bugs=other_app if bug_id is None else None,
            meta_bugs=meta_bugs if bug_id is None else None,
            never_comment=never_comment,
            incomplete_fix=incomplete_fix,
            restrict=restricted is not None,
            different_defect=different if bug_id is None else None,
            pings=True,
        )
    except Exception as exc:
        logger.error("autofile: preview build failed for %s", uuid, exc_info=True)
        return _with_restricted(
            {"filed": False, "skipped": "preview failed: {}".format(exc)}, restricted)
    if not preview:
        return _with_restricted(
            {"filed": False, "skipped": "no candidate regressor to file against"}, restricted)
    if incomplete_fix:
        # This bug exists because a shipped fix did not hold, so it must not also assert a
        # regression: no `regression` keyword and no `regressed_by`. `build_bug_preview`
        # already withholds both when there is no candidate; assert it here because this is
        # the path where a stale candidate could smuggle one in.
        preview["keywords"] = [k for k in preview.get("keywords") or [] if k != "regression"]
        preview["regressed_by"] = []
    # ``resolve_product_component`` is best-effort and returns empty on a Bugzilla read
    # failure or an unreadable regressor bug. Filing then gets rejected outright
    # ("Bad argument param sent to Bugzilla::Product::new") — but the real reason to check
    # here is that a HALF-resolved pair would file the bug into the wrong component, which
    # is worse than not filing: it lands on a team that has no idea why they got it.
    if not (preview.get("product") and preview.get("component")):
        return _with_restricted({
            "filed": False,
            "skipped": "product/component unresolved — refusing to file into the wrong "
                       "component"}, restricted)

    # Remove list items containing nonpublic references; remaining references require
    # a restricted filing.
    withdrawn = []
    restricted_bugs = [regressor] if restricted else []
    if not withheld:
        screened = disclosure.screen(preview["comment"],
                                     also=disclosure.bug_refs(preview.get("title")))
        if screened is None:
            return {"filed": False, "skipped": "could not check whether the bugs the analysis "
                                               "names are public; not risking a disclosure"}
        preview = dict(preview, comment=screened["text"])
        withdrawn = screened["withdrawn"]
        if screened["left"]:
            restricted, withheld, restricted_bugs = "analysis", True, screened["left"]
            preview = report_bug.restrict_preview(preview)
            logger.warning("autofile: the analysis of %s names bug(s) %s that are not public; "
                           "filing restricted", uuid, restricted_bugs)
        elif withdrawn:
            logger.info("autofile: removed the list items of %s that name bug(s) %s, which are "
                        "not public", uuid, withdrawn)

    # THE SECURITY VENUE, and both branches refuse rather than degrade. `withheld` is resolved
    # far above now (it has to outrank the `skip` mode); this is the same value.
    public_venue_declined = None
    withhold = withheld
    if withhold and not preview.get("groups"):
        # `build_bug_preview` could not resolve the product's security group, so the only
        # remaining options are "file it publicly" and "do not file". A lost lead is recoverable
        # -- the next crash on this signature files again -- and a public use-after-free is not.
        # Treeherder makes the same call, answering HTTP 400 "Cannot file security bug for
        # product without default security group" rather than falling through.
        logger.warning("autofile: %s must be restricted (%s) and no security group "
                       "resolved for product %r -- NOT filing", uuid,
                       restricted or "; ".join(((dossier or {}).get("corroborations") or {})
                                               .get("memory_unsafe_signals") or []),
                       preview.get("product"))
        return _with_restricted({
            "filed": False,
            "skipped": "{} and no security group for product {!r}".format(
                _RESTRICTED_SHORT.get(restricted, "memory-safety crash"),
                preview.get("product"))}, restricted)
    if withhold and bug_id is not None:
        # Anonymous lookups select public venues. File restricted analysis separately
        # and identify the public venue in the new bug's title and description.
        logger.warning("autofile: %s must be restricted (%s); declining the PUBLIC venue "
                       "bug %s and filing restricted instead", uuid,
                       restricted or "memory safety", bug_id)
        preview = dict(preview)
        # Keep the reference in restricted text; do not add a see_also link.
        preview = _as_companion(preview, bug_id, restricted, restricted_bugs)
        public_venue_declined, bug_id = bug_id, None
    elif restricted:
        preview = dict(preview, comment="{}\n\n{}".format(
            preview["comment"], _restricted_note(restricted, restricted_bugs)))

    email = preview.get("needinfo_email") if cfg["needinfo"] else ""
    # THE CHANNEL, THE PRODUCT AND THE BUILD, on every result. Without them nothing downstream
    # can answer "how is beta doing": `feedback._filed_bugs` builds its ReviewNote row from
    # exactly these keys and `_NOTE_MODES = ("new_bug",)` is precisely beta's mode, so beta
    # filings would enter the review corpus pooled with nightly's -- and retuning either against
    # a pooled denominator is the mistake the hardware-noise work was written up to prevent
    # ("the denominator is the whole rule"). The product for the same reason one axis over:
    # Fenix nightly and Firefox nightly share the channel label, so "how is Fenix doing" is
    # unanswerable from the channel alone. `Dossier.list_tasks` reads the channel for the ops
    # view too.
    result = {"filed": False, "uuid": uuid, "signature": signature,
              "channel": channel, "product": product,
              "buildid": utils.get_buildid(uuid_info.get("buildid")),
              "at": datetime.now(timezone.utc).isoformat()}
    if same_defect_check:
        result["same_defect_check"] = same_defect_check
    if different:
        result["different_defect"] = different
    if withhold:
        # Persisted so the choice is auditable from the dossier, and so that "how often does the
        # security venue fire, and does anyone unrestrict it?" is answerable later from prod
        # rather than from a re-derivation. Same reason `predating_bugs` is recorded below.
        result["security_groups"] = preview.get("groups") or []
        if restricted:
            # Record the category here without adding the referenced bug IDs.
            result["restricted"] = restricted
        else:
            result["memory_unsafe_signals"] = (((dossier or {}).get("corroborations") or {})
                                               .get("memory_unsafe_signals") or [])
    if withdrawn:
        result["withdrawn_refs"] = len(withdrawn)
    if public_venue_declined is not None:
        result["public_venue_declined"] = public_venue_declined
    if incomplete_fix:
        # WHICH OF THE TWO REASONS FILED THIS, recorded rather than re-derived, for the same
        # audit reason as ``predating_bugs`` below. Both re-derivations are lossy. "Not fileable
        # on the verdict" needs a join on ``uuidid`` -- ``verdicts.dossierid`` is never
        # populated, and joining on it silently counts every run as non-fileable, a mistake
        # already made once while auditing this path. And ``node``/``pushdate`` come from
        # ``models.Node.landing_for_bug``, whose rows ``Node.clean`` deletes after
        # ``get_ndays_of_data()`` days, so a month later our own DB cannot say which landing
        # was in the build. ``predates_days`` is the margin on condition 3's 7-day ownership
        # window -- the sign test is a sign test because the panel had one case inside it, and
        # this is the only place the next N cases get written down.
        pushed = incomplete_fix.get("pushdate")
        result["incomplete_fix"] = {
            "bug": incomplete_fix.get("id"),
            "node": incomplete_fix.get("node"),
            "pushdate": pushed.isoformat() if hasattr(pushed, "isoformat") else (
                str(pushed) if pushed else None),
            "predates_days": incomplete_fix.get("predates_days"),
        }
    try:
        if bug_id is not None:
            # Explain alternate-name matches; attach only when the match permits it.
            # Attachment failures are recorded separately from the posted comment.
            via_note = _venue_via_signature_note(signature, venue, family)
            text = report_bug.existing_bug_comment(preview["comment"], uuid_info.get("channel"))
            text += "\n\n" + via_note if via_note else ""
            _post_comment(bug_id, text, False, token)
            if via_note:
                result["venue_via_signature"] = venue.get("via_signature")
                result["venue_via_relation"] = venue.get("via_relation")
                if _attaches_signature(venue, signature):
                    result["signature_attached"] = _attach_signature(bug_id, signature, token)
            # The comment is already posted, so a failing needinfo must not escape: it would
            # skip ``record_filed_bug`` below and the next run would comment a second time on
            # the same bug. Lose the flag, keep the filing.
            outcome = _set_needinfo(bug_id, email, token) if email else None
            failed = isinstance(outcome, Exception)
            result.update({"filed": True, "bug": bug_id, "mode": "comment_on_existing",
                           "needinfo": None if failed else (email or None)})
            for account in preview.get("cc") or []:
                key = "cc_failed" if _add_cc(bug_id, account, token) else "cc_added"
                result[key] = account
            # HOW THE VENUE WAS FOUND, when it was through a duplicate rather than the bug's own
            # signature field: the same audit reason as `predating_bugs` — if a dup ever routes
            # us into the wrong bug, these rows are how we find out.
            if venue.get("via_duplicates"):
                result["venue_via_duplicates"] = venue["via_duplicates"]
            if failed:
                result["needinfo_failed"] = email
            elif outcome == _NEEDINFO_ALREADY:
                # ``needinfo`` above still names them — they ARE on the hook, which is what
                # the feedback loop reads it for — but WE did not put them there, and that
                # difference is the only way to tell a quiet no-op from a working ask when
                # this rule is next audited.
                result["needinfo_already_set"] = email
        else:
            # Put the train fields and needinfo in the create request.
            train_flags = _train_flags(preview, signature, product)
            payload = _create_payload(preview, email, train_flags)
            bug_id, dropped = _create_bug_keeping_the_bug(payload, token)
            if "needinfo" in dropped:
                result["needinfo_dropped"] = email
                email = ""
            if "cc" in dropped:
                result["cc_dropped"] = payload.get("cc")
            # Filed PAST an open bug on the same signature. Recorded so the choice is
            # auditable from the dossier — this is the one place the filer knowingly creates
            # something that looks like a duplicate, and if the age rule is ever wrong these
            # rows are how we would find out.
            if predating:
                result["predating_bugs"] = predating
                # ...and WHICH of the two reasons, because they are not the same claim.
                # ``predating_bugs`` alone reads as "these were filed before the cause", which
                # is precisely what the run could NOT check here.
                if landing_unresolved:
                    result["venue_landing_unresolved"] = True
            # Same audit trail for the other reason we file past an open bug: it is somebody
            # else's application. If that judgement is ever wrong, these rows are how we find
            # out — the mistake it replaces was invisible from every side but the bug's.
            if other_app:
                result["other_app_bugs"] = [b["id"] for b in other_app]
            # And the third bucket, for the same audit reason (``_split_out_metas``).
            if meta_bugs:
                result["meta_bugs"] = [b["id"] for b in meta_bugs]
            # A BUCKET BUG: which bucket (the awaited work's key, the dedup grain above) and
            # under which title. `bucket` is what `Dossier.already_filed_for_signature` hands
            # the next run on this signature.
            if preview.get("bucket"):
                result["bucket_title"] = preview.get("title")
                if preview["bucket"].get("key"):
                    result["bucket"] = preview["bucket"]["key"]
            # Retry relations by PUT only if the create fallback removed them.
            wanted = preview.get("blocked") or []
            linked = _link_blockers(bug_id, wanted, token) if "blocks" in dropped else list(wanted)
            result.update({"filed": True, "bug": bug_id, "mode": "new_bug",
                           "needinfo": email or None, "blocks": linked})
            # Record what did NOT link. Two of the first three real filings lost their
            # regressor link because that bug is access-restricted (BMO answers 102 for
            # 2043188), and the atomic PUT then rejects the whole list. The bug is still
            # correct — the changeset is named in the comment prose — but a silent gap in
            # the structured data is exactly the kind of thing nobody notices for a month.
            missing = [b for b in wanted if b not in linked]
            if missing:
                result["blocks_unlinked"] = missing
                logger.warning("autofile: bug %s could not link %s (restricted or unknown)",
                               bug_id, missing)
            # Set the causal claim only on bugs we create; existing bugs may already be curated.
            regressors = preview.get("regressed_by") or []
            result["regressed_by"] = (_link_regressed_by(bug_id, regressors, token)
                                      if "regressed_by" in dropped else list(regressors))
            unset = [b for b in regressors if b not in result["regressed_by"]]
            if unset:
                result["regressed_by_unlinked"] = unset
                logger.warning("autofile: bug %s could not be marked regressed_by %s",
                               bug_id, unset)
            # If a 4xx forced the train fields off the create, retry each independently.
            if "train_flags" in dropped:
                landed, refused = _put_train_flags(bug_id, train_flags, token)
            else:
                landed, refused = train_flags, []
            _record_train_flags(result, landed, refused)
    except Exception as exc:
        logger.error("autofile: Bugzilla write failed for %s: %s", uuid, exc)
        # PERSIST THE REJECTION. A failed write used to return here having written nothing, so
        # the only trace was a log line on a dyno with no drain and a ~2h window. That is how
        # BMO refused three creates for an over-long summary — 2026-08-06, 08-13 and 08-27 —
        # and nobody knew until somebody asked about the third by hand. Two of them were rung 70.
        #
        # A SEPARATE KEY from `filed_bug`, deliberately: that one is the per-uuid idempotence
        # key (`already_filed`), and a failure recorded there would make a retrigger read as
        # "already filed" and permanently close a crash whose bug was never created. This key
        # is not in `_STICKY_PAYLOAD_KEYS` either, so a later successful run drops it rather
        # than leaving a stale error beside a real filing.
        noted = _note_filing_error(uuid, {
            "at": datetime.now(timezone.utc).isoformat(),
            "error": str(exc)[:500],
            "signature": signature,
            "title_len": len((preview or {}).get("title") or ""),
            "mode": "comment" if bug_id is not None else "new_bug",
            **_with_restricted({}, restricted, withdrawn),
        })
        return _with_restricted(
            {"filed": False, "skipped": "bugzilla write failed: {}".format(exc), **noted},
            restricted, withdrawn)

    models.Dossier.record_filed_bug(uuid, result)
    logger.info("autofile: %s -> bug %s (%s, needinfo=%s)",
                uuid, result["bug"], result["mode"], result.get("needinfo"))
    return result


def apply_recorded_actions(uuid, indices):
    """Execute the human-confirmed subset of recorded actions for ``uuid``.

    ``indices`` are positions into the persisted ``payload["actions"]`` list. The
    persisted action body is re-read here — a client only supplies indices. Returns
    a per-action result list ``[{index, type, ok, result_id|error|skipped}]``;
    already-applied actions are skipped (idempotent). Never raises for a single bad
    action; the whole call raises only when the UUID has no persisted dossier.
    """
    ui = config.get_agent_ui()
    enabled = set(ui.get("enabled_types") or [])
    token = config.get_bugzilla_token()

    # Re-read the persisted verdict + actions (never trust the client — it sends only
    # indices). ``get_evidence`` sources the actions from ``Dossier.payload["actions"]``.
    ev = models.Verdict.get_evidence(uuid)
    if ev is None:
        raise LookupError("no verdict for uuid {}".format(uuid))
    actions = ev.get("actions") or []

    # De-duplicate indices (order-preserving): the local ``actions`` snapshot is not
    # refreshed after mark_action_applied writes to the DB, so a repeated index in the
    # same request would otherwise re-execute (double-post) the same action.
    seen = set()
    indices = [i for i in indices if not (i in seen or seen.add(i))]

    # Server-side authorization gate (defense-in-depth — the UI only *hides* the apply
    # control; a hand-crafted POST must not bypass it). The apply path executes ONLY for
    # a high-confidence culprit or a lead at/above the lead threshold; an abstain or
    # below-threshold UUID is refused outright, before any write.
    if not _apply_eligible(ev.get("verdict"), ev.get("confidence"), ui):
        return [
            {
                "index": i,
                "ok": False,
                "error": "verdict not eligible for apply "
                         "(requires a high-confidence culprit or a lead)",
            }
            for i in indices
        ]

    results = []
    for index in indices:
        if not isinstance(index, int) or index < 0 or index >= len(actions):
            results.append({"index": index, "ok": False, "error": "no such action"})
            continue
        action = actions[index] or {}
        atype = action.get("type")

        if action.get("applied_at"):
            results.append(
                {
                    "index": index,
                    "type": atype,
                    "ok": True,
                    "result_id": action.get("result_id"),
                    "skipped": "already applied",
                }
            )
            continue

        if atype == "bugzilla.create_bug":
            # New bugs stay human-filed: route back to the report_bug draft.
            results.append(
                {
                    "index": index,
                    "type": atype,
                    "ok": True,
                    "draft_url": "/bug.html?uuid={}".format(uuid),
                    "note": "new bug — open the draft and submit it yourself",
                }
            )
            continue

        if atype not in enabled or atype not in _EXECUTABLE:
            results.append(
                {
                    "index": index,
                    "type": atype,
                    "ok": False,
                    "error": "action type not enabled for apply: {}".format(atype),
                }
            )
            continue

        if not token:
            results.append(
                {
                    "index": index,
                    "type": atype,
                    "ok": False,
                    "error": "no Bugzilla API token configured (set [Bugzilla] token)",
                }
            )
            continue

        try:
            result_id = _execute(action, token)
        except Exception as exc:
            logger.error("apply: action #%s (%s) failed: %s", index, atype, exc)
            results.append(
                {"index": index, "type": atype, "ok": False, "error": str(exc)}
            )
            continue

        # Mark applied even on a later action's failure, so a retry never re-posts.
        models.Dossier.mark_action_applied(uuid, index, result_id)
        results.append(
            {"index": index, "type": atype, "ok": True, "result_id": result_id}
        )

    return results
