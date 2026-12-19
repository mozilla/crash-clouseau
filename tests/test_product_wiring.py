# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

# Product wiring (#12): evidence panel, /api/evidence(+apply), and the apply/replay
# step. Runs with no real DB / no real network:
#   DATABASE_URL=sqlite:// python -m unittest tests.test_product_wiring
# The model accessors and the Bugzilla REST client are mocked; no test performs a
# real Bugzilla write (asserted explicitly).
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import unittest  # noqa: E402
from collections import OrderedDict  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from flask import render_template  # noqa: E402

from crashclouseau import app, bugzilla_apply, config, html, population, report_bug, searchfox  # noqa: E402,E501


_SEARCHFOX = {
    "kind": "searchfox",
    "permalink": "https://searchfox.org/mozilla-central/rev/deadbeef#42",
    "symbol_id": "_ZN3Foo3barEv",
    "repo": "mozilla-central",
    "rev": "deadbeefcafe1234",
}
_DIFF = {
    "kind": "diff_line",
    "node": "culpritnode1",
    "filename": "dom/Foo.cpp",
    "line": 42,
    "side": "added",
    "content": "delete mPtr;",
}
_FRAME = {
    "kind": "stack_frame",
    "uuid": "u",
    "stackpos": 0,
    "filename": "dom/Foo.cpp",
    "function": "Foo::bar",
    "line": 51,
    "node": "buildnode1234",
}


def _dossier():
    return {
        "crash": {"failure_class": "uaf", "moz_crash_reason": None},
        # The candidate came from THIS build's pushlog window, which is what earns the filed
        # bug the words "Suspected regressor" (report_bug.is_suspected_regression).
        "corroborations": {"candidate_in_pushlog_window": True},
        "candidate": {
            "node": "culpritnode1",
            "bug": 99999,
            "author": "Dev One <dev@moz.example>",
            "backedout": False,
            "changed_functions": ["Foo::bar"],
            # Resolved once in the worker (orchestrator._resolve_candidate_git_commit) so the
            # bug comment can link the changeset on GitHub without a render-time hg lookup.
            "git_commit": "g1ta1b2c3d4",
        },
        "call_path": {
            "to_symbol": "Foo::bar",
            "edges": [
                {
                    "caller_symbol": "A::run",
                    "callee_symbol": "Foo::bar",
                    "via": "calls-to",
                    "citations": [_SEARCHFOX],
                }
            ],
        },
        "hunks": [
            {
                "node": "culpritnode1",
                "filename": "dom/Foo.cpp",
                "header": "@@ -40,6 +40,7 @@",
                "lines": [_DIFF],
                "citations": [],
            }
        ],
        "data_flow": {
            "summary": "mPtr freed then dereferenced",
            "operation": "uaf",
            "object_name": "mPtr",
            "citations": [_DIFF],
            "crash_site": _FRAME,
        },
        "skeptic": [
            {"claim_ref": "mechanism", "status": "pass", "note": "verified"},
            {"claim_ref": "regressor", "status": "fail", "note": "backout unclear"},
        ],
        "verdict": {
            "decision": "strong-evidence",
            "confidence": "high",
            "mechanism": {"statement": "use-after-free of mPtr", "citations": [_SEARCHFOX]},
            "consistency": {"statement": "matches the crashing frame", "citations": [_FRAME]},
        },
    }


def _actions():
    return [
        {
            "type": "bugzilla.add_comment",
            "params": {"bug_id": 99999, "text": "Clouseau analysis...", "is_private": False},
            "reasoning": "share the evidence chain",
        },
        {
            "type": "bugzilla.update_bug",
            "params": {
                "bug_id": 99999,
                "changes": {
                    "flags": [{"name": "needinfo", "status": "?", "requestee": "dev@moz.example"}]
                },
            },
            "reasoning": "ask the patch author",
        },
        {
            "type": "bugzilla.add_comment",
            "params": {"bug_id": 99999, "text": "already posted", "is_private": False},
            "reasoning": "prior comment",
            "applied_at": "2026-07-01T00:00:00+00:00",
            "result_id": 5,
        },
    ]


def _evidence(verdict="culprit", confidence=90, show_abstain=False):
    ui = {
        "show_abstain": show_abstain,
        "high_confidence_label": "STRONG EVIDENCE",
        "apply_min_confidence": 85,
        "enabled_types": ["bugzilla.add_comment", "bugzilla.update_bug"],
    }
    actions = _actions()
    idxs = bugzilla_apply.applicable_indices(actions, ui)
    return {
        "uuid": "u-1",
        "verdict": verdict,
        "confidence": confidence,
        "principal_model": "claude-opus-4-8",
        "rationale": "insufficient" if verdict == "abstain" else "",
        "evidence": [],
        "effort": "high",
        "dossier": _dossier(),
        "actions": actions,
        "over_budget": False,
        "status": "done",
        "cost_usd": 1.23,
        "ui": ui,
        "apply_indices": idxs,
        "can_apply": bool(verdict == "culprit" and confidence >= 85 and idxs),
    }


def _uuid_info():
    return {
        "uuid": "11111111-2222-3333-4444-555555555555",
        "id": 1,
        "signature": "Foo::bar",
        "buildid": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "channel": "nightly",
        "product": "Firefox",
        "java": False,
        "node": "buildnode1234",
    }


def _stack():
    return {
        "frames": [
            {
                "stackpos": 0,
                "filename": "dom/Foo.cpp",
                "function": "Foo::bar",
                "changesets": OrderedDict(),
                "line": 51,
                "node": "buildnode1234",
                "original": "Foo::bar",
                "internal": True,
                "url": "https://hg.example/file",
            }
        ]
    }


class TestEvidenceApi(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_missing_uuid_400(self):
        rv = self.client.get("/api/evidence")
        self.assertEqual(rv.status_code, 400)

    def test_no_verdict_returns_null(self):
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=None):
            rv = self.client.get("/api/evidence?uuid=u-1")
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.get_json(), {"uuid": "u-1", "verdict": None})

    def test_returns_evidence_json_and_writes_nothing(self):
        # Mock at the DB accessor so the REAL evidence() -> build_evidence ->
        # applicable_indices/gate path runs (non-tautological): can_apply below is
        # COMPUTED by the product code, and no Bugzilla request may fire on a read.
        raw = {
            "uuid": "u-1", "verdict": "culprit", "confidence": 90,
            "principal_model": "m", "rationale": "", "evidence": [], "effort": "high",
            "dossier": _dossier(), "actions": _actions(),
            "over_budget": False, "status": "done", "cost_usd": 1.0,
        }
        with mock.patch("crashclouseau.models.Verdict.get_evidence", return_value=raw), \
                mock.patch.object(bugzilla_apply, "net") as req:
            rv = self.client.get("/api/evidence?uuid=u-1")
        self.assertEqual(rv.status_code, 200)
        body = rv.get_json()
        self.assertEqual(body["verdict"], "culprit")
        self.assertTrue(body["can_apply"])
        self.assertEqual(body["apply_indices"], [0, 1])
        req.post.assert_not_called()
        req.put.assert_not_called()


class TestCrashstackPanel(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def _get(self, evidence, pc=("Core", "DOM: Core & HTML"), nick="stransky", pop=None,
             open_bugs=(), bmo_down=False, prior=None, policy=None):
        # The bug-preview product::component + Bugzilla-nick lookups are networked; mock
        # Everything networked in the bug preview is mocked so the panel renders offline and
        # deterministically: product::component, the Bugzilla nick, Socorro's crash
        # reason/volume and the version lookup. The git sha comes from the candidate. The comment ITSELF is
        # composed for real from _stack() + the evidence.
        # authors_for -> {} makes the needinfo email come from the candidate author display.
        # `open_bugs` / `bmo_down` / `prior` are the filing-status block's two lookups
        # (`bugzilla_apply.open_venues`, one or two BMO searches, and
        # `Dossier.already_filed_for_signature`, a DB read); `policy` overrides the channel's
        # autofile config, which otherwise comes from config/global.json (nightly: comment).
        venues = None if bmo_down else {"venues": list(open_bugs), "other_app": [], "metas": []}
        autofile = mock.patch.object(config, "get_agent_autofile", return_value=policy) \
            if policy is not None else mock.patch.object(config, "get_agent_autofile",
                                                         wraps=config.get_agent_autofile)
        with mock.patch("crashclouseau.models.CrashStack.get_by_uuid",
                        return_value=(_stack(), _uuid_info())), \
                mock.patch.object(bugzilla_apply, "build_evidence", return_value=evidence), \
                mock.patch.object(bugzilla_apply, "open_venues", return_value=venues), \
                mock.patch("crashclouseau.models.Dossier.already_filed_for_signature",
                           return_value=prior), \
                autofile, \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.UUID.get_info",
                           return_value={"version": "155.0a1"}), \
                mock.patch.object(report_bug, "_bugzilla_user",
                                  return_value={"exists": True, "nick": nick}), \
                mock.patch.object(report_bug, "fetch_crash_reason",
                                  return_value={"reason": "SIGSEGV", "address": "0x10"}), \
                mock.patch.object(report_bug, "fetch_signature_stats",
                                  return_value=(True, {"count": 3, "installs": 2})), \
                mock.patch.object(report_bug, "resolve_product_component", return_value=pc), \
                mock.patch.object(report_bug, "fetch_recent_channel_stats", return_value=None), \
                mock.patch.object(report_bug, "_component_activity", return_value=True), \
                mock.patch.object(report_bug, "_recent_fixes", return_value=50), \
                mock.patch.object(report_bug, "_component_triage_owner", return_value=None), \
                mock.patch.object(population, "for_crash", return_value=pop):
            # population.for_crash is mocked for the same reason as everything else here: it is
            # two live SuperSearches, and the panel tests must not touch the network.
            return self.client.get("/crashstack.html?uuid=u-1")

    def test_unknown_uuid_404(self):
        with mock.patch("crashclouseau.models.CrashStack.get_by_uuid",
                        return_value=({}, {})):
            rv = self.client.get("/crashstack.html?uuid=missing")
        self.assertEqual(rv.status_code, 404)

    def test_no_verdict_renders_without_panel(self):
        rv = self._get(None)
        self.assertEqual(rv.status_code, 200)
        html = rv.get_data(as_text=True)
        self.assertNotIn("evidence-panel", html)

    # ---- the filing-status block at the top of "Bug we ..." (html._filing_status) ----------

    _HUMAN_BUG = {"id": 2072627, "product": "Core", "creation_time": "2026-09-16T13:29:25Z",
                  "keywords": [], "regressed_by": []}

    def test_a_declined_run_shows_the_existing_bug_not_a_promise(self):
        """8ab28d1a, 2026-09-17: a culprit at 85 on release, declined by the daily cap, headed
        "Bug we'll file (preview -- filed automatically when enabled)" while dmeehan's bug
        2072627 had been open on the signature since the day before. The decline record cannot
        name that bug -- the cap gate runs before the venue search -- so the page asks BMO and
        says what it finds, beside what the filer actually did."""
        ev = _evidence(verdict="culprit", confidence=85)
        ev["filing_declined"] = {"skipped": "daily cap 2 reached on release",
                                 "at": "2026-09-17T03:44:44+00:00", "channel": "release"}
        skip = dict(config.get_agent_autofile("release"), enabled=True,
                    comment_on_existing="skip", daily_cap=2)
        html = self._get(ev, open_bugs=[self._HUMAN_BUG], policy=skip).get_data(as_text=True)
        self.assertIn("Bug we would have filed", html)
        self.assertNotIn("filed automatically when enabled", html)
        self.assertIn("<strong>Not filed:</strong> daily cap 2 reached on release", html)
        self.assertIn("A bug already exists for this signature", html)
        self.assertIn('show_bug.cgi?id=2072627" target="_blank" rel="noopener">bug 2072627</a>'
                      " (Core, filed 2026-09-16)", html)
        # ...and what the channel's policy would have done with it had the cap not fired
        self.assertIn("never writes on an existing bug", html)
        # the preview body is still there: the bug we WOULD have filed is what a triager
        # compares against the one that exists
        self.assertIn("Crash in [@ Foo::bar]", html)
        self.assertNotIn("No open public bug", html)

    def test_a_decline_that_names_its_bug_links_it(self):
        ev = _evidence(verdict="lead", confidence=70)
        ev["ui"]["lead_label"] = "LEAD"
        ev["filing_declined"] = {"skipped": "open bug 2072627 exists", "bug": 2072627}
        html = self._get(ev, open_bugs=[self._HUMAN_BUG]).get_data(as_text=True)
        self.assertIn("<strong>Not filed:</strong> open bug 2072627 exists &mdash; "
                      '<a href="https://bugzilla.mozilla.org/show_bug.cgi?id=2072627"', html)

    def test_a_shadow_stale_bug_comment_is_shown(self):
        ev = _evidence()
        ev["filing_declined"] = {
            "skipped": "open bug 2072627 exists; an actionable crash is filed only where no "
                       "bug is", "bug": 2072627,
            "wake_stale": {"mode": "shadow", "bug": 2072627, "since": "2025-04-22",
                           "triage_owner": "owner@moz.example", "needinfo": "owner@moz.example",
                           "comment": "This bug has had no comment <b>from a person</b>"}}
        html = self._get(ev, open_bugs=[self._HUMAN_BUG]).get_data(as_text=True)
        self.assertIn("Stale bug, shadow mode: bug 2072627 has had no comment from a person "
                      "since 2025-04-22.", html)
        self.assertIn("needinfo the triage owner, owner@moz.example.", html)
        self.assertIn("This bug has had no comment &lt;b&gt;from a person&lt;/b&gt;", html)
        ev["filing_declined"]["wake_stale"].update(asked_as="assignee",
                                                   needinfo="karlt@moz.example")
        html = self._get(ev, open_bugs=[self._HUMAN_BUG]).get_data(as_text=True)
        self.assertIn("needinfo the assignee, karlt@moz.example.", html)
        self.assertNotIn("needinfo the triage owner", html)

    def test_a_stale_bug_check_that_declined_says_why(self):
        ev = _evidence()
        ev["filing_declined"] = {
            "skipped": "open bug 2072627 exists; an actionable crash is filed only where no "
                       "bug is", "bug": 2072627,
            "wake_stale": {"mode": "shadow", "bug": 2072627,
                           "skipped": "bug 2072627 has a human comment from 2026-09-30"}}
        html = self._get(ev, open_bugs=[self._HUMAN_BUG]).get_data(as_text=True)
        self.assertIn("Stale-bug check: no comment on bug 2072627 &mdash; bug 2072627 has a "
                      "human comment from 2026-09-30.", html)
        self.assertNotIn("Stale bug, shadow mode", html)

    def test_a_disagreeing_confirming_pass_says_what_each_pass_found(self):
        ev = _evidence(verdict="actionable", confidence=70)
        ev["filing_declined"] = {
            "skipped": "1 installation on this signature, below the actionable floor of 3; the "
                       "confirming pass did not reach the same actionable verdict and origin"}
        ev["confirmation"] = {"effort": "high", "kept": True, "failed": False, "skipped": None,
                              "floor_waiver": "disagreed",
                              "first_pass": {"effort": "medium", "verdict": "actionable",
                                             "confidence": 50, "candidate": "0cb7d640b527"}}
        html = self._get(ev).get_data(as_text=True)
        self.assertEqual(html.count("The confirming pass disagreed."), 1)
        self.assertIn('<p class="filing-status declined"><strong>The confirming pass '
                      "disagreed.</strong> First pass (medium effort): actionable at 50%, origin "
                      "<code>0cb7d640b527</code>. Confirming pass (high effort, shown on this "
                      "page): actionable at 70%, origin <code>culpritnode1</code>. To waive "
                      "the installation floor through confirmation, both passes must be actionable "
                      "and agree on the origin or failing line.</p>", html)

    def test_an_agreeing_or_absent_confirming_pass(self):
        ev = _evidence(verdict="actionable", confidence=70)
        ev["filed_bug"] = {"filed": True, "bug": 2072700, "mode": "new_bug"}
        ev["confirmation"] = {"effort": "high", "kept": True, "floor_waiver": "agreed",
                              "first_pass": {"effort": "medium", "verdict": "actionable",
                                             "confidence": 70, "candidate": "culpritnode1"}}
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("The confirming pass agreed. First pass (medium effort)", html)
        self.assertNotIn("To waive the installation floor", html)
        del ev["confirmation"]
        self.assertNotIn("confirming pass", self._get(ev).get_data(as_text=True))

    _ABSTAINED = {"effort": "high", "kept": True, "floor_waiver": "disagreed",
                  "first_pass": {"effort": "medium", "verdict": "actionable", "confidence": 70,
                                 "candidate": "0cb7d640b527"}}

    def test_a_confirming_pass_that_abstains_is_shown_without_the_panel(self):
        # No area experts: show_abstain=False hides the panel.
        ev = _evidence(verdict="abstain", confidence=25, show_abstain=False)
        ev["dossier"] = dict(ev["dossier"], area_experts=[])
        ev["confirmation"] = dict(self._ABSTAINED)
        html = self._get(ev).get_data(as_text=True)
        self.assertNotIn('<div class="evidence-panel">', html)
        self.assertIn("<strong>The confirming pass disagreed.</strong> First pass (medium "
                      "effort): actionable at 70%, origin <code>0cb7d640b527</code>. Confirming "
                      "pass (high effort): abstain, origin <code>culpritnode1</code>.</p>", html)

    def test_a_confirming_pass_that_abstains_is_shown_once_with_the_panel(self):
        ev = _evidence(verdict="abstain", confidence=25, show_abstain=True)
        ev["confirmation"] = dict(self._ABSTAINED)
        html = self._get(ev).get_data(as_text=True)
        self.assertIn('<div class="evidence-panel">', html)
        self.assertEqual(html.count("The confirming pass disagreed."), 1)
        self.assertIn("Confirming pass (high effort, shown on this page): abstain", html)
        self.assertNotIn("To waive the installation floor", html)

    def test_a_filed_bug_is_shown_as_filed_and_not_listed_twice(self):
        ev = _evidence()
        ev["filed_bug"] = {"filed": True, "bug": 2072700, "mode": "new_bug",
                           "needinfo": "jamie", "at": "2026-09-17T04:00:00+00:00"}
        ours = dict(self._HUMAN_BUG, id=2072700, creation_time="2026-09-17T04:00:00Z")
        html = self._get(ev, open_bugs=[ours]).get_data(as_text=True)
        self.assertIn("<h3>Bug we filed</h3>", html)
        self.assertIn('Filed as <a href="https://bugzilla.mozilla.org/show_bug.cgi?id=2072700"',
                      html)
        self.assertIn("on 2026-09-17. Needinfo: jamie.", html)
        self.assertNotIn("Not filed", html)
        # the bug we filed is the only open one: it is not ALSO "a bug that already exists"
        self.assertNotIn("A bug already exists", html)
        self.assertNotIn("No open public bug", html)

    def test_a_comment_on_an_existing_bug_says_so(self):
        ev = _evidence()
        ev["filed_bug"] = {"filed": True, "bug": 2072627, "mode": "comment_on_existing"}
        html = self._get(ev, open_bugs=[self._HUMAN_BUG]).get_data(as_text=True)
        self.assertIn("<h3>Bug we commented on</h3>", html)
        self.assertIn("posted as a comment on <a href=\"https://bugzilla.mozilla.org/"
                      'show_bug.cgi?id=2072627"', html)
        self.assertNotIn("A bug already exists", html)

    def test_a_rejected_write_is_a_rejection_not_a_promise(self):
        ev = _evidence()
        ev["filing_error"] = {"error": "400 Client Error: summary too long", "at": "x"}
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("Bug we tried to file", html)
        self.assertIn("Bugzilla rejected it &mdash; <code>400 Client Error: summary too long"
                      "</code>", html)

    def test_a_run_with_no_record_says_so_and_no_open_bug_is_stated(self):
        # Runs before 2026-09-07 recorded declines nowhere; a finished run with no record of
        # any kind must not read as "filed" OR as "declined". (`AUTOFILE_BUGS` is unset in the
        # test environment, so the armed channel is spelled out.)
        armed = dict(config.get_agent_autofile("nightly"), enabled=True)
        html = self._get(_evidence(), policy=armed).get_data(as_text=True)
        self.assertIn("Bug we&rsquo;ll file <span class=\"muted\">(preview)</span>", html)
        self.assertIn("No filing decision is recorded for this run.", html)
        self.assertIn("No open public bug references this signature.", html)
        self.assertNotIn("Not filed", html)

    def test_a_disabled_channel_says_filing_is_off(self):
        off = dict(config.get_agent_autofile("nightly"), enabled=False)
        html = self._get(_evidence(), policy=off).get_data(as_text=True)
        self.assertIn("Filing is off for nightly; nothing was filed.", html)

    def test_bmo_unreachable_is_said_not_rendered_as_no_bug(self):
        html = self._get(_evidence(), bmo_down=True).get_data(as_text=True)
        self.assertIn("Bugzilla could not be asked whether a bug already exists", html)
        self.assertNotIn("No open public bug", html)
        self.assertNotIn("A bug already exists", html)

    def test_our_own_earlier_filing_on_the_signature_is_named(self):
        # Closed or restricted, the public search cannot see it; the DB can.
        html = self._get(_evidence(), prior={"uuid": "0ther-uuid-1234", "bug": "2071111"}) \
            .get_data(as_text=True)
        self.assertIn("Clouseau already filed <a href=\"https://bugzilla.mozilla.org/"
                      'show_bug.cgi?id=2071111"', html)
        self.assertIn('from crash <a href="crashstack.html?uuid=0ther-uuid-1234">0ther-uu</a>',
                      html)
        self.assertNotIn("No open public bug", html)

    def test_a_failed_prior_lookup_is_not_a_prior_filing(self):
        # `already_filed_for_signature` fails CLOSED with a `{"skipped": ...}` sentinel.
        html = self._get(_evidence(), prior={"skipped": "prior-filing lookup failed"}) \
            .get_data(as_text=True)
        self.assertNotIn("Clouseau already filed", html)

    def test_a_declined_lead_with_no_candidate_still_shows_its_status(self):
        # A mechanism lead has no preview (`build_bug_preview` is None without a candidate),
        # and the filer declines it with "no candidate regressor to file against". The status
        # block still renders -- there is a decision to show -- with no preview body under it.
        ev = _evidence(verdict="lead", confidence=70)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["candidate"] = None
        ev["filing_declined"] = {"skipped": "no candidate regressor to file against"}
        html = self._get(ev, open_bugs=[self._HUMAN_BUG]).get_data(as_text=True)
        self.assertIn("Bug we would have filed", html)
        self.assertIn("<strong>Not filed:</strong> no candidate regressor to file against", html)
        self.assertIn("A bug already exists for this signature", html)
        self.assertNotIn("Product :: Component", html)

    def test_filing_status_failure_keeps_the_preview(self):
        with mock.patch.object(html, "_filing_status", side_effect=RuntimeError("db gone")):
            rv = self._get(_evidence())
        self.assertEqual(rv.status_code, 200)
        body = rv.get_data(as_text=True)
        self.assertIn("Bug we&rsquo;ll file", body)
        self.assertIn("Crash in [@ Foo::bar]", body)
        self.assertNotIn("filed automatically when enabled", body)

    def test_culprit_panel_full(self):
        rv = self._get(_evidence())
        self.assertEqual(rv.status_code, 200)
        html = rv.get_data(as_text=True)
        self.assertIn("evidence-panel", html)
        self.assertIn("STRONG EVIDENCE", html)
        self.assertIn("90%", html)
        # citations
        self.assertIn(_SEARCHFOX["permalink"], html)
        # diff-line citations + hunk file link now point at the two-pane code view,
        # carrying the page's UUID (uuid_info), the file, node, and line.
        self.assertIn("/codeview.html?uuid=", html)
        self.assertIn("filename=dom/Foo.cpp", html)
        self.assertIn("node=culpritnode1", html)
        # the build revision (uuid_info node) + channel are threaded for the searchfox pin
        self.assertIn("rev=buildnode1234", html)
        self.assertIn("channel=nightly", html)
        self.assertNotIn("/diff.html", html)
        # the candidate changeset node now links to the channel's hg repo
        self.assertIn("/rev?node=culpritnode1", html)
        # culprit + call path + data flow + skeptic
        self.assertIn("bug 99999", html)
        self.assertIn("A::run", html)
        self.assertIn("use-after-free of mPtr", html)
        self.assertIn("skeptic-fail", html)
        # the "Recorded Bugzilla actions" apply UI is fully removed (informative-only now)
        self.assertNotIn("Recorded Bugzilla actions", html)
        self.assertNotIn("applyActionsBtn", html)
        self.assertNotIn('class="apply-cb"', html)
        # the "Draft a bug" button is gone (superseded by the informative preview)
        self.assertNotIn("Draft a bug", html)
        self.assertNotIn("draftBug", html)
        # bug preview: product::component, Socorro-format title, and ONE comment carrying
        # the stack, the analysis, the code references and the needinfo ask
        self.assertIn("Bug we", html)
        self.assertIn("Crash in [@ Foo::bar]", html)
        self.assertIn("Core :: DOM: Core &amp; HTML", html)
        self.assertIn("Top 1 frames:", html)
        self.assertIn("Crash Reason:", html)
        self.assertIn("There are 3 crashes (from 2 installations) in nightly 155", html)
        self.assertIn("Clouseau analysis", html)
        self.assertIn("Code references:", html)
        # the culprit changeset carries an hg AND a github link
        self.assertIn(
            "Suspected regressor: "
            "[culpritnode1](https://hg.mozilla.org/mozilla-central/rev/culpritnode1) "
            "([gh](https://github.com/mozilla-firefox/firefox/commit/g1ta1b2c3d4))",
            html)
        # needinfo targets the REGRESSOR author by their BUGZILLA nick (mocked to stransky)
        self.assertIn(":stransky, can you have a look please?", html)
        # ...and the flag's requestee is surfaced as an address, not just a nick
        self.assertIn("Needinfo flag:", html)
        self.assertIn("dev@moz.example", html)
        # only one comment block is offered now (no separate Description/Comment pair)
        self.assertNotIn("<strong>Description:</strong>", html)
        self.assertEqual(html.count('<pre class="action-body">'), 1)

    def test_an_unresolvable_needinfo_account_is_stated_not_hidden(self):
        """The panel is "the bug we'd file". An hg commit address is often not a Bugzilla
        login, and BMO rejects a create whose requestee it cannot resolve — so we file with
        no flag. Rendering NOTHING there reads as "no needinfo wanted", which is the wrong
        story: we wanted one and could not find the account."""
        with mock.patch.object(report_bug, "_needinfo_account", return_value={}):
            html = self._get(_evidence()).get_data(as_text=True)
        self.assertIn("no Bugzilla account resolved", html)
        # the hg address appears elsewhere on the page (the regressor line, the comment) —
        # what must NOT happen is it being offered as the flag's requestee.
        self.assertNotIn('<span class="needinfo-draft">dev@moz.example', html)
        # the prose still names the human, so a triager can set the flag in one click
        self.assertIn("can you have a look please?", html)

    def test_refutation_reason_is_hoisted_next_to_the_chip(self):
        # The chip says a dispute happened; the WHY used to live only in the second-opinion
        # section far down the page. Hoist it under the badge, next to the verdict it argues
        # against -- and still show it in full below.
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["corroborations"] = {"second_opinion_refuted": True}
        ev["dossier"]["second_opinion"] = {
            "mode": "verify", "corroborates": False, "confidence": "high",
            "mechanism": "poisonCode memsets a stale range",
            "refutation": "The signature's first-seen build is 20260311050622 but the "
                          "changeset landed 2026-07-15 - the crash predates the change.",
        }
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("independent review disputes this", html)
        self.assertIn("Why the review disputes it:", html)
        # hoisted ABOVE the full second-opinion section, and the reason appears in both
        hoisted = html.index("Why the review disputes it:")
        section = html.index("Independent second opinion")
        self.assertLess(hoisted, section)
        # THREE since 2026-08-24, not two: the hoisted paragraph, the full second-opinion
        # section, and -- the new one -- the filed-bug PREVIEW, because `build_dissent_note`
        # now publishes the refutation to Bugzilla. That third copy is the whole point: a
        # reviewer of the bug could not previously see that an independent pass disagreed.
        self.assertEqual(html.count("the crash predates the change."), 3)

    def test_no_refutation_paragraph_when_corroborated(self):
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["corroborations"] = {"second_opinion_corroborated": True}
        ev["dossier"]["second_opinion"] = {
            "mode": "verify", "corroborates": True, "confidence": "high",
            "mechanism": "agrees", "refutation": None,
        }
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("independently confirmed", html)
        self.assertNotIn("Why the review disputes it:", html)

    def test_recorded_actions_ui_removed(self):
        # The whole "Recorded Bugzilla actions" apply UI is removed (informative-only
        # phase); a lead with recorded actions shows the preview, not an apply trail.
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        html = self._get(ev).get_data(as_text=True)
        self.assertNotIn("Recorded Bugzilla actions", html)
        self.assertNotIn('class="apply-cb"', html)
        self.assertNotIn("applyActionsBtn", html)
        self.assertIn("Bug we", html)   # replaced by the informative preview

    def test_panel_tolerates_null_action_entry(self):
        # A null/dropped entry in payload["actions"] (schema drift) must not 500 the whole
        # page; the needinfo-draft de-dup loop still iterates actions, so it must be guarded.
        ev = _evidence()
        ev["actions"] = [None] + _actions()
        ev["apply_indices"] = bugzilla_apply.applicable_indices(ev["actions"], ev["ui"])
        rv = self._get(ev)
        self.assertEqual(rv.status_code, 200)
        self.assertIn("evidence-panel", rv.get_data(as_text=True))

    def test_mechanism_lead_without_candidate(self):
        # A lead with no pinned changeset (candidate=None) is a "mechanism lead"; the
        # blurb must NOT claim a changeset was found, and no changeset section renders.
        # Regression: the static blurb always said "a related changeset was found".
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["candidate"] = None
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("Mechanism lead", html)
        self.assertIn("no specific regressing changeset", html)
        self.assertNotIn("changeset was found", html)
        self.assertNotIn("Possibly-related changeset", html)

    def test_lead_with_candidate_says_changeset_found(self):
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("possibly-related changeset was found", html)
        self.assertIn("Possibly-related changeset", html)
        self.assertNotIn("Mechanism lead", html)

    def test_abstain_does_not_head_its_candidate_suspected_regressor(self):
        # The suppression gates write a NEW abstain Verdict but deliberately keep
        # mechanism/consistency on it ("so the page can still explain what was found and why
        # it was dropped"), and the candidate stays on the dossier — so all three of these
        # sections RENDER on an abstain. Keyed on `is_lead` alone they fell through to the
        # CULPRIT copy, so the very page that correctly suppressed a revert still headed it
        # "Suspected regressor" and asserted its "Mechanism"/"Consistency with the crash".
        ev = _evidence(verdict="abstain", confidence=25, show_abstain=True)
        ev["dossier"]["corroborations"] = {
            "candidate_is_backout": True,
            "candidate_backout_same_push": "507de5c66b0d",
            "candidate_backout_suppressed": True,
        }
        ev["dossier"]["verdict"] = {
            "decision": "abstain",
            "confidence": "low",
            "abstain_reason": "candidate is a BACKOUT of a patch from its own push",
            "mechanism": {"statement": "use-after-free of mPtr", "citations": [_SEARCHFOX]},
            "consistency": {"statement": "matches the crashing frame", "citations": [_FRAME]},
        }
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("ABSTAIN", html)
        self.assertIn("Changeset examined", html)
        self.assertNotIn("Suspected regressor", html)
        self.assertNotIn("<h3>Mechanism</h3>", html)
        self.assertNotIn("Consistency with the crash", html)
        # The hedged lead voice is the right one for an abstain: it reports what the analysis
        # thought without asserting it. The claims themselves are still shown.
        self.assertIn("Working hypothesis (unverified)", html)
        self.assertIn("Why it may be related", html)
        self.assertIn("use-after-free of mPtr", html)

    def test_a_stale_clamp_the_blind_review_reversed_says_so_next_to_the_badge(self):
        # `stale_signature_clamped` had one writer and zero readers: a lead clamped for 202 days
        # of staleness and re-inflated by the blind second opinion rendered a badge identical to
        # a clean rung-70 one. The chip row is the page's half of that round trip; the filed
        # bug's half is `report_bug.build_stale_signature_note`.
        ev = _evidence(verdict="lead", confidence=70)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["corroborations"] = {
            "stale_signature": True,
            "candidate_landed_after_first_seen_days": 202.5,
            "signature_first_seen_buildid": "20260117213627",
            "stale_signature_clamped": True,
            "second_opinion_boosted": True,
        }
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("crash predates this changeset by 202d", html)
        self.assertIn("confidence restored by the independent review", html)
        self.assertNotIn(">confidence lowered one step<", html)

    def test_a_clamp_nothing_reversed_says_the_badge_is_the_lowered_rung(self):
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["corroborations"] = {
            "stale_signature": True,
            "candidate_landed_after_first_seen_days": 178.0,
            "stale_signature_clamped": True,
        }
        html = self._get(ev).get_data(as_text=True)
        self.assertIn(">confidence lowered one step<", html)
        self.assertNotIn("confidence restored by the independent review", html)

    def test_a_clamp_a_later_gate_abstained_claims_nothing_about_the_badge(self):
        # THE MAJORITY SHAPE, and the reason both chips are gated on `is_lead`: the clamp fires
        # while the verdict is a lead, and a later gate can abstain it. 50 of the 67
        # `stale_signature_clamped` dossiers in the 1996 persisted prod dossiers ship as an
        # abstain (48 abstained by the second opinion itself), and 45 of those still render this
        # panel because an abstain carrying area-experts is shown under `show_experts`. The old
        # stale chip belongs there — it is a statement about the SIGNATURE. "The badge above is
        # the lowered rung" does not: the badge says ABSTAIN.
        ev = _evidence(verdict="abstain", confidence=25)
        ev["dossier"]["area_experts"] = [
            {"name": "Dev One", "email": "d@moz.example", "reason": "owns the file"}]
        ev["dossier"]["corroborations"] = {
            "stale_signature": True,
            "candidate_landed_after_first_seen_days": 178.0,
            "stale_signature_clamped": True,
            "second_opinion_abstained": True,
        }
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("crash predates this changeset by 178d", html)   # the signature fact stays
        self.assertNotIn("confidence lowered one step", html)
        self.assertNotIn("confidence restored by the independent review", html)

    def test_ref_citation_renders_and_survives_untyped_hunk_lines(self):
        # `DiffHunk.lines` is deliberately an UNTYPED list (the model emits bare strings
        # there), and the `cite()` macro is fed it directly — so a model-supplied int or
        # dict reaches the `ref` branch unvalidated, where `[:12]`/`.startswith` would 500
        # the whole page. Also pins that a `javascript:` permalink never becomes an href.
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["hunks"][0]["citations"] = [_DIFF]
        ev["dossier"]["hunks"][0]["lines"] = [
            {"kind": "ref", "node": 1234567890123},
            {"kind": "ref", "node": {"a": 1}},
            {"kind": "ref", "permalink": 5},
            {"kind": "ref"},
            {"kind": "ref", "permalink": "javascript:alert(1)", "symbol_id": "A::b"},
        ]
        ev["dossier"]["verdict"]["consistency"]["citations"] = [
            {"kind": "ref", "node": "0123456789ab", "filename": "dom/Foo.cpp", "line": 4},
        ]
        rv = self._get(ev)
        self.assertEqual(rv.status_code, 200)
        html = rv.get_data(as_text=True)
        self.assertIn("dom/Foo.cpp:4 @ 0123456789ab", html)
        self.assertNotIn("javascript:alert(1)", html)

    def test_culprit_keeps_the_assertive_headings(self):
        # The other side of the inversion above: only a culprit verdict may use the
        # assertive copy, and it must still get it.
        html = self._get(_evidence()).get_data(as_text=True)   # culprit @ 90
        self.assertIn("Suspected regressor", html)
        self.assertIn("<h3>Mechanism</h3>", html)
        self.assertIn("Consistency with the crash", html)
        self.assertNotIn("Changeset examined", html)

    def test_a_mechanism_with_a_list_renders_as_paragraphs_and_a_list(self):
        ev = _evidence()
        ev["dossier"]["verdict"]["mechanism"]["statement"] = (
            "`Foo` reads a freed `mPtr`.\n\n1. `Reset()` frees it.\n2. `Bar()` reads it.\n\n"
            "Fits the fault address.")
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("<p><code>Foo</code> reads a freed <code>mPtr</code>.</p>"
                      '<ol class="statement"><li><code>Reset()</code> frees it.</li>'
                      "<li><code>Bar()</code> reads it.</li></ol><p>Fits the fault address.</p>",
                      html)

    def test_worth_investigating_shown_for_culprit(self):
        # Phase-2: a calibrated p_worth_investigating on the dossier verdict is surfaced as
        # the person-level "worth investigating" %, REPLACING the raw (miscalibrated) rung %.
        ev = _evidence()  # culprit, confidence=90
        ev["dossier"]["verdict"]["p_worth_investigating"] = 0.9714
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("97% worth investigating", html)
        self.assertNotIn("90%", html)   # raw rung replaced by the calibrated number

    def test_worth_investigating_shown_for_lead(self):
        ev = _evidence(verdict="lead", confidence=50)
        ev["ui"]["lead_label"] = "LEAD"
        ev["dossier"]["verdict"]["p_worth_investigating"] = 0.8
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("80% worth investigating", html)

    def test_worth_investigating_absent_falls_back_to_rung(self):
        # No calibration table wired (or an older dossier) -> p_worth None -> the panel
        # still shows the raw rung %, so nothing regresses before the table is deployed.
        ev = _evidence()
        ev["dossier"]["verdict"].pop("p_worth_investigating", None)
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("90%", html)
        self.assertNotIn("worth investigating", html)

    def test_searchfox_permalink_scheme_allowlist(self):
        # A javascript: permalink must NOT become a clickable href (XSS guard).
        ev = _evidence()
        bad = dict(ev["dossier"]["verdict"]["mechanism"])
        bad["citations"] = [dict(_SEARCHFOX, permalink="javascript:alert(document.domain)")]
        ev["dossier"]["verdict"]["mechanism"] = bad
        html = self._get(ev).get_data(as_text=True)
        self.assertNotIn('href="javascript:', html)
        self.assertNotIn("href=\"javascript:alert", html)

    def test_call_path_symbols_demangled(self):
        ev = _evidence()
        ev["dossier"]["call_path"]["edges"][0]["caller_symbol"] = "_ZN3Foo3BarEv"
        ev["dossier"]["call_path"]["edges"][0]["callee_symbol"] = "_Z1fv"
        html = self._get(ev).get_data(as_text=True)
        self.assertIn("Foo::Bar()", html)               # demangled shown
        self.assertIn("f()", html)
        self.assertIn('title="_ZN3Foo3BarEv"', html)     # mangled kept as hover title

    def test_abstain_hidden_by_default(self):
        rv = self._get(_evidence(verdict="abstain", confidence=20))
        self.assertEqual(rv.status_code, 200)
        self.assertNotIn("evidence-panel", rv.get_data(as_text=True))

    def test_abstain_shown_when_configured(self):
        ev = _evidence(verdict="abstain", confidence=20, show_abstain=True)
        rv = self._get(ev)
        self.assertEqual(rv.status_code, 200)
        html = rv.get_data(as_text=True)
        self.assertIn("evidence-panel", html)
        self.assertIn("ABSTAIN", html)
        # abstain never offers an apply control
        self.assertNotIn("applyActionsBtn", html)

    # --- crash population block (reports vs install_time) ---

    def _pop(self, **over):
        base = {
            "crashes": 15, "faceted_crashes": 15, "installs": 3, "dropped": 0,
            "per_install": 5.0, "top_crashes": 10, "top_share": 10 / 15,
            "median_gap_s": 86400, "own": None, "single_install": False,
            "concentrated": False, "clustered": False, "truncated": False,
            "since": "2026-08-11", "channel": "nightly", "product": "Firefox",
            "build": {"crashes": 3, "installs": 2},
        }
        base.update(over)
        return base

    def test_population_block_absent_without_data(self):
        # No population -> no block at all, and no empty frame left behind.
        self.assertNotIn("pop-block", self._get(None).get_data(as_text=True))

    def test_population_numbers_rendered(self):
        body = self._get(None, pop=self._pop()).get_data(as_text=True)
        self.assertIn("pop-block", body)
        self.assertIn("crash reports", body)
        self.assertIn("install_time values", body)
        self.assertIn("5.0", body)              # reports per install
        self.assertIn("67", body)               # busiest install's share, rounded
        self.assertIn("1.0d", body)             # median gap through the human_gap filter
        self.assertIn("2026-08-11", body)       # the window is stated, not implied
        self.assertIn("3<small> / 2</small>", body)  # this build's reports/installs
        # A healthy population raises no flag chip.
        self.assertNotIn("corrob-chip refute", body)

    def test_single_install_flagged(self):
        body = self._get(None, pop=self._pop(
            crashes=1066, faceted_crashes=1066, installs=1, per_install=1066.0,
            top_crashes=1066, top_share=1.0, median_gap_s=None,
            single_install=True, concentrated=True)).get_data(as_text=True)
        self.assertIn("ONE install_time", body)
        self.assertIn("tc-warn", body)
        # The single-install chip replaces the concentration one rather than doubling up.
        self.assertNotIn("supplies 100%", body)
        # No gap card when there is only one install (no gap exists, and 0 would read as
        # "clustered" -- the exact misreading the block exists to prevent).
        self.assertNotIn("median gap between installs", body)

    def test_clustered_installs_flagged(self):
        body = self._get(None, pop=self._pop(
            installs=25, crashes=25, faceted_crashes=25, per_install=1.0,
            top_crashes=2, top_share=0.08, median_gap_s=20,
            clustered=True)).get_data(as_text=True)
        self.assertIn("not independent users", body)
        self.assertIn("20s", body)

    def test_own_install_and_caveats_rendered(self):
        body = self._get(None, pop=self._pop(
            own={"crashes": 10, "share": 10 / 15, "rank": 1, "install_time": 1},
            dropped=2, truncated=True)).get_data(as_text=True)
        self.assertIn("This report's own installation accounts for 10", body)
        self.assertIn("#1 busiest", body)
        self.assertIn("dropped as unreadable", body)
        self.assertIn("install count is a floor", body)

    def test_population_lookup_failure_does_not_break_the_page(self):
        # html.crashstack wraps the call; a raising lookup must still render the stack.
        with mock.patch.object(population, "for_crash", side_effect=RuntimeError("boom")), \
                mock.patch("crashclouseau.models.CrashStack.get_by_uuid",
                           return_value=(_stack(), _uuid_info())), \
                mock.patch.object(bugzilla_apply, "build_evidence", return_value=None):
            rv = self.client.get("/crashstack.html?uuid=u-1")
        self.assertEqual(rv.status_code, 200)
        self.assertNotIn("pop-block", rv.get_data(as_text=True))


class TestApplyRecordedActions(unittest.TestCase):
    """The apply/replay step: bounded by enabled_types, idempotent, mocked REST."""

    def setUp(self):
        # Render checks are covered in test_links.py.
        p = mock.patch.object(bugzilla_apply, "_render_comment", return_value="<p>ok</p>")
        p.start()
        self.addCleanup(p.stop)

    def _run(self, indices, actions=None, token="TESTTOKEN",
             verdict="culprit", confidence=90):
        actions = _actions() if actions is None else actions
        ev = {"verdict": verdict, "confidence": confidence, "actions": actions}
        with mock.patch.object(bugzilla_apply, "net") as req, \
                mock.patch.object(bugzilla_apply.config, "get_bugzilla_token",
                                  return_value=token), \
                mock.patch("crashclouseau.models.Verdict.get_evidence",
                           return_value=ev), \
                mock.patch("crashclouseau.models.Dossier.mark_action_applied") as marked:
            req.post.return_value.json.return_value = {"id": 111}
            req.put.return_value.json.return_value = {"bugs": [{"id": 99999}]}
            results = bugzilla_apply.apply_recorded_actions("u-1", indices)
        return results, req, marked

    def test_add_comment_executes(self):
        results, req, marked = self._run([0])
        self.assertEqual(results[0]["ok"], True)
        self.assertEqual(results[0]["result_id"], 111)
        args, kwargs = req.post.call_args
        self.assertIn("/rest/bug/99999/comment", args[0])
        self.assertEqual(kwargs["headers"]["X-Bugzilla-API-Key"], "TESTTOKEN")
        self.assertEqual(kwargs["json"]["comment"], "Clouseau analysis...")
        marked.assert_called_once_with("u-1", 0, 111)

    def test_update_bug_needinfo_executes(self):
        results, req, marked = self._run([1])
        self.assertTrue(results[0]["ok"])
        args, kwargs = req.put.call_args
        self.assertTrue(args[0].endswith("/rest/bug/99999"))
        self.assertEqual(kwargs["json"]["flags"][0]["requestee"], "dev@moz.example")
        marked.assert_called_once_with("u-1", 1, 99999)

    def test_already_applied_is_skipped(self):
        results, req, marked = self._run([2])
        self.assertTrue(results[0]["ok"])
        self.assertEqual(results[0]["skipped"], "already applied")
        self.assertEqual(results[0]["result_id"], 5)
        req.post.assert_not_called()
        req.put.assert_not_called()
        marked.assert_not_called()

    def test_type_not_enabled_refused(self):
        actions = [
            {"type": "bugzilla.add_attachment",
             "params": {"bug_id": 99999, "file_name": "x.patch"},
             "reasoning": "r"}
        ]
        results, req, marked = self._run([0], actions=actions)
        self.assertFalse(results[0]["ok"])
        self.assertIn("not enabled", results[0]["error"])
        req.post.assert_not_called()
        req.put.assert_not_called()
        marked.assert_not_called()

    def test_enabled_types_bound_independent_of_executable(self):
        # add_comment IS executable but here NOT in enabled_types -> refused by the
        # config-driven bound alone (isolates it from the _EXECUTABLE check).
        ui = {"show_abstain": False, "high_confidence_label": "X",
              "apply_min_confidence": 85, "enabled_types": ["bugzilla.update_bug"]}
        with mock.patch.object(bugzilla_apply.config, "get_agent_ui", return_value=ui), \
                mock.patch.object(bugzilla_apply, "net") as req, \
                mock.patch.object(bugzilla_apply.config, "get_bugzilla_token",
                                  return_value="TESTTOKEN"), \
                mock.patch("crashclouseau.models.Verdict.get_evidence",
                           return_value={"verdict": "culprit", "confidence": 90,
                                         "actions": _actions()}), \
                mock.patch("crashclouseau.models.Dossier.mark_action_applied") as marked:
            results = bugzilla_apply.apply_recorded_actions("u-1", [0])
        self.assertFalse(results[0]["ok"])
        self.assertIn("not enabled", results[0]["error"])
        req.post.assert_not_called()
        marked.assert_not_called()

    def test_partial_failure_marks_only_the_success(self):
        # action 0 (comment) succeeds; action 1 (update_bug PUT) raises. The earlier
        # success must stay marked-applied so a retry never re-posts it.
        with mock.patch.object(bugzilla_apply, "net") as req, \
                mock.patch.object(bugzilla_apply.config, "get_bugzilla_token",
                                  return_value="TESTTOKEN"), \
                mock.patch("crashclouseau.models.Verdict.get_evidence",
                           return_value={"verdict": "culprit", "confidence": 90,
                                         "actions": _actions()}), \
                mock.patch("crashclouseau.models.Dossier.mark_action_applied") as marked:
            req.post.return_value.json.return_value = {"id": 111}
            req.put.side_effect = RuntimeError("bugzilla 500")
            results = bugzilla_apply.apply_recorded_actions("u-1", [0, 1])
        self.assertTrue(results[0]["ok"])
        self.assertEqual(results[0]["result_id"], 111)
        self.assertFalse(results[1]["ok"])
        self.assertIn("bugzilla 500", results[1]["error"])
        marked.assert_called_once_with("u-1", 0, 111)

    def test_ineligible_verdict_refused_without_write(self):
        # A hand-crafted POST for a low-confidence or abstain verdict is refused
        # server-side (defense-in-depth), before any Bugzilla call.
        for kwargs in ({"confidence": 50}, {"verdict": "abstain"}):
            results, req, marked = self._run([0, 1], **kwargs)
            self.assertTrue(all(not r["ok"] for r in results))
            self.assertIn("not eligible", results[0]["error"])
            req.post.assert_not_called()
            req.put.assert_not_called()
            marked.assert_not_called()

    def test_missing_token_fails_without_write(self):
        results, req, marked = self._run([0, 1], token="")
        self.assertFalse(results[0]["ok"])
        self.assertIn("token", results[0]["error"])
        req.post.assert_not_called()
        req.put.assert_not_called()
        marked.assert_not_called()

    def test_create_bug_routes_to_draft(self):
        actions = [
            {"type": "bugzilla.create_bug",
             "params": {"product": "Firefox", "component": "DOM"},
             "reasoning": "file it"}
        ]
        results, req, marked = self._run([0], actions=actions)
        self.assertTrue(results[0]["ok"])
        self.assertIn("draft_url", results[0])
        req.post.assert_not_called()
        req.put.assert_not_called()

    def test_bad_index(self):
        results, _, _ = self._run([7])
        self.assertFalse(results[0]["ok"])
        self.assertIn("no such action", results[0]["error"])

    def test_duplicate_indices_execute_once(self):
        # A repeated index in one request must not double-post the same action.
        results, req, marked = self._run([0, 0, 0])
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["ok"])
        self.assertEqual(req.post.call_count, 1)
        marked.assert_called_once_with("u-1", 0, 111)

    def test_no_verdict_raises_lookup(self):
        with mock.patch("crashclouseau.models.Verdict.get_evidence", return_value=None):
            with self.assertRaises(LookupError):
                bugzilla_apply.apply_recorded_actions("u-1", [0])


class TestBuildEvidence(unittest.TestCase):
    """The REAL can_apply / confidence gate (Verdict.get_evidence mocked at the DB)."""

    def _raw(self, verdict="culprit", confidence=90, actions=None):
        return {
            "uuid": "u-1", "verdict": verdict, "confidence": confidence,
            "principal_model": "m", "rationale": "", "evidence": [], "effort": "high",
            "dossier": _dossier(), "actions": _actions() if actions is None else actions,
            "over_budget": False, "status": "done", "cost_usd": 1.0,
        }

    def _build(self, **kw):
        with mock.patch("crashclouseau.models.Verdict.get_evidence",
                        return_value=self._raw(**kw)):
            return bugzilla_apply.build_evidence("u-1")

    def test_can_apply_true_for_high_culprit(self):
        ev = self._build()
        self.assertTrue(ev["can_apply"])
        self.assertEqual(ev["apply_indices"], [0, 1])

    def test_can_apply_false_for_medium_confidence(self):
        self.assertFalse(self._build(confidence=50)["can_apply"])

    def test_can_apply_false_for_abstain(self):
        self.assertFalse(self._build(verdict="abstain", confidence=90)["can_apply"])

    def test_can_apply_true_for_lead_at_threshold(self):
        # #15 phase 4: a lead is apply-eligible at/above the lower lead threshold (50).
        self.assertTrue(self._build(verdict="lead", confidence=50)["can_apply"])

    def test_can_apply_false_for_lead_below_threshold(self):
        self.assertFalse(self._build(verdict="lead", confidence=40)["can_apply"])

    def test_none_when_no_verdict(self):
        with mock.patch("crashclouseau.models.Verdict.get_evidence", return_value=None):
            self.assertIsNone(bugzilla_apply.build_evidence("u-1"))

    def test_all_applied_yields_no_apply(self):
        acts = [dict(a, applied_at="t", result_id=1) for a in _actions()]
        ev = self._build(actions=acts)
        self.assertEqual(ev["apply_indices"], [])
        self.assertFalse(ev["can_apply"])


class TestApplyRoute(unittest.TestCase):
    # The apply route WRITES to production Bugzilla, so it is behind a shared secret
    # (`API_WRITE_TOKEN` + `X-Clouseau-Token`). Every request here carries it; the
    # unauthenticated cases are covered by TestApplyRouteAuth below.
    TOKEN = "test-write-token"

    def setUp(self):
        self.client = app.test_client()
        self._env = mock.patch.dict(os.environ, {"API_WRITE_TOKEN": self.TOKEN})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _post(self, body):
        return self.client.post("/api/evidence/apply", json=body,
                                headers={"X-Clouseau-Token": self.TOKEN})

    def test_missing_uuid_400(self):
        rv = self._post({"indices": [0]})
        self.assertEqual(rv.status_code, 400)

    def test_bad_indices_400(self):
        rv = self._post({"uuid": "u-1", "indices": "x"})
        self.assertEqual(rv.status_code, 400)

    def test_boolean_indices_rejected_400(self):
        # JSON booleans are ints in Python; they must not slip through as indices.
        rv = self._post({"uuid": "u-1", "indices": [True]})
        self.assertEqual(rv.status_code, 400)

    def test_ok(self):
        payload = [{"index": 0, "type": "bugzilla.add_comment", "ok": True, "result_id": 111}]
        with mock.patch.object(bugzilla_apply, "apply_recorded_actions",
                               return_value=payload) as ap:
            rv = self._post({"uuid": "u-1", "indices": [0]})
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.get_json(), {"uuid": "u-1", "results": payload})
        ap.assert_called_once_with("u-1", [0])

    def test_unknown_uuid_404(self):
        with mock.patch.object(bugzilla_apply, "apply_recorded_actions",
                               side_effect=LookupError):
            rv = self._post({"uuid": "u-1", "indices": [0]})
        self.assertEqual(rv.status_code, 404)


class TestApplyRouteAuth(unittest.TestCase):
    """`/api/evidence/apply` posts comments and needinfo flags to production BMO with the
    deployment's API key, and was reachable by anyone holding a uuid — which the public
    reports pages and `/api/evidence` both enumerate. The `confirm()` its docstring cited
    lived in the apply UI, and that UI was removed."""

    def setUp(self):
        self.client = app.test_client()

    def _post(self, headers=None):
        with mock.patch.object(bugzilla_apply, "apply_recorded_actions",
                               return_value=[]) as ap:
            rv = self.client.post("/api/evidence/apply",
                                  json={"uuid": "u-1", "indices": [0]},
                                  headers=headers or {})
        return rv, ap

    def test_no_token_configured_refuses_rather_than_allows(self):
        # An unset secret must not mean "no authentication required" on the one route that
        # can write to a bug tracker.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("API_WRITE_TOKEN", None)
            rv, ap = self._post()
        self.assertEqual(rv.status_code, 503)
        ap.assert_not_called()

    def test_missing_header_forbidden(self):
        with mock.patch.dict(os.environ, {"API_WRITE_TOKEN": "s3cret"}):
            rv, ap = self._post()
        self.assertEqual(rv.status_code, 403)
        ap.assert_not_called()

    def test_wrong_token_forbidden(self):
        with mock.patch.dict(os.environ, {"API_WRITE_TOKEN": "s3cret"}):
            rv, ap = self._post({"X-Clouseau-Token": "guess"})
        self.assertEqual(rv.status_code, 403)
        ap.assert_not_called()

    def test_correct_token_allowed(self):
        with mock.patch.dict(os.environ, {"API_WRITE_TOKEN": "s3cret"}):
            rv, ap = self._post({"X-Clouseau-Token": "s3cret"})
        self.assertEqual(rv.status_code, 200)
        ap.assert_called_once()

    def test_read_route_is_still_open(self):
        # Only the WRITE route is gated; the panel's read API must keep working.
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=None):
            rv = self.client.get("/api/evidence?uuid=u-1")
        self.assertEqual(rv.status_code, 200)


class TestReportBugEvidenceSummary(unittest.TestCase):
    """finalize_comment stays byte-identical when the summary is omitted (#12)."""

    def _finalize(self, evidence_summary):
        bzquery = {"comment": ["socorro comment text"]}
        stats = {"count": 3, "installs": 2}
        info = {"channel": "release", "version": "120.0", "buildid": "20240101000000"}
        report_bug.finalize_comment(
            bzquery, True, stats, info, "abc123", 99999,
            evidence_summary=evidence_summary,
        )
        return bzquery["comment"]

    def test_none_path_has_no_evidence_and_append_is_additive(self):
        # Non-tautological: the None path must carry NO evidence block, and providing
        # a summary must be purely additive (base unchanged + appended tail). A
        # regression that appended any constant footer on the None path would make
        # `base` contain it and break the additive equality below.
        base = self._finalize(None)
        self.assertNotIn("Clouseau evidence", base)
        summary = "Clouseau evidence (confidence high): uaf of mPtr."
        self.assertEqual(self._finalize(summary), base.rstrip("\n") + "\n\n" + summary + "\n")

    def test_appended_when_provided(self):
        base = self._finalize(None)
        summary = "Clouseau evidence (confidence high): uaf of mPtr."
        with_summary = self._finalize(summary)
        self.assertNotIn(summary, base)
        self.assertIn(summary, with_summary)
        self.assertTrue(with_summary.startswith(base.rstrip("\n")))


class TestCodeview(unittest.TestCase):
    """The two-pane code view (#12): searchfox iframe + persisted diff lines."""

    def setUp(self):
        self.client = app.test_client()

    def test_collect_diff_lines_gathers_and_sorts(self):
        from crashclouseau import html
        dossier = _dossier()  # data_flow + hunk carry diff_line citations for dom/Foo.cpp
        lines = html._collect_diff_lines(dossier, "dom/Foo.cpp")
        self.assertTrue(lines)
        self.assertTrue(all(item["side"] in ("added", "deleted", "context") for item in lines))
        self.assertEqual(lines, sorted(lines, key=lambda d: d["line"]))
        # a file with no citations yields nothing
        self.assertEqual(html._collect_diff_lines(dossier, "no/such/File.cpp"), [])

    def test_codeview_renders_two_panes(self):
        # full-diff fetch unavailable here -> falls back to the dossier's cited lines.
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=_evidence()), \
             mock.patch("crashclouseau.agent.patch_extract.fetch_raw_diff", return_value=None):
            rv = self.client.get(
                "/codeview.html?uuid=u-1&filename=dom/Foo.cpp&node=culpritnode1&line=42"
            )
        self.assertEqual(rv.status_code, 200)
        html_text = rv.get_data(as_text=True)
        # left pane: searchfox iframe of the file; right pane: the persisted diff line
        self.assertIn('id="sf"', html_text)
        self.assertIn('name="sf"', html_text)
        self.assertIn('src="https://searchfox.org/firefox-main/source/dom/Foo.cpp#line-42"', html_text)
        self.assertIn("delete mPtr;", html_text)          # the _DIFF diff_line content
        self.assertIn("dl-added", html_text)
        # clicking a patch line navigates the named searchfox frame to that line
        # (searchfox anchors lines as id="line-<n>", so the fragment is #line-<n>)
        self.assertIn(
            'href="https://searchfox.org/firefox-main/source/dom/Foo.cpp#line-42" target="sf"',
            html_text,
        )
        # never falls back to the slow hg/gh web viewers
        self.assertNotIn("hg.mozilla.org", html_text)
        self.assertNotIn("github.com", html_text)

    def test_codeview_without_evidence_is_searchfox_only(self):
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=None):
            rv = self.client.get("/codeview.html?uuid=x&filename=a/b.cpp")
        self.assertEqual(rv.status_code, 200)
        self.assertIn("https://searchfox.org/firefox-main/source/a/b.cpp", rv.get_data(as_text=True))

    def test_codeview_does_not_pin_to_build_rev(self):
        # searchfox indexes ~tip, not arbitrary build revs, so a rev= must NOT produce a
        # /rev/<build-rev>/ URL (that 500s with "Bad revision"); always use /source/.
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=None):
            rv = self.client.get(
                "/codeview.html?uuid=x&filename=a/b.cpp&rev=cf7befa1fd39&channel=nightly"
            )
        html_text = rv.get_data(as_text=True)
        self.assertIn("https://searchfox.org/firefox-main/source/a/b.cpp", html_text)
        self.assertNotIn("/rev/cf7befa1fd39", html_text)

    def test_codeview_uses_channel_tree_at_tip_not_build_rev(self):
        # beta channel -> firefox-beta tree; the build rev is NOT pinned (searchfox
        # only indexes ~tip, so /rev/<buildrev>/ 500s "Bad revision") -> /source/ (tip).
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=_evidence()), \
             mock.patch("crashclouseau.agent.patch_extract.fetch_raw_diff", return_value=None):
            rv = self.client.get(
                "/codeview.html?uuid=u-1&filename=dom/Foo.cpp&node=culpritnode1"
                "&line=42&channel=beta&rev=d0d4ceee5e1c"
            )
        self.assertEqual(rv.status_code, 200)
        t = rv.get_data(as_text=True)
        self.assertIn(
            'src="https://searchfox.org/firefox-beta/source/dom/Foo.cpp#line-42"', t,
        )
        self.assertIn(
            'href="https://searchfox.org/firefox-beta/source/dom/Foo.cpp#line-42" target="sf"',
            t,
        )
        self.assertNotIn("/rev/d0d4ceee5e1c", t)   # never pins to the build rev

    _SAMPLE_DIFF = (
        "diff --git a/dom/Foo.cpp b/dom/Foo.cpp\n"
        "--- a/dom/Foo.cpp\n"
        "+++ b/dom/Foo.cpp\n"
        "@@ -40,4 +40,5 @@ void Foo::bar() {\n"
        " context line A\n"
        "-old line\n"
        "+new line one\n"
        "+delete mPtr;\n"
        " context line B\n"
        "diff --git a/other/File.cpp b/other/File.cpp\n"
        "--- a/other/File.cpp\n"
        "+++ b/other/File.cpp\n"
        "@@ -1 +1 @@\n"
        "-x\n"
        "+y\n"
    )

    def test_file_diff_lines_parses_and_highlights(self):
        from crashclouseau import html
        cited = {("added", 42)}  # the dossier flagged the added line 42 as crash-relevant
        out = html._file_diff_lines(self._SAMPLE_DIFF, "dom/Foo.cpp", cited)
        # only the target file, not other/File.cpp
        self.assertNotIn("y", [d["content"] for d in out])
        self.assertTrue(any(d["kind"] == "hunk" for d in out))
        self.assertTrue(any(d["kind"] == "deleted" and d["content"] == "old line" for d in out))
        self.assertTrue(any(d["kind"] == "context" and d["content"] == "context line A" for d in out))
        added = [d for d in out if d["kind"] == "added"]
        self.assertEqual([d["content"] for d in added], ["new line one", "delete mPtr;"])
        self.assertEqual([d["ln"] for d in added], [41, 42])
        hl = [d for d in out if d["hl"]]
        self.assertEqual(len(hl), 1)                    # only the cited line
        self.assertEqual((hl[0]["content"], hl[0]["ln"]), ("delete mPtr;", 42))
        # two-column (old|new) numbers: added lines have no OLD number, deleted lines
        # have no NEW number, context has both (so the gutters never collide).
        self.assertEqual([(d["old"], d["new"]) for d in added], [(None, 41), (None, 42)])
        deleted = [d for d in out if d["kind"] == "deleted"]
        self.assertEqual([(d["old"], d["new"]) for d in deleted], [(41, None)])
        ctxA = next(d for d in out if d["content"] == "context line A")
        self.assertEqual((ctxA["old"], ctxA["new"]), (40, 40))

    def test_file_diff_lines_no_column_collision(self):
        # Reproduces the GtkCompositorWidget case (2 deleted -> 1 added): the single
        # column used to read 147,148,147,148 (old# of deletions colliding with new# of
        # the addition + following context). With split gutters, deletions carry only an
        # OLD number and the addition/context only a NEW number — no collision.
        from crashclouseau import html
        diff = (
            "diff --git a/w/G.cpp b/w/G.cpp\n--- a/w/G.cpp\n+++ b/w/G.cpp\n"
            "@@ -145,6 +145,5 @@ foo() {\n"
            " ctx145\n ctx146\n"
            "-  if (a && b &&\n-      c) {\n"
            "+  if (a) {\n"
            " ctx148\n"
        )
        out = html._file_diff_lines(diff, "w/G.cpp", set())
        dels = [(d["old"], d["new"]) for d in out if d["kind"] == "deleted"]
        adds = [(d["old"], d["new"]) for d in out if d["kind"] == "added"]
        self.assertEqual(dels, [(147, None), (148, None)])   # old-file numbers only
        self.assertEqual(adds, [(None, 147)])                # new-file number only
        tail = [d for d in out if d["content"] == "ctx148"][0]
        self.assertEqual((tail["old"], tail["new"]), (149, 148))  # new# monotonic: ...147(add),148(ctx)

    def test_codeview_full_file_diff_with_highlight(self):
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=_evidence()), \
             mock.patch("crashclouseau.agent.patch_extract.fetch_raw_diff",
                        return_value=self._SAMPLE_DIFF):
            rv = self.client.get(
                "/codeview.html?uuid=u-1&filename=dom/Foo.cpp&node=culpritnode1"
                "&line=42&channel=nightly"
            )
        t = rv.get_data(as_text=True)
        self.assertIn("new line one", t)   # full-file added line (not crash-relevant)
        self.assertIn("dl-deleted", t)     # full diff shows deletions
        self.assertIn("dl-context", t)     # ...and context
        self.assertIn("dl-hunk", t)        # ...and hunk headers
        self.assertIn("dl-added hl", t)    # the cited line is highlighted
        self.assertNotIn("other/File.cpp", t)  # scoped to the one file

    def test_codeview_full_diff_degrades_to_cited_lines(self):
        # If the changeset diff can't be fetched, fall back to the dossier's cited lines.
        with mock.patch.object(bugzilla_apply, "build_evidence", return_value=_evidence()), \
             mock.patch("crashclouseau.agent.patch_extract.fetch_raw_diff", return_value=None):
            rv = self.client.get(
                "/codeview.html?uuid=u-1&filename=dom/Foo.cpp&node=culpritnode1"
                "&line=42&channel=nightly"
            )
        t = rv.get_data(as_text=True)
        self.assertIn("delete mPtr;", t)   # cited line still shown
        self.assertNotIn("dl-hunk", t)     # but no full-diff hunk headers

    def test_searchfox_tree_by_channel(self):
        self.assertEqual(html._searchfox_tree("nightly"), "firefox-main")
        self.assertEqual(html._searchfox_tree("beta"), "firefox-beta")
        self.assertEqual(html._searchfox_tree("release"), "firefox-release")
        # `aurora` IS beta: Socorro files Developer Edition under it, and DevEdition is built
        # from mozilla-beta (58 of 59 buildids shared with beta since 2026-04-01, identical
        # revisions). It used to land on the default tree as an "unknown channel"; it is not
        # unknown, and a third of the beta population arrives under that label.
        self.assertEqual(html._searchfox_tree("aurora"), "firefox-beta")
        # Each ESR line reads its own tree (searchfox indexes esr115/140/153, probed 2026-09-07);
        # a line it does not index and a genuinely unknown channel both land on the default.
        self.assertEqual(html._searchfox_tree("esr140"), "firefox-esr140")
        self.assertEqual(html._searchfox_tree("esr153"), "firefox-esr153")
        self.assertEqual(html._searchfox_tree("esr115"), "firefox-esr115")
        self.assertEqual(html._searchfox_tree("esr9"), "firefox-main")
        self.assertEqual(html._searchfox_tree("nightly-asan"), "firefox-main")
        self.assertEqual(html._searchfox_tree(None), "firefox-main")

    def test_the_ui_and_the_agent_read_the_same_tree(self):
        """`html._searchfox_tree` and `SearchfoxCtx.repo` must never disagree about which
        searchfox tree a crash belongs to — they were two hand-written maps, and the agent's
        did not exist at all (every beta read went to firefox-main)."""
        from crashclouseau.agent.tools.searchfox_cg import SearchfoxCtx

        for channel in ("nightly", "beta", "aurora", "release", "esr140", "esr153", "esr9", ""):
            ctx = SearchfoxCtx(client=None, channel=channel)
            self.assertEqual(
                searchfox.Repo(ctx.repo).tree, html._searchfox_tree(channel), channel
            )


class TestDraftEvidence(unittest.TestCase):
    """html._draft_evidence + the preserved enter_bug draft (#12)."""

    def test_culprit_matching_changeset(self):
        with mock.patch("crashclouseau.models.Verdict.get_evidence",
                        return_value=_evidence()):
            summary, ni, author = html._draft_evidence("u-1", "culpritnode1")
        self.assertIn("use-after-free of mPtr", summary)
        self.assertIn("Suspected regressor: culpritnode1", summary)
        self.assertEqual(ni, "dev@moz.example")
        self.assertEqual(author, "Dev One <dev@moz.example>")

    def test_non_matching_changeset_no_author(self):
        with mock.patch("crashclouseau.models.Verdict.get_evidence",
                        return_value=_evidence()):
            summary, ni, author = html._draft_evidence("u-1", "otherchangeset")
        self.assertIsNotNone(summary)   # summary still surfaced
        self.assertIsNone(ni)           # but not this changeset's author
        self.assertIsNone(author)

    def test_abstain_is_empty(self):
        with mock.patch("crashclouseau.models.Verdict.get_evidence",
                        return_value=_evidence(verdict="abstain", confidence=10)):
            self.assertEqual(
                html._draft_evidence("u-1", "culpritnode1"), (None, None, None)
            )

    def test_no_verdict_is_empty(self):
        with mock.patch("crashclouseau.models.Verdict.get_evidence", return_value=None):
            self.assertEqual(
                html._draft_evidence("u-1", "culpritnode1"), (None, None, None)
            )

    def test_bug_html_renders_draft_block(self):
        with app.test_request_context("/bug.html"):
            out = render_template(
                "bug.html", uuid="u-1", url="https://bugzilla.mozilla.org/enter_bug.cgi?x=1",
                needinfo="assignee@moz.example", bugdata=[], signature="Foo::bar",
                evidence_summary="Clouseau evidence (confidence high): uaf.",
                culprit_author="Dev One <dev@moz.example>", culprit_ni="dev@moz.example",
            )
        self.assertIn("evidence-draft", out)
        self.assertIn("Clouseau evidence (confidence high): uaf.", out)
        self.assertIn('mailto:dev@moz.example', out)
        self.assertIn('mailto:assignee@moz.example', out)  # existing ni preserved

    def test_bug_html_no_draft_block_when_absent(self):
        with app.test_request_context("/bug.html"):
            out = render_template(
                "bug.html", uuid="u-1", url="https://bugzilla.mozilla.org/enter_bug.cgi?x=1",
                needinfo="", bugdata=[], signature="Foo::bar",
                evidence_summary=None, culprit_author=None, culprit_ni=None,
            )
        self.assertNotIn("evidence-draft", out)


class TestDemangle(unittest.TestCase):
    def test_valid_symbol_demangled(self):
        from crashclouseau import utils
        self.assertEqual(utils.demangle("_ZN3Foo3BarEv"), "Foo::Bar()")
        self.assertEqual(utils.demangle("_Z1fv"), "f()")

    def test_non_symbol_falls_back_unchanged(self):
        from crashclouseau import utils
        self.assertEqual(utils.demangle(""), "")
        self.assertEqual(utils.demangle("A::run"), "A::run")   # already readable
        # off-by-one corrupted mangled id -> cpp_demangle raises -> unchanged
        bad = "_ZN2js8GCMarker27markCurrentColorInParallelEv"
        self.assertEqual(utils.demangle(bad), bad)


if __name__ == "__main__":
    unittest.main()


class TestUiEnvOverride(unittest.TestCase):
    """SHOW_ABSTAIN env override lets a canary surface every triaged crash's panel
    (incl. abstains) for evaluation, without touching the shared config."""

    def test_show_abstain_env_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SHOW_ABSTAIN", None)
            self.assertFalse(config.get_agent_ui()["show_abstain"])  # default off
            os.environ["SHOW_ABSTAIN"] = "1"
            self.assertTrue(config.get_agent_ui()["show_abstain"])
            os.environ["SHOW_ABSTAIN"] = "false"
            self.assertFalse(config.get_agent_ui()["show_abstain"])


class TestLinkify(unittest.TestCase):
    """The panel's free-text fields hyperlink bug/changeset refs, safely (escape first)."""

    def test_bug_and_changeset_and_escaping(self):
        from crashclouseau import linkify
        out = str(linkify("bug 1867743 in fdb65c5972a9 <script>x</script>",
                          "https://hg.mozilla.org/mozilla-central"))
        self.assertIn('href="https://bugzilla.mozilla.org/1867743"', out)
        self.assertIn('/rev?node=fdb65c5972a9"', out)
        self.assertIn("&lt;script&gt;", out)      # HTML escaped, not injected
        self.assertNotIn("<script>", out)

    def test_no_repo_url_leaves_hashes_plain(self):
        from crashclouseau import linkify
        out = str(linkify("bug 42 and abcdef123456", ""))
        self.assertIn("bugzilla.mozilla.org/42", out)
        self.assertNotIn("/rev?node=", out)

    def test_empty(self):
        from crashclouseau import linkify
        self.assertEqual(linkify(None), "")

    def test_backtick_code_becomes_code_tag(self):
        from crashclouseau import linkify
        out = str(linkify("guarded by `ASSERT(textureUnit != -1)` only", ""))
        self.assertIn("<code>ASSERT(textureUnit != -1)</code>", out)

    def test_code_span_escaped_and_exempt_from_rewrites(self):
        from crashclouseau import linkify
        # C++ inside a code span stays literal: -> not turned into an arrow, <T> escaped,
        # and a hash inside code is not link-ified.
        out = str(linkify("see `mHead -> next` and `Foo<T>` and `abcdef123456`",
                          "https://hg.mozilla.org/mozilla-central"))
        self.assertIn("<code>mHead -&gt; next</code>", out)   # literal ->, no arrow
        self.assertNotIn("→", out)
        self.assertIn("<code>Foo&lt;T&gt;</code>", out)
        self.assertIn("<code>abcdef123456</code>", out)       # not a rev link
        self.assertNotIn("/rev?node=abcdef123456", out)

    def test_prose_around_code_still_linkified(self):
        from crashclouseau import linkify
        out = str(linkify("`x` from bug 42 in fdb65c5972a9",
                          "https://hg.mozilla.org/mozilla-central"))
        self.assertIn("<code>x</code>", out)
        self.assertIn("bugzilla.mozilla.org/42", out)
        self.assertIn("/rev?node=fdb65c5972a9", out)

    def test_spaced_arrows_prettified(self):
        from crashclouseau import linkify
        out = str(linkify("A::f -> B::g <- C::h <-> D::i", ""))
        self.assertIn("A::f → B::g ← C::h ↔ D::i", out)
        self.assertNotIn("->", out)
        self.assertNotIn("<-", out)

    def test_cpp_member_access_not_touched(self):
        from crashclouseau import linkify
        out = str(linkify("HidePopover dereferences data->SetInvoker(nullptr)", ""))
        self.assertIn("data-&gt;SetInvoker", out)   # C++ arrow escaped, not converted
        self.assertNotIn("→", out)

    def test_blocks_render_paragraphs_and_lists(self):
        from crashclouseau import linkify_blocks
        out = str(linkify_blocks(
            "`Foo` fails.\n\n1. `a->b` is null <x>.\n2. bug 42\n   continues here.\n\n"
            "- one\n- two\n\nFits `0x0`.", ""))
        self.assertEqual(out.count("<p>"), 2)
        self.assertIn('<ol class="statement"><li><code>a-&gt;b</code> is null &lt;x&gt;.</li>'
                      '<li><a href="https://bugzilla.mozilla.org/42" target="_blank" '
                      'rel="noopener">bug 42</a><br>continues here.</li></ol>', out)
        self.assertIn('<ul class="statement"><li>one</li><li>two</li></ul>', out)
        self.assertTrue(out.endswith("<p>Fits <code>0x0</code>.</p>"))

    def test_a_single_paragraph_renders_as_before(self):
        from crashclouseau import linkify, linkify_blocks
        text = "`x` from bug 42 in fdb65c5972a9 -> y"
        url = "https://hg.mozilla.org/mozilla-central"
        self.assertEqual(str(linkify_blocks(text, url)), "<p>{}</p>".format(linkify(text, url)))
        self.assertEqual(linkify_blocks(None), "")

    def test_blocks_match_bmo_markdown(self):
        """BMO /rest/bug/comment/render fixtures, with newlines removed and our list class."""
        from crashclouseau import linkify_blocks
        ol, ul = '<ol class="statement"', '<ul class="statement"'
        cases = {
            # Blank lines between items keep one (loose) list.
            "1. First\n\n2. Second\n\n3. Third":
                ol + "><li><p>First</p></li><li><p>Second</p></li><li><p>Third</p></li></ol>",
            "1. a\n\n   more a\n\n2. b":
                ol + "><li><p>a</p><p>more a</p></li><li><p>b</p></li></ol>",
            # A paragraph splits the list; the next marker sets the new start number.
            "1. a\n\nmiddle\n\n2. b":
                ol + "><li>a</li></ol><p>middle</p>" + ol + ' start="2"><li>b</li></ol>',
            "1) a\n2. b": ol + "><li>a</li></ol>" + ol + ' start="2"><li>b</li></ol>',
            # Only a bullet or an ordered list starting at 1 interrupts a paragraph.
            "Summary:\n1. a\n2. b": '<p>Summary:</p>' + ol + "><li>a</li><li>b</li></ol>",
            "Landed in\n2026. Later text": "<p>Landed in<br>2026. Later text</p>",
            "- Landed in\n  2026. Later text": ul + "><li>Landed in<br>2026. Later text</li></ul>",
            # An unindented marker of another type starts a new list (CommonMark 302).
            "- Landed in\n2026. Later text":
                ul + "><li>Landed in</li></ul>" + ol + ' start="2026"><li>Later text</li></ol>',
            "1. a\ncontinued\n2. b": ol + "><li>a<br>continued</li><li>b</li></ol>",
            "1. a\n   - sub1\n   - sub2\n2. b":
                ol + "><li>a" + ul + "><li>sub1</li><li>sub2</li></ul></li><li>b</li></ol>",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(str(linkify_blocks(text, "")), expected)

    def test_only_changeset_hashes_link_to_revisions(self):
        from crashclouseau import linkify
        url = "https://hg.mozilla.org/mozilla-central"
        out = str(linkify("since build 20260807200652, crash edf4f57a-7820-4f0d-8c9e-e56600261004, "
                          "fault at 0x7ff6fb034c43, run abcdef0123456", url))
        self.assertNotIn("/rev?node=", out)
        full = "85ddbfbd3a62" + "0" * 28
        out = str(linkify("85ddbfbd3a62 relands {}.".format(full), url))
        self.assertIn('/rev?node=85ddbfbd3a62"', out)
        self.assertIn('/rev?node={}"'.format(full), out)

    def test_bug_links_keep_their_text(self):
        from crashclouseau import linkify
        self.assertIn('rel="noopener">Bug 42</a> added', str(linkify("Bug 42 added", "")))

    def test_a_list_can_follow_a_line_without_a_blank_line(self):
        from crashclouseau import linkify_blocks
        out = str(linkify_blocks("Summary:\n1. a\n2. b", ""))
        self.assertEqual(out, '<p>Summary:</p><ol class="statement"><li>a</li><li>b</li></ol>')

    def test_expert_reason_links_hash_and_bug(self):
        from crashclouseau import linkify
        out = str(linkify("authored candidate 1404f5a62772 (bug 2014622)",
                          "https://hg.mozilla.org/mozilla-central"))
        self.assertIn("/rev?node=1404f5a62772", out)
        self.assertIn("bugzilla.mozilla.org/2014622", out)


class TestReportsIndexBadges(unittest.TestCase):
    """The reports index badges culprit/lead always; abstain only in show_abstain mode."""

    def _render(self, verdict, show_abstain):
        from flask import render_template
        sigs = [("Sig::A", {"uuids": [("uuid-x", 5)], "number": 1, "installs": 1, "url": "#"})]
        with app.test_request_context():
            return render_template(
                "reports.html", buildids="{}",
                products={"Firefox": {"nightly": [["20260101000000", "1.0"]]}},
                selected_product="Firefox", selected_channel="nightly",
                selected_bid="20260101000000", signatures=sigs,
                verdicts={"uuid-x": {"verdict": verdict, "confidence": 20}},
                show_abstain=show_abstain, colors={5: "#eee"},
            )

    def test_abstain_badge_only_when_show_abstain(self):
        self.assertIn(">abstain</span>", self._render("abstain", True))
        self.assertNotIn(">abstain</span>", self._render("abstain", False))

    def test_lead_and_culprit_always_badged(self):
        self.assertIn(">lead</span>", self._render("lead", False))
        self.assertIn(">culprit</span>", self._render("culprit", False))


class _FakeBZResponse:
    """A `requests` response as `_bugzilla_user` uses it: `.json()` + `.raise_for_status()`."""

    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http {}".format(self.status_code))


class TestBugPreview(unittest.TestCase):
    """report_bug.build_bug_preview & helpers: recreate the Socorro crash comment locally
    and resolve the target product::component from the regressor (fallback = the author's
    recent patches' most frequent P::C)."""

    def setUp(self):
        fixes = mock.patch.object(report_bug, "_recent_fixes", return_value=50)
        fixes.start()
        self.addCleanup(fixes.stop)

    def _stack3(self):
        return {"frames": [
            {"stackpos": 0, "function": "Foo::bar", "filename": "dom/Foo.cpp", "line": 51,
             "module": "xul.dll"},
            {"stackpos": 1, "function": "os_unfair_lock", "filename": "", "line": 0,
             "module": "libsystem_platform.dylib",
             "original": "os_unfair_lock (in libsystem_platform.dylib)"},
            {"stackpos": 2, "function": "Baz::qux", "filename": "gfx/Baz.cpp", "line": -1,
             "module": "xul.dll"},
        ]}

    def test_build_frames_block_format(self):
        c = report_bug.build_frames_block(self._stack3())
        self.assertIn("Top 3 frames:", c)
        # Fenced, because BMO renders comments as markdown and would mangle C++ otherwise.
        self.assertIn("```", c)
        # Socorro's column order: stackpos, module, function, file:line.
        self.assertIn("0  xul.dll  Foo::bar  dom/Foo.cpp:51", c)
        self.assertIn("1  libsystem_platform.dylib  os_unfair_lock", c)  # no file
        self.assertIn("2  xul.dll  Baz::qux  gfx/Baz.cpp", c)  # line -1 dropped, file kept

    def test_build_frames_block_caps_frames(self):
        c = report_bug.build_frames_block(self._stack3(), max_frames=2)
        self.assertIn("Top 2 frames:", c)
        self.assertIn("1  libsystem_platform.dylib  os_unfair_lock", c)
        self.assertNotIn("Baz::qux", c)

    def test_build_frames_block_truncates_long_function(self):
        # A heavily-templated signature is cut at Socorro's width so one frame stays one
        # line; the file:line still follows it.
        fn = "mozilla::Foo<" + "T" * 200 + ">::bar()"
        stack = {"frames": [{"stackpos": 0, "function": fn, "filename": "a.cpp",
                             "line": 3, "module": "xul.dll"}]}
        c = report_bug.build_frames_block(stack)
        self.assertIn("...", c)
        self.assertIn("a.cpp:3", c)
        self.assertNotIn("T" * 100, c)

    def test_build_frames_block_falls_back_to_original(self):
        # No symbols at all -> Socorro's raw frame text, rather than an empty line.
        stack = {"frames": [{"stackpos": 0, "function": "", "filename": "", "line": 0,
                             "module": "", "original": "0x7ffd (in unknown)"}]}
        self.assertIn("0  0x7ffd (in unknown)", report_bug.build_frames_block(stack))

    def test_build_reason_block_moz_crash(self):
        b = report_bug.build_reason_block({"moz_crash_reason": "not implemented: no wipe",
                                           "reason": "SIGSEGV", "address": "0x0"})
        # A panic/MOZ_CRASH gets the hand-filed heading and its own text wins over the
        # OS-level reason.
        self.assertTrue(b.startswith("MOZ_CRASH Reason:"))
        self.assertIn("not implemented: no wipe", b)
        self.assertNotIn("SIGSEGV", b)

    def test_build_reason_block_os_reason_with_address(self):
        b = report_bug.build_reason_block(
            {"reason": "EXCEPTION_ACCESS_VIOLATION_READ", "address": "0x0000000000000000"})
        self.assertTrue(b.startswith("Crash Reason:"))
        self.assertIn("EXCEPTION_ACCESS_VIOLATION_READ at 0x0000000000000000", b)

    def test_build_reason_block_none_when_empty(self):
        self.assertIsNone(report_bug.build_reason_block(None))
        self.assertIsNone(report_bug.build_reason_block({}))
        self.assertIsNone(report_bug.build_reason_block({"reason": "", "address": "0x0"}))

    def test_build_reason_block_ipc_fatal_error_message(self):
        msg = "SessionHistoryInfo with invalid shared state identifier"
        b = report_bug.build_reason_block({
            "moz_crash_reason": "MOZ_CRASH(IPC FatalError in the parent process!)",
            "reason": "EXCEPTION_BREAKPOINT", "ipc_fatal_error_msg": msg})
        self.assertEqual(b, "MOZ_CRASH Reason:\n```\nMOZ_CRASH(IPC FatalError in the parent "
                            "process!)\n```\nIPC FatalError message:\n```\n{}\n```".format(msg))
        b = report_bug.build_reason_block({"reason": "SIGSEGV", "ipc_fatal_error_msg": msg})
        self.assertTrue(b.startswith("Crash Reason:"))
        self.assertTrue(b.endswith("IPC FatalError message:\n```\n{}\n```".format(msg)))
        self.assertEqual(report_bug.build_reason_block({"ipc_fatal_error_msg": msg}),
                         "IPC FatalError message:\n```\n{}\n```".format(msg))
        self.assertIn("ipc_fatal_error_msg", report_bug._REASON_COLUMNS)

    def test_build_stats_sentence(self):
        info = {"channel": "nightly", "version": "155.0a1",
                "buildid": "20260727081724"}
        s = report_bug.build_stats_sentence(True, {"count": 2, "installs": 2}, info)
        self.assertEqual(
            s, "There are 2 crashes (from 2 installations) in nightly 155 "
               "with buildid 20260727081724.")
        # not the only buildid -> "starting with"
        s = report_bug.build_stats_sentence(False, {"count": 2, "installs": 2}, info)
        self.assertIn("starting with buildid 20260727081724.", s)
        # singulars
        self.assertIn("There is 1 crash", report_bug.build_stats_sentence(
            True, {"count": 1, "installs": 1}, info))
        self.assertIn("from 1 installation)", report_bug.build_stats_sentence(
            True, {"count": 4, "installs": 1}, info))
        # a release channel is named by its full version, not channel + major
        self.assertIn(" in 154.0.1 with", report_bug.build_stats_sentence(
            True, {"count": 2, "installs": 2},
            {"channel": "release", "version": "154.0.1", "buildid": "2026"}))
        beta = {"channel": "beta", "version": "159.0b3", "buildid": "2026"}
        self.assertIn(" in beta/DevEdition 159.0b3 with", report_bug.build_stats_sentence(
            True, {"count": 2, "installs": 2}, beta))
        self.assertIn(" in beta 159.0b3 with", report_bug.build_stats_sentence(
            True, {"count": 2, "installs": 2}, dict(beta, product="Fenix")))

    def test_build_stats_sentence_none_without_counts(self):
        self.assertIsNone(report_bug.build_stats_sentence(True, None, {}))
        self.assertIsNone(report_bug.build_stats_sentence(True, {"count": 0}, {}))

    def test_build_code_references(self):
        verdict = {
            "mechanism": {"citations": [
                {"kind": "searchfox", "symbol_id": "A::b",
                 "permalink": "https://searchfox.org/x#1"},
                {"kind": "diff_line", "filename": "a/B.cpp", "line": 9, "node": "abc"},
            ]},
            "consistency": {"citations": [
                # duplicate URL -> emitted once
                {"kind": "searchfox", "symbol_id": "A::b",
                 "permalink": "https://searchfox.org/x#1"},
                # a stack_frame cite is already in the stack block -> not a link
                {"kind": "stack_frame", "filename": "c.cpp", "line": 1, "stackpos": 0},
            ]},
        }
        refs = report_bug.build_code_references(verdict, "nightly")
        self.assertIn("- [A::b](https://searchfox.org/x#1)", refs)
        self.assertIn("- [a/B.cpp:9](https://hg.mozilla.org/mozilla-central/file/abc/"
                      "a/B.cpp#l9)", refs)
        self.assertEqual(refs.count("searchfox.org/x#1"), 1)
        self.assertNotIn("c.cpp", refs)

    def test_build_code_references_renders_a_ref_citation(self):
        # `ref` is the catch-all kind for what the source/history tools read. Without a
        # branch here it was silently absent from the filed bug — the same "the evidence
        # exists but the report doesn't say so" failure the kind was added to stop.
        verdict = {"mechanism": {"citations": [
            {"kind": "ref", "node": "abc", "filename": "a/B.cpp", "line": 9},
            {"kind": "ref", "node": "def456789012"},          # changeset, no file
            {"kind": "ref", "permalink": "https://example.org/x", "symbol_id": "A::b"},
            {"kind": "ref", "content": "-  delete mFoo;"},    # nothing linkable -> skipped
        ]}}
        refs = report_bug.build_code_references(verdict, "nightly")
        self.assertIn("- [a/B.cpp:9](https://hg.mozilla.org/mozilla-central/file/abc/"
                      "a/B.cpp#l9)", refs)
        self.assertIn("- [def456789012](https://hg.mozilla.org/mozilla-central/rev/"
                      "def456789012)", refs)
        self.assertIn("- [A::b](https://example.org/x)", refs)
        self.assertNotIn("delete mFoo", refs)

    def test_ref_with_a_label_not_a_path_links_to_the_changeset(self):
        # `ref` is the catch-all kind, so the model sometimes puts a LABEL where a repo path
        # belongs (prod dossier 4986: "hg-changeset-metadata"). /file/<node>/<label> is a 404
        # in a list whose whole purpose is letting a human check the analysis, so it must
        # fall through to /rev/<node>, which exists.
        refs = report_bug.build_code_references(
            {"consistency": {"citations": [
                {"kind": "ref", "node": "ff789e9f149e", "filename": "hg-changeset-metadata"},
            ]}}, "nightly")
        self.assertIn("- [ff789e9f149e](https://hg.mozilla.org/mozilla-central/rev/"
                      "ff789e9f149e)", refs)
        self.assertNotIn("hg-changeset-metadata", refs)

    def test_build_code_references_caps_and_empties(self):
        self.assertIsNone(report_bug.build_code_references(None, "nightly"))
        self.assertIsNone(report_bug.build_code_references(
            {"mechanism": {"citations": [{"kind": "stack_frame"}]}}, "nightly"))

        def cites(n, off=0):
            return [{"kind": "searchfox", "symbol_id": "s%d" % i,
                     "permalink": "https://searchfox.org/x#%d" % i}
                    for i in range(off, off + n)]

        cap = report_bug._MAX_CODE_REFS
        self.assertEqual(
            report_bug.build_code_references(
                {"mechanism": {"citations": cites(20)}}, "nightly").count("\n- "), cap)
        # The cap holds across BOTH claims, not per-claim: mechanism alone already fills it.
        both = {"mechanism": {"citations": cites(cap)},
                "consistency": {"citations": cites(5, off=cap)}}
        self.assertEqual(
            report_bug.build_code_references(both, "nightly").count("\n- "), cap)

    def test_changeset_links_both_forges(self):
        s = report_bug.changeset_links("74675cc139d9", "nightly", "9d7faea5127c")
        self.assertEqual(
            s,
            "[74675cc139d9](https://hg.mozilla.org/mozilla-central/rev/74675cc139d9) "
            "([gh](https://github.com/mozilla-firefox/firefox/commit/9d7faea5127c))")

    def test_changeset_links_drops_gh_when_unmapped(self):
        # No git counterpart -> hg only, never a dead github link.
        s = report_bug.changeset_links("abc123", "nightly")
        self.assertEqual(s, "[abc123](https://hg.mozilla.org/mozilla-central/rev/abc123)")

    def test_changeset_links_bare_node_without_channel(self):
        # No channel -> no repo to link into; the node still gets named.
        self.assertEqual(report_bug.changeset_links("abc123", None, "g1t"), "abc123")
        self.assertEqual(report_bug.changeset_links("", "nightly", "g1t"), "")

    def test_changeset_links_never_makes_a_request(self):
        # hg's json-rev costs 8-13s; resolving it here made a cold crashstack render take 15s.
        # The sha is resolved once in the worker and passed in, so rendering must not touch hg.
        with mock.patch.object(report_bug.net, "get", side_effect=AssertionError("no hg!")):
            s = report_bug.changeset_links("74675cc139d9", "nightly", "9d7faea5127c")
        self.assertIn("/commit/9d7faea5127c", s)

    def test_build_bug_comment_section_order(self):
        # ONE comment, in the order a triager reads a hand-filed crash bug.
        dossier = {
            "candidate": {"node": "abc123", "bug": 7, "author": "Dev",
                          "git_commit": "g1t"},
            "corroborations": {"candidate_in_pushlog_window": True,
                               # Onset, which belongs with the volume sentence and ahead of the
                               # analysis: a reader decides what a regressor claim is worth by
                               # knowing whether the crash is older than the changeset.
                               "signature_first_seen_ever": "20171028220326",
                               "signature_age_days_ever": 3207.4},
            "skeptic": [{"status": "pass", "claim_ref": "line_match", "note": "exact."}],
            "verdict": {"confidence": "probable", "p_worth_investigating": 0.8,
                        "mechanism": {"statement": "null deref of mFoo", "citations": [
                            {"kind": "searchfox", "symbol_id": "A::b",
                             "permalink": "https://searchfox.org/x#1"}]}},
        }
        info = {"uuid": "u-1", "channel": "nightly", "buildid": "20260727081724"}
        c = report_bug.build_bug_comment(
            info, self._stack3(), dossier,
            details={"reason": "SIGSEGV", "address": "0x0"},
            stats={"count": 2, "installs": 2}, first=True, version="155.0a1",
            needinfo=":dev, can you have a look please?")
        order = [
            "Crash report: https://crash-stats.mozilla.org/report/index/u-1",
            "Crash Reason:",
            "Top 3 frames:",
            "There are 2 crashes",
            "This signature is not new",
            "Clouseau analysis (automated, 80% worth investigating",
            "null deref of mFoo",
            "Suspected regressor: [abc123](", "([gh](", ") (bug 7) by Dev.",
            "Code references:",
            "What the automated skeptic pass checked",
            ":dev, can you have a look please?",
            # Last, so the reader has read the analysis before being told to distrust it.
            "Filed automatically by [Clouseau]",
        ]
        at = [c.find(x) for x in order]
        self.assertNotIn(-1, at, "missing section in {!r}".format(c))
        self.assertEqual(at, sorted(at), "sections out of order")

    def test_code_reference_urls_have_no_spaces_in_the_revision(self):
        """Bug 2061961 shipped this to Bugzilla:

            [servo/components/style/data.rs](https://hg.mozilla.org/mozilla-central/
             file/tip (channel nightly)/servo/components/style/data.rs)

        The revision component was prose. The schema now reduces a citation's node to a
        real revision, so the end of that pipeline produces a link that resolves; asserted
        here rather than only at the schema because this is where the reader sees it."""
        from crashclouseau.agent.schema import RefCitation

        cite = RefCitation(
            kind="ref", node="tip (channel nightly)",
            filename="servo/components/style/data.rs",
        ).model_dump()
        refs = report_bug.build_code_references(
            {"mechanism": {"statement": "m", "citations": [cite]}}, "nightly")
        self.assertIn(
            "(https://hg.mozilla.org/mozilla-central/file/tip/"
            "servo/components/style/data.rs)", refs)
        url = refs[refs.index("](") + 2:refs.rindex(")")]
        self.assertNotIn(" ", url)

    def test_a_citation_whose_node_is_junk_still_links_by_permalink(self):
        # Emptying the node must not lose the reference: the permalink branch takes over.
        from crashclouseau.agent.schema import RefCitation

        cite = RefCitation(
            kind="ref", node="hg-changeset-metadata",
            filename="servo/components/style/data.rs",
            permalink="https://searchfox.org/firefox-main/source/servo/x.rs",
        ).model_dump()
        refs = report_bug.build_code_references(
            {"mechanism": {"statement": "m", "citations": [cite]}}, "nightly")
        self.assertIn("https://searchfox.org/firefox-main/source/servo/x.rs", refs)
        self.assertNotIn("hg-changeset-metadata", refs)

    def test_the_related_bugs_note_sits_before_the_needinfo_ask(self):
        # The filer skips past an open bug only when that bug predates the suspected
        # regressor (bug 1798397, open since 2022, versus a changeset that landed 1375 days
        # later). The reason belongs in the bug, ahead of the ask, so the triager weighing a
        # duplicate reads it first.
        info = {"uuid": "u-1", "channel": "nightly", "buildid": "20260808093004"}
        c = report_bug.build_bug_comment(
            info, self._stack3(), {"candidate": {"node": "n"}, "verdict": {}},
            needinfo=":dev, can you have a look please?", related_bugs=[1798397])
        self.assertLess(c.find("bug 1798397"), c.find(":dev, can you have a look"))
        self.assertIn("Please duplicate if that is wrong.", c)

    def test_the_related_bugs_note_is_absent_by_default(self):
        # Every hand-drafted bug and every page preview goes through here with no related
        # bugs; none of them may grow a dangling "Filed as a new bug rather than a comment on".
        for related in (None, [], [None]):
            with self.subTest(related=related):
                self.assertEqual(report_bug.build_related_bugs_note(related), "")

    def test_the_related_bugs_note_agrees_with_itself_in_the_plural(self):
        one = report_bug.build_related_bugs_note([1798397])
        two = report_bug.build_related_bugs_note([1798397, 1900000])
        self.assertIn("bug 1798397 — which is open", one)
        self.assertIn("it was filed before", one)
        self.assertIn("bug 1798397, bug 1900000 — which are open", two)
        self.assertIn("they were filed before", two)

    def test_an_unknown_landing_date_is_not_reported_as_a_predating_bug(self):
        # The jstutte/2065373 defect: "they were filed before the changeset above landed" is a
        # claim about a date the run never resolved. Saying it anyway is the thing this audit
        # is about — the bug must say which of the two it is.
        note = report_bug.build_related_bugs_note(
            [1798397], landing_unresolved=True, node="60d6dd5b849b")
        self.assertNotIn("filed before", note)
        self.assertIn("we could not resolve when changeset 60d6dd5b849b landed", note)
        self.assertIn("we could not tell whether it is about this regression", note)
        self.assertIn("Please duplicate if it is.", note)

    def test_the_unknown_date_note_agrees_with_itself_in_the_plural(self):
        two = report_bug.build_related_bugs_note(
            [1798397, 1900000], landing_unresolved=True, node="60d6dd5b849b")
        self.assertIn("bug 1798397, bug 1900000 — which are open", two)
        self.assertIn("whether they are about this regression", two)
        self.assertIn("Please duplicate if one of them is.", two)

    def test_the_unknown_date_note_never_invents_a_changeset(self):
        # Defensive rather than witnessed: on the FILING path a candidate with no node never
        # gets this far (`build_bug_preview` returns falsy and the filer skips), so this pins
        # the wording for every other caller of the note.
        note = report_bug.build_related_bugs_note([1798397], landing_unresolved=True)
        self.assertIn("when the changeset above landed", note)
        self.assertNotIn("None", note)

    def test_the_unknown_date_note_is_still_absent_without_related_bugs(self):
        self.assertEqual(
            report_bug.build_related_bugs_note([], landing_unresolved=True, node="n"), "")

    def test_the_bucket_opener_names_the_tracker_and_keeps_the_signature_off_the_bug(self):
        # What replaced the "[meta] tracking bug ... please add it to the tracker" note: a bug
        # beside a tracker is a BUCKET of it (bug 2073349 c1), so the opener says which tracker
        # holds the signature and that this bug blocks it -- and the signature is quoted in the
        # text, because the bug no longer carries it in the field.
        note = report_bug.build_bucket_opener([{"id": 1279293, "keywords": ["meta"]}],
                                              "IPCError-browser | ShutDownKill")
        self.assertTrue(note.startswith("Bucket of bug 1279293, filed without the signature"))
        self.assertIn("`[@ IPCError-browser | ShutDownKill]`", note)
        self.assertIn("This bug blocks the tracker", note)
        self.assertNotIn("please add it to the tracker", note)
        self.assertFalse(hasattr(report_bug, "build_meta_bugs_note"))

    def test_the_bucket_opener_is_absent_by_default(self):
        for metas in (None, [], [None], [{}]):
            with self.subTest(metas=metas):
                self.assertEqual(report_bug.build_bucket_opener(metas, "Foo::Bar"), "")

    def test_the_bucket_opener_agrees_with_itself_in_the_plural(self):
        two = report_bug.build_bucket_opener([{"id": 858032}, {"id": 1279293}], "Foo::Bar")
        self.assertIn("Bucket of bug 858032, bug 1279293, filed without the signature", two)
        self.assertIn("those are the [meta] tracker", two)

    def test_build_bug_comment_drops_empty_sections(self):
        # No reason, no stats, no citations, no needinfo -> no empty headings, no blank runs.
        info = {"uuid": "u-1", "channel": "nightly", "buildid": "1"}
        c = report_bug.build_bug_comment(
            info, self._stack3(), {"candidate": {"node": "n"}, "verdict": {}})
        self.assertNotIn("Reason:", c)
        self.assertNotIn("Code references:", c)
        self.assertNotIn("There are", c)
        self.assertNotIn("\n\n\n", c)

    def test_resolve_pc_uses_regressor_bug(self):
        with mock.patch.object(report_bug, "_bugs_product_component",
                               return_value={123: ("Core", "DOM")}):
            pc = report_bug.resolve_product_component({"bug": 123, "node": "n"}, "nightly")
        self.assertEqual(pc, ("Core", "DOM"))

    def test_resolve_pc_falls_back_to_author_patches(self):
        # Regressor bug unreadable (security) -> most frequent P::C over the author's
        # recent patches' bugs.
        def fake_pc(bugids):
            bugids = list(bugids)
            if bugids == [123]:
                return {}                       # regressor bug unreadable
            return {1: ("Core", "X"), 2: ("Core", "X"), 3: ("Toolkit", "Y")}
        with mock.patch.object(report_bug, "_bugs_product_component", side_effect=fake_pc), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author",
                           return_value=[1, 2, 3]):
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n", "author": "Dev <dev@x.com>"}, "nightly",
                file_components={"stack": ["Core", "X"]})
        self.assertEqual(pc, ("Core", "X"))     # most frequent

    def test_resolve_pc_fallback_tie_prefers_newest(self):
        # A count tie in the author-patches fallback must deterministically pick the
        # NEWEST patch's P::C, independent of _bugs_product_component's (cache-driven)
        # dict order. Here _bugs_product_component returns older-bug-first (as it would if
        # bug 100 were pre-cached), yet the newest bug (150) must win.
        def fake_pc(bugids):
            bugids = list(bugids)
            if bugids == [123]:
                return {}                                  # regressor unreadable
            return {100: ("Core", "DOM"), 150: ("Toolkit", "Y")}  # older-first order
        with mock.patch.object(report_bug, "_bugs_product_component", side_effect=fake_pc), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author",
                           return_value=[150, 100]):        # newest-first
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n", "author": "Dev <dev@x.com>"}, "nightly",
                file_components={"changeset": ["Toolkit", "Y"], "stack": ["Core", "DOM"]})
        self.assertEqual(pc, ("Toolkit", "Y"))             # newest wins the tie

    def test_resolve_pc_refuses_another_applications_component(self):
        # A mozilla-central changeset written FOR a Thunderbird bug is a normal thing — that is
        # most of what MailNews Core is — and inheriting its component drops a Firefox crash on
        # Thunderbird's triage queue. Unresolvable is the right answer: autofile_bug then
        # refuses to file at all, which this module prefers to filing into the wrong component.
        with mock.patch.object(report_bug, "_bugs_product_component",
                               return_value={123: ("MailNews Core", "Networking: Exchange")}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author", return_value=[]):
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n"}, "nightly", "Firefox")
        self.assertEqual(pc, (None, None))

    def test_resolve_pc_drops_foreign_pairs_from_the_author_fallback(self):
        # The fallback tallies the author's recent bugs, and a comm-central-adjacent author's
        # most FREQUENT component is exactly the one that must not win.
        def fake_pc(bugids):
            bugids = list(bugids)
            if bugids == [123]:
                return {}                                  # regressor unreadable
            return {1: ("MailNews Core", "Backend"), 2: ("MailNews Core", "Backend"),
                    3: ("Core", "DOM: Navigation")}
        with mock.patch.object(report_bug, "_bugs_product_component", side_effect=fake_pc), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author",
                           return_value=[1, 2, 3]):
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n", "author": "Dev <dev@x.com>"}, "nightly", "Firefox",
                file_components={"overlap": ["Core", "DOM: Navigation"]})
        self.assertEqual(pc, ("Core", "DOM: Navigation"))

    def _author_fallback(self, candidate, file_components, recent=(1, 2, 3)):
        def fake_pc(bugids):
            bugids = list(bugids)
            if bugids == [123]:
                return {}                                  # regressor unreadable
            return {1: ("Core", "X"), 2: ("Core", "X"), 3: ("Toolkit", "Y")}
        with mock.patch.object(report_bug, "_bugs_product_component", side_effect=fake_pc), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author",
                           return_value=list(recent)) as recent_bugs:
            pc = report_bug.resolve_product_component(
                candidate, "nightly", file_components=file_components)
        return pc, recent_bugs

    def test_resolve_pc_author_fallback_needs_a_matching_file_component(self):
        cand = {"bug": 123, "node": "n", "author": "Dev <dev@x.com>"}
        for fc in (None, {}, {"changeset": ["Toolkit", "Y"], "stack": ["Core", "Z"]}):
            with self.subTest(file_components=fc):
                self.assertEqual(self._author_fallback(cand, fc)[0], (None, None))
        self.assertEqual(self._author_fallback(cand, {"overlap": ["Core", "X"]})[0],
                         ("Core", "X"))

    def test_resolve_pc_author_fallback_reads_the_stored_author_email(self):
        # The local author lookup is empty and `author` contains no email.
        cand = {"bug": 123, "node": "n", "author": "James Teh",
                "author_email": "jteh@mozilla.com"}
        pc, recent_bugs = self._author_fallback(cand, {"stack": ["Core", "X"]})
        self.assertEqual(pc, ("Core", "X"))
        recent_bugs.assert_called_once_with("jteh@mozilla.com", "nightly", name="James Teh")

    def test_resolve_pc_falls_back_to_the_codes_component(self):
        # Regressor bug restricted, no author email: the files say where the code lives.
        with mock.patch.object(report_bug, "_bugs_product_component", return_value={}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}):
            pc = report_bug.resolve_product_component(
                {"bug": 2057112, "node": "n", "author": ""}, "nightly", "Firefox",
                file_components={"overlap": ["Firefox", "Launcher Process"]})
        self.assertEqual(pc, ("Firefox", "Launcher Process"))

    def test_resolve_pc_the_codes_component_beats_a_mismatched_author_tally(self):
        # 2026-09-15: the author's tally said CSS Parsing for a layout/tables crash.
        cand = {"bug": 123, "node": "n", "author": "Dev <dev@x.com>"}
        fc = {"stack": ["Core", "Layout: Tables"], "changeset": ["Core", "Layout: Tables"]}
        self.assertEqual(self._author_fallback(cand, fc)[0], ("Core", "Layout: Tables"))

    def _resolve_with_components(self, regressor_pc, file_components, components, **hints):
        with mock.patch.object(report_bug, "_product_components", side_effect=components.get), \
                mock.patch.object(report_bug, "_bugs_product_component",
                                  return_value={123: regressor_pc}):
            return report_bug.resolve_product_component(
                {"bug": 123}, "beta", "Fenix", file_components=file_components, **hints)

    def test_resolve_pc_leaves_a_closed_regressor_product_for_the_changesets_component(self):
        fc = {"changeset": ["Core", "Audio/Video"], "stack": ["GeckoView", "General"]}
        graveyard = ("Firefox for Android Graveyard", "Audio/Video")
        cases = (
            ({graveyard[0]: set(), "Core": {"Audio/Video"}}, ("Core", "Audio/Video")),
            ({graveyard[0]: set(), "Core": set()}, (None, None)),
            ({}, graveyard),  # Unknown: keep the regressor's pair.
        )
        for components, want in cases:
            with self.subTest(components=components):
                self.assertEqual(self._resolve_with_components(graveyard, fc, components), want)

    def test_resolve_pc_asks_bugzilla_once_per_product_with_the_service_timeout(self):
        from crashclouseau import net
        from crashclouseau.agent import spike_escalation as se
        from tests import REAL_PRODUCT_COMPONENTS

        with mock.patch.object(report_bug, "_product_components", new=REAL_PRODUCT_COMPONENTS), \
                mock.patch.object(se, "_components_of", return_value=None) as components, \
                mock.patch.object(report_bug, "_bugs_product_component",
                                  return_value={123: ("Core", "General")}):
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n"}, "nightly", "Firefox",
                significant_frame={"component": ["Core", "Graphics"], "function": "f"})
        self.assertEqual(pc, ("Core", "Graphics"))
        components.assert_called_once_with("Core", timeout=net.SERVICE_TIMEOUT)

    def test_resolve_pc_skips_a_closed_code_component(self):
        fc = {"overlap": ["Core", "Retired"]}
        for names, want in (({"Audio/Video"}, (None, None)), ({"Retired"}, ("Core", "Retired"))):
            with self.subTest(components=names):
                self.assertEqual(self._resolve_with_components(None, fc, {"Core": names}), want)

    def test_resolve_pc_the_codes_component_needs_overlap_or_agreement(self):
        cand = {"bug": 123, "node": "n", "author": ""}
        for fc in ({"stack": ["Core", "X"]}, {"changeset": ["Core", "X"]},
                   {"stack": ["Core", "X"], "changeset": ["Toolkit", "Y"]}):
            with self.subTest(file_components=fc), \
                    mock.patch.object(report_bug, "_bugs_product_component", return_value={}), \
                    mock.patch("crashclouseau.models.Node.authors_for", return_value={}):
                self.assertEqual(
                    report_bug.resolve_product_component(cand, "nightly", "Firefox",
                                                         file_components=fc), (None, None))

    def test_resolve_pc_the_file_history_replaces_general_only(self):
        fc = {"overlap": ["Firefox for Android", "General"]}
        cases = (({"Firefox for Android": "Accounts and Sync"}, fc,
                  ("Firefox for Android", "Accounts and Sync")),
                 ({"GeckoView": "Media"}, fc, ("Firefox for Android", "General")),
                 (None, fc, ("Firefox for Android", "General")),
                 ({"Firefox for Android": "Accounts and Sync"},
                  {"overlap": ["Firefox for Android", "Downloads"]},
                  ("Firefox for Android", "Downloads")),
                 ({"Firefox for Android": "Accounts and Sync"}, {}, (None, None)))
        for history, file_components, want in cases:
            with self.subTest(history=history, file_components=file_components), \
                    mock.patch.object(report_bug, "_bugs_product_component", return_value={}), \
                    mock.patch("crashclouseau.models.Node.authors_for", return_value={}):
                self.assertEqual(report_bug.resolve_product_component(
                    {"bug": None, "node": "c065adeeac27", "author": ""}, "nightly", "Fenix",
                    file_components=file_components, history_components=history), want)

    def test_resolve_pc_the_significant_frame_refines_general_before_the_history(self):
        def frame(product, component):
            return {"function": "a.B.c", "file": "mobile/android/B.kt",
                    "component": [product, component]}
        general = {"overlap": ["Firefox for Android", "General"]}
        history = {"Firefox for Android": "Downloads"}
        cases = ((frame("Firefox for Android", "WebExtensions"), general,
                  ("Firefox for Android", "WebExtensions")),
                 (frame("GeckoView", "Media"), general, ("Firefox for Android", "Downloads")),
                 (frame("Firefox for Android", "General"), general,
                  ("Firefox for Android", "Downloads")),
                 (frame("Firefox for Android", "WebExtensions"),
                  {"overlap": ["Firefox for Android", "Tabs"]}, ("Firefox for Android", "Tabs")),
                 (frame("Firefox for Android", "WebExtensions"), {}, (None, None)),
                 (None, general, ("Firefox for Android", "Downloads")))
        for significant, file_components, want in cases:
            with self.subTest(significant=significant, file_components=file_components), \
                    mock.patch.object(report_bug, "_bugs_product_component", return_value={}), \
                    mock.patch("crashclouseau.models.Node.authors_for", return_value={}):
                self.assertEqual(report_bug.resolve_product_component(
                    {"bug": None, "node": "c065adeeac27", "author": ""}, "nightly", "Fenix",
                    file_components=file_components, history_components=history,
                    significant_frame=significant), want)

    def test_resolve_pc_the_file_history_refines_a_general_regressor_bug(self):
        with mock.patch.object(report_bug, "_bugs_product_component",
                               return_value={123: ("Firefox for Android", "General")}):
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n", "author": ""}, "nightly", "Fenix",
                history_components={"Firefox for Android": "Downloads"})
        self.assertEqual(pc, ("Firefox for Android", "Downloads"))

    def test_resolve_pc_general_is_the_last_choice_across_products(self):
        # Bug 2098909 fell back to the changeset's component.
        regressor = ("Core Graveyard", "Widget: Android")
        general = ("Firefox for Android", "General")
        ime = ("GeckoView", "IME")
        downloads = ("Firefox for Android", "Downloads")
        files = {"stack": ("GeckoView", "General"), "changeset": general}
        active = {"Core Graveyard": set(), "GeckoView": {"General", "IME"},
                  "Firefox for Android": {"General", "Downloads"}}
        cases = (
            ("history", files, {"history_components": {"GeckoView": "IME"}}, ime),
            ("frame", files, {"significant_frame": {"component": ime}}, ime),
            ("stack", dict(files, stack=ime), {}, ime),
            ("retired history", files, {"history_components": {"GeckoView": "Retired"}}, general),
            ("same-product history first", files,
             {"history_components": {"GeckoView": "IME", "Firefox for Android": "Downloads"}},
             downloads),
        )
        for source, file_components, hints, want in cases:
            with self.subTest(source=source):
                self.assertEqual(self._resolve_with_components(
                    regressor, file_components, active, **hints), want)

    def test_resolve_pc_skips_ineligible_and_unconfirmed_hints(self):
        general = ("Firefox for Android", "General")
        toolkit = ("Toolkit", "Startup and Profile System")
        # Simulate an unread GeckoView list and an excluded Firefox hint.
        active = {"Firefox for Android": {"General"}, "Firefox": {"Tabbed Browser"},
                  "Toolkit": {"Startup and Profile System"}}
        base_calls = [mock.call("Firefox for Android"), mock.call("GeckoView")]
        cases = (({}, general, base_calls),
                 ({"stack": toolkit}, toolkit, [*base_calls, mock.call("Toolkit")]))
        with mock.patch.object(report_bug, "_bugs_product_component",
                               return_value={123: general}), \
                mock.patch.object(report_bug, "_product_components",
                                  side_effect=active.get) as components:
            for files, want, calls in cases:
                with self.subTest(files=files):
                    components.reset_mock()
                    pc = report_bug.resolve_product_component(
                        {"bug": 123}, "nightly", "Fenix", file_components=files,
                        history_components={"Firefox": "Tabbed Browser", "GeckoView": "IME"},
                        significant_frame={"component": ("Core", "General")})
                    self.assertEqual(pc, want)
                    self.assertEqual(components.call_args_list, calls)

    def test_resolve_pc_the_codes_component_is_never_another_applications(self):
        with mock.patch.object(report_bug, "_bugs_product_component", return_value={}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}):
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n", "author": ""}, "nightly", "Firefox",
                file_components={"overlap": ["MailNews Core", "Backend"]})
        self.assertEqual(pc, (None, None))

    def test_resolve_pc_crash_15a9fe82_files_into_launcher_process(self):
        # The real paths: bug 2057112 Part 2's files and the crash's top frames.
        from crashclouseau import bugcomponents
        rules = {"browser/app/winlauncher/": ["Firefox", "Launcher Process"],
                 "dom/ipc/": ["Core", "DOM: Content Processes"],
                 "dom/media/gmp/": ["Core", "Audio/Video: GMP"],
                 "mozglue/": ["Core", "mozglue"]}
        changed = ["browser/app/winlauncher/DllBlocklistInit.cpp",
                   "browser/app/winlauncher/freestanding/DllBlocklist.cpp",
                   "browser/app/winlauncher/freestanding/ModuleLoadFrame.cpp",
                   "dom/ipc/PContent.ipdl", "dom/media/gmp/GMPPlatform.h",
                   "mozglue/misc/NativeNt.h"]
        stack = ["browser/app/winlauncher/freestanding/SafeThreadLocal.h",
                 "browser/app/winlauncher/freestanding/DllBlocklist.cpp"]
        fc = bugcomponents.file_components(changed, stack, rules)
        with mock.patch.object(report_bug, "_bugs_product_component", return_value={}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}):
            pc = report_bug.resolve_product_component(
                {"bug": 2057112, "node": "e6d5a7a65cc6", "author": "David Parks"}, "nightly",
                "Firefox", file_components=fc)
        self.assertEqual(pc, ("Firefox", "Launcher Process"))

    def test_resolve_pc_with_no_crash_product_exempts_nobody(self):
        # The gate must not be switchable off by an absent product (page previews and old
        # dossiers both reach here without one).
        with mock.patch.object(report_bug, "_bugs_product_component",
                               return_value={123: ("Thunderbird", "General")}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author", return_value=[]):
            self.assertEqual(
                report_bug.resolve_product_component({"bug": 123, "node": "n"}, "nightly"),
                (None, None))

    def test_the_other_app_note_cross_references_the_bug_it_filed_past(self):
        note = report_bug.build_other_app_bugs_note(
            [{"id": 2057980, "product": "MailNews Core"}])
        self.assertIn("bug 2057980 references this signature too", note)
        self.assertIn("it is filed in MailNews Core", note)
        self.assertIn("please duplicate if it is the same defect", note)

    def test_the_other_app_note_is_absent_by_default(self):
        # Every page preview and every hand-drafted bug comes through here with none.
        for other in (None, [], [None], [{}]):
            with self.subTest(other=other):
                self.assertEqual(report_bug.build_other_app_bugs_note(other), "")

    def test_the_other_app_note_agrees_with_itself_in_the_plural(self):
        two = report_bug.build_other_app_bugs_note(
            [{"id": 1, "product": "MailNews Core"}, {"id": 2, "product": "SeaMonkey"}])
        self.assertIn("bug 1, bug 2 reference this signature too", two)
        self.assertIn("they are filed in MailNews Core, SeaMonkey", two)
        self.assertIn("other applications", two)

    def test_the_draft_url_keeps_socorros_product_over_a_foreign_one(self):
        # The legacy hand-draft path: Socorro pre-fills the product from the CRASH, and the
        # regressor bug may only refine it, never move it to another application.
        socorro = {"product": ["Firefox"], "component": ["General"], "keywords": ["crash"]}
        foreign = {"bugs": [{"product": "MailNews Core", "component": "Networking: Exchange",
                             "assigned_to": "dev@x.com"}]}
        query = dict(socorro)
        self.assertEqual(report_bug.improve(query, foreign, 123, product="Firefox"), "dev@x.com")
        self.assertEqual((query["product"], query["component"]), (["Firefox"], ["General"]))
        self.assertEqual(query["blocked"], "clouseau,123")      # the rest still happens
        ours = {"bugs": [{"product": "Core", "component": "DOM: Navigation",
                          "assigned_to": "dev@x.com"}]}
        query = dict(socorro)
        report_bug.improve(query, ours, 123, product="Firefox")
        self.assertEqual((query["product"], query["component"]), ("Core", "DOM: Navigation"))

    def test_resolve_pc_none_when_unresolvable(self):
        with mock.patch.object(report_bug, "_bugs_product_component", return_value={}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author",
                           return_value=[]):
            pc = report_bug.resolve_product_component(
                {"bug": 123, "node": "n", "author": ""}, "nightly")
        self.assertEqual(pc, (None, None))

    def test_build_bug_preview_none_without_candidate(self):
        ui = {"uuid": "u-1", "signature": "S", "channel": "nightly"}
        self.assertIsNone(report_bug.build_bug_preview(ui, self._stack3(), None))
        self.assertIsNone(report_bug.build_bug_preview(ui, self._stack3(), {"candidate": None}))
        self.assertIsNone(
            report_bug.build_bug_preview(ui, self._stack3(), {"candidate": {"bug": 1}}))

    def test_build_bug_preview_passes_the_recorded_component_hints(self):
        ui = {"uuid": "u-1", "signature": "Foo::bar", "channel": "nightly",
              "buildid": "20260727081724", "product": "Fenix"}
        fc = {"stack": ["Core", "Disability Access APIs"]}
        history = {"Firefox for Android": "Downloads"}
        frame = {"function": "a.B.c", "file": "mobile/android/B.kt",
                 "component": ["Firefox for Android", "Tabs"]}
        dossier = {"candidate": {"node": "n", "bug": 1},
                   "corroborations": {"file_components": fc, "history_components": history,
                                      "significant_frame": frame},
                   "verdict": {"product": "Firefox for Android", "component": "Media"}}
        with mock.patch.object(report_bug, "resolve_product_component",
                               return_value=("Core", "Disability Access APIs")) as resolve, \
                mock.patch.object(report_bug, "fetch_crash_reason", return_value={}), \
                mock.patch.object(report_bug, "fetch_signature_stats", return_value=(True, {})), \
                mock.patch("crashclouseau.models.UUID.get_info", return_value={}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}):
            report_bug.build_bug_preview(ui, self._stack3(), dossier)
        resolve.assert_called_once_with(dossier["candidate"], "nightly", "Fenix",
                                        file_components=fc, history_components=history,
                                        significant_frame=frame,
                                        analysis=("Firefox for Android", "Media"))

    def test_build_bug_preview_shape(self):
        ui = {"uuid": "u-1", "signature": "Foo::bar", "channel": "nightly",
              "buildid": "20260727081724"}
        dossier = {
            "candidate": {"node": "n", "bug": 1, "author": "Dev <dev@x.com>",
                          "git_commit": "g1tsha"},
            "corroborations": {"candidate_in_pushlog_window": True},
            "verdict": {"confidence": "high",
                        "mechanism": {"statement": "UAF of mFoo"},
                        "consistency": {"statement": "matches the crash"}},
        }
        # The needinfo targets the regressor author by their BUGZILLA nick, looked up from
        # the author email (here sourced from the hgauthor record of the candidate node).
        with mock.patch.object(report_bug, "resolve_product_component",
                               return_value=("Core", "DOM")), \
                mock.patch.object(report_bug, "fetch_crash_reason",
                                  return_value={"reason": "SIGSEGV"}), \
                mock.patch.object(report_bug, "fetch_signature_stats",
                                  return_value=(True, {"count": 3, "installs": 2})), \
                mock.patch("crashclouseau.models.UUID.get_info",
                           return_value={"version": "155.0a1"}), \
                mock.patch("crashclouseau.models.Node.authors_for",
                           return_value={"n": {"nick": "hgnick", "real": "Dev",
                                               "email": "dev@x.com"}}), \
                mock.patch.object(report_bug, "_bugzilla_user",
                                  return_value={"exists": True, "nick": "bznick"}) as bz:
            prev = report_bug.build_bug_preview(ui, self._stack3(), dossier)
        self.assertEqual(prev["title"], "Crash in [@ Foo::bar]")
        self.assertEqual((prev["product"], prev["component"]), ("Core", "DOM"))
        # ONE comment carrying every section -- no separate description/explanation.
        self.assertNotIn("explanation", prev)
        c = prev["comment"]
        self.assertIn("Top 3 frames:", c)
        self.assertIn("Crash Reason:", c)
        self.assertIn("There are 3 crashes (from 2 installations) in nightly 155", c)
        self.assertIn("UAF of mFoo", c)
        self.assertIn("Suspected regressor: [n](", c)
        self.assertIn("/commit/g1tsha)) (bug 1)", c)
        self.assertIn(":bznick, can you have a look please?", c)
        # the Bugzilla nick wins over the hg nick, and it's looked up from the email
        self.assertEqual(prev["needinfo"], ":bznick, can you have a look please?")
        # the flag needs an address, not a display nick
        self.assertEqual(prev["needinfo_email"], "dev@x.com")
        self.assertEqual({c.args for c in bz.call_args_list}, {("dev@x.com",)})
        # Metadata a create_bug is REJECTED without, plus what a hand-filed crash bug carries.
        self.assertEqual(prev["version"], "Trunk")          # nightly
        self.assertEqual(prev["type"], "defect")
        self.assertEqual(prev["keywords"], ["crash", "regression"])
        self.assertEqual(prev["cf_crash_signature"], "[@ Foo::bar]")
        # The tracking bug, and ONLY that: linking the regressor here as well asserted the same
        # thing twice, one of them backwards (that bug 1 cannot be closed until this crash is).
        self.assertEqual(prev["blocked"], ["clouseau"])
        # The regression relation BMO's own tooling reads, under the same gate as the keyword:
        # this candidate IS in the build's pushlog window.
        self.assertEqual(prev["regressed_by"], [1])

    def test_build_bug_preview_version_off_nightly(self):
        """`Trunk` is only right for nightly; every product also has `unspecified`, whereas a
        "Firefox NNN" value may not be active in the product we resolved."""
        self.assertEqual(report_bug._bug_version("nightly"), "Trunk")
        self.assertEqual(report_bug._bug_version("Nightly"), "Trunk")
        self.assertEqual(report_bug._bug_version("beta"), "unspecified")
        self.assertEqual(report_bug._bug_version(""), "unspecified")
        self.assertEqual(report_bug._bug_version(None), "unspecified")

    def test_build_bug_preview_blocked_without_a_regressor_bug(self):
        ui = {"uuid": "u-1", "signature": "Foo::bar", "channel": "nightly",
              "buildid": "20260727081724"}
        dossier = {"candidate": {"node": "n", "author": "Dev <dev@x.com>"},
                   "verdict": {"confidence": "medium"}}
        with mock.patch.object(report_bug, "resolve_product_component",
                               return_value=("Core", "DOM")), \
                mock.patch.object(report_bug, "fetch_crash_reason", return_value={}), \
                mock.patch.object(report_bug, "fetch_signature_stats",
                                  return_value=(True, {})), \
                mock.patch("crashclouseau.models.UUID.get_info", return_value={}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch.object(report_bug, "_bugzilla_user",
                                  return_value={"exists": True, "nick": ""}):
            prev = report_bug.build_bug_preview(ui, self._stack3(), dossier)
        self.assertEqual(prev["blocked"], ["clouseau"])
        self.assertEqual(prev["regressed_by"], [])

    def test_build_bug_preview_claims_nothing_outside_the_pushlog_window(self):
        """Bug 2062119's candidate was a changeset from 2022. The structured claims -- the
        `regression` keyword, the blocks link and now `regressed_by` -- all hang off ONE gate, so
        a candidate the pipeline has no recency evidence for stays in the prose alone."""
        ui = {"uuid": "u-1", "signature": "Foo::bar", "channel": "nightly",
              "buildid": "20260727081724"}
        base = {"candidate": {"node": "n", "bug": 1, "author": "Dev <dev@x.com>"},
                "verdict": {"confidence": "high"}}
        for corrob in ({"candidate_in_pushlog_window": False}, {}, None):
            with self.subTest(corrob=corrob), \
                    mock.patch.object(report_bug, "resolve_product_component",
                                      return_value=("Core", "DOM")), \
                    mock.patch.object(report_bug, "fetch_crash_reason", return_value={}), \
                    mock.patch.object(report_bug, "fetch_signature_stats",
                                      return_value=(True, {})), \
                    mock.patch("crashclouseau.models.UUID.get_info", return_value={}), \
                    mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                    mock.patch.object(report_bug, "_bugzilla_user",
                                      return_value={"exists": True, "nick": ""}):
                prev = report_bug.build_bug_preview(
                    ui, self._stack3(), dict(base, corroborations=corrob))
            self.assertEqual(prev["regressed_by"], [])
            self.assertEqual(prev["blocked"], ["clouseau"])
            self.assertEqual(prev["keywords"], ["crash"])

    def test_needinfo_person_uses_the_bugzilla_account(self):
        # email/name from the hgauthor record; the ACCOUNT and its nick from Bugzilla. The
        # hg address here IS a login, so rung 1 answers and no bug is read.
        with mock.patch("crashclouseau.models.Node.authors_for",
                        return_value={"n": {"nick": "hgnick", "real": "Dev", "email": "d@x"}}), \
                mock.patch.object(report_bug, "_bugzilla_user",
                                  return_value={"exists": True, "nick": "stransky"}) as bz:
            p = report_bug._needinfo_person({"node": "n", "author": "Ignored <i@x>"}, "nightly")
        self.assertEqual(p["nick"], "stransky")   # bugzilla nick, NOT the hg "hgnick"
        self.assertEqual(p["account"], "d@x")     # the login the flag will name
        bz.assert_called_once_with("d@x")
        # no DB record, and the address is nobody on BMO with no bug to fall back to ->
        # name/email still describe the human for the PROSE, but there is no account, so
        # nothing goes in the flag.
        with mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch.object(report_bug, "_bugzilla_user",
                                  return_value={"exists": False, "nick": ""}):
            p = report_bug._needinfo_person(
                {"author": "Real Name <real@x.com>"}, "nightly")
        self.assertEqual((p["nick"], p["name"], p["email"]), ("", "Real Name", "real@x.com"))
        self.assertEqual(p["account"], "")

    def test_needinfo_person_refuses_a_bot_author(self):
        """A robot is never asked to investigate its own crash -- no flag AND no prose. 0 of
        the 51 needinfos our filings have set is affected; this closes the hg-author side,
        `_match_author` closes the account side."""
        with mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch.object(report_bug, "_bugzilla_user") as bz:
            p = report_bug._needinfo_person(
                {"author": "Lando <lando@lando.moz.tools>"}, "nightly")
        self.assertEqual(p, {})
        self.assertIsNone(report_bug._needinfo_line(p))
        bz.assert_not_called()   # refused before any Bugzilla lookup
        # ...and the wrong-direction case: a GitHub privacy address is a HUMAN.
        with mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch.object(report_bug, "_bugzilla_user",
                                  return_value={"exists": False, "nick": ""}):
            p = report_bug._needinfo_person(
                {"author": "Keith Cirkel <keithamus@users.noreply.github.com>"}, "nightly")
        self.assertEqual(p["name"], "Keith Cirkel")

    def test_bugzilla_user_lookup(self):
        """``exists`` is one point: a real account with no nick is NOT the same as no account,
        and only the second may not be put in a needinfo flag. ``askable`` is the other, and
        both of its fields are invisible unless the read is authenticated -- which is why this
        one read carries the API key."""
        report_bug._USER_CACHE.clear()
        reply = {"v": {"users": [{"name": "stransky@x.com", "nick": "stransky",
                                  "can_login": True,
                                  "requests": {"needinfo": {"blocked": False}}}],
                       "faults": []}}
        calls = []

        def fake_get(url, **kw):
            calls.append((url, kw))
            return _FakeBZResponse(reply["v"])

        with mock.patch.object(report_bug.net, "get", fake_get), \
                mock.patch.object(report_bug.config, "get_bugzilla_token", return_value="KEY"):
            u = report_bug._bugzilla_user("stransky@x.com")
            u2 = report_bug._bugzilla_user("stransky@x.com")      # served from cache
        self.assertEqual(u, {"exists": True, "nick": "stransky", "real": "", "askable": True,
                             "moved": False, "last_seen": None})
        self.assertEqual(u2, u)
        self.assertEqual(len(calls), 1)                           # cached: one lookup
        url, kw = calls[0]
        self.assertTrue(url.endswith("/user"), url)
        self.assertEqual(kw["params"]["names"], "stransky@x.com")
        # permissive => an unknown name arrives as a FAULT (200) instead of an exception, which
        # is what makes "no such account" distinguishable from "BMO hiccuped".
        self.assertEqual(kw["params"]["permissive"], 1)
        for field in ("can_login", "requests", "last_seen_date"):
            self.assertIn(field, kw["params"]["include_fields"])
        # Include the API key for account fields hidden from anonymous requests.
        self.assertEqual(kw["headers"]["X-Bugzilla-API-Key"], "KEY")
        # ...and the page-view bound applies here too: net.DEFAULT_TIMEOUT's 60s read half is
        # what took crashstack.html down.
        self.assertEqual(kw["timeout"], report_bug.net.SERVICE_TIMEOUT)

        # A name BMO does not know comes back as a fault: exists False, and the caller must
        # never put it in a flag.
        reply["v"] = {"users": [], "faults": [{"name": "farre@mozilla.com", "error": True}]}
        with mock.patch.object(report_bug.net, "get", fake_get):
            self.assertEqual(report_bug._bugzilla_user("farre@mozilla.com"),
                             {"exists": False, "nick": "", "real": "", "askable": False,
                              "moved": False, "last_seen": None})

        # A real account with NO nick still exists -- the old lookup could not tell these
        # apart, and conflating them is what would drop a usable needinfo.
        reply["v"] = {"users": [{"name": "nonick@x.com", "nick": ""}], "faults": []}
        with mock.patch.object(report_bug.net, "get", fake_get):
            self.assertEqual(report_bug._bugzilla_user("nonick@x.com"),
                             {"exists": True, "nick": "", "real": "", "askable": True,
                              "moved": False, "last_seen": None})

        # No token -> no header at all (a BOGUS key is a hard 400/code 306), and the fields it
        # would have carried are simply absent, which must read as "askable" -- see below.
        report_bug._USER_CACHE.clear()
        calls.clear()
        with mock.patch.object(report_bug.net, "get", fake_get), \
                mock.patch.object(report_bug.config, "get_bugzilla_token", return_value=""):
            report_bug._bugzilla_user("nonick@x.com")
        self.assertIsNone(calls[0][1]["headers"])

        self.assertEqual(report_bug._bugzilla_user(""),
                         {"exists": False, "nick": "", "real": "", "askable": False})
        report_bug._USER_CACHE.clear()

    def test_an_account_bmo_refuses_to_needinfo_is_not_askable(self):
        """BMO rejects the flag for an account that EXISTS, for two unrelated reasons, and the
        create's retry then drops the flag and files anyway -- so the comment asked a nick and
        nobody was notified. Measured over the 61 bugs filed since 2026-08-05: of the 4 that
        set no needinfo, 3 were this, one per reason and one repeat (`:jgilbert` disabled,
        `:tschuster` and `:bvandersloot` blocked). `can_login` alone catches 1 of the 3."""
        cases = [
            ("account disabled -- the person left", {"can_login": False}, False),
            ("not accepting needinfo (away, ...)",
             {"can_login": True, "requests": {"needinfo": {"blocked": True}}}, False),
            ("live account", {"can_login": True,
                              "requests": {"needinfo": {"blocked": False}}}, True),
            # The polarity that keeps a token-less environment working: no field means unknown,
            # and unknown means askable. Reading absence as "no" would stop every needinfo.
            ("fields absent (no token)", {}, True),
        ]
        for label, extra, expected in cases:
            with self.subTest(label):
                report_bug._USER_CACHE.clear()
                payload = {"users": [dict({"name": "x@y.z", "nick": "n"}, **extra)],
                           "faults": []}
                with mock.patch.object(report_bug.net, "get",
                                       lambda url, **kw: _FakeBZResponse(payload)):
                    u = report_bug._bugzilla_user("x@y.z")
                self.assertEqual(u["askable"], expected, u)
                self.assertIs(report_bug._askable(u), expected)
        # A dict that predates the key at all (any caller stubbing this out) stays askable.
        self.assertTrue(report_bug._askable({"exists": True, "nick": "n"}))
        report_bug._USER_CACHE.clear()

    def test_a_requestee_bmo_would_refuse_is_not_asked_in_prose_either(self):
        """bug 2065156, reported by :egubler: we asked `:jgilbert, can you have a look please?`
        for an account that had been disabled, so no flag was set and nobody was notified. The
        ask has to go with the flag -- the comment still credits the author on its "Starting
        point" line, so nothing is lost by the silence."""
        report_bug._USER_CACHE.clear()
        known = {"jgilbert@mozilla.com": {"exists": True, "nick": "jgilbert",
                                          "askable": False}}
        with mock.patch.object(report_bug, "_bugzilla_user",
                               lambda e: known.get(e, {"exists": False, "nick": "",
                                                       "askable": False})), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author", return_value=[]):
            person = report_bug._needinfo_person(
                {"node": "n", "author": "Kelsey Gilbert <jgilbert@mozilla.com>",
                 "author_email": "jgilbert@mozilla.com"}, "nightly")
        self.assertEqual(person, {})
        self.assertIsNone(report_bug._needinfo_line(person))
        # ...and the preview therefore sends no requestee, so the create is never rejected.
        self.assertEqual((person or {}).get("account") or "", "")

    def test_an_unknown_account_still_gets_the_plain_name_ask(self):
        """The other branch, and it must NOT change: when the hg address is simply not a
        Bugzilla account (bug 2066201) the prose names the human anyway so a triager can set
        the flag in one click. Only a requestee BMO REFUSES loses its ask line."""
        report_bug._USER_CACHE.clear()
        with mock.patch.object(report_bug, "_bugzilla_user",
                               return_value={"exists": False, "nick": "", "askable": False}), \
                mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author", return_value=[]):
            person = report_bug._needinfo_person(
                {"node": "n", "author": "Francis McKenzie <fmckenzie@igalia.com>",
                 "author_email": "fmckenzie@igalia.com"}, "nightly")
        self.assertEqual(report_bug._needinfo_line(person),
                         "Francis McKenzie, can you have a look please?")
        self.assertEqual(person["account"], "")

    def test_a_second_live_account_for_the_same_human_wins(self):
        """The ladder keeps going past an unaskable hit: these rungs resolve DIFFERENT
        addresses for the SAME human, so a dead work account can still be followed by a live
        personal one."""
        report_bug._USER_CACHE.clear()
        known = {"gone@mozilla.com": {"exists": True, "nick": "gone", "askable": False},
                 "live@gmail.com": {"exists": True, "nick": "live", "askable": True}}
        with mock.patch.object(report_bug, "_bugzilla_user",
                               lambda e: known.get(e, {"exists": False, "nick": "",
                                                       "askable": False})), \
                mock.patch.object(report_bug, "_bug_people", return_value={
                    7: [{"email": "live@gmail.com", "real": "A Human", "nick": "live"}]}):
            acct = report_bug._needinfo_account({"bug": 7}, "nightly",
                                                "gone@mozilla.com", "A Human")
        self.assertEqual(acct, {"email": "live@gmail.com", "nick": "live", "real": "A Human"})

    def test_bugzilla_user_lookup_failure_is_not_a_missing_user(self):
        """A transport failure must not be read as "no such account" -- that would silently
        drop every needinfo whenever BMO hiccups. Unverified addresses stay usable AND askable;
        the create's own fallback carries the risk."""
        report_bug._USER_CACHE.clear()

        def boom(url, **kw):
            raise RuntimeError("connection reset")

        with mock.patch.object(report_bug.net, "get", boom):
            u = report_bug._bugzilla_user("who@x.com")
        self.assertTrue(u["exists"])
        self.assertTrue(u["unverified"])
        self.assertTrue(report_bug._askable(u))
        self.assertNotIn("who@x.com", report_bug._USER_CACHE)   # not cached: retry later
        report_bug._USER_CACHE.clear()

    def test_needinfo_line_prefers_nick_then_name(self):
        self.assertEqual(report_bug._needinfo_line({"nick": "foo"}),
                         ":foo, can you have a look please?")
        self.assertEqual(report_bug._needinfo_line({"nick": "", "name": "Foo Bar"}),
                         "Foo Bar, can you have a look please?")
        self.assertIsNone(report_bug._needinfo_line({}))
        self.assertIsNone(report_bug._needinfo_line({"nick": "", "name": "", "email": ""}))

    def test_explanation_comment_regressor_only(self):
        # No mechanism -> still names the changeset; nothing at all -> None.
        exp = report_bug._explanation_comment(
            {}, {"node": "abc", "bug": 7},
            corroborations={"candidate_in_pushlog_window": True})
        self.assertIn("Suspected regressor: abc (bug 7)", exp)
        self.assertIsNone(report_bug._explanation_comment({}, {}))

    def test_a_candidate_from_outside_the_window_is_not_called_a_regressor(self):
        # Bug 2062119 named a changeset from 2022-12-13 as the "Suspected regressor" of an
        # August 2026 nightly crash, with the `regression` keyword and a blocks-link, while the
        # run's own skeptic pass was recording "a pre-existing latent race, not a new
        # regression". The reviewer's first reply was "I do not think bug 1768581 is the
        # regressor" -- and then he found the real one and wrote the patches. Ask for that.
        exp = report_bug._explanation_comment(
            {}, {"node": "abc", "bug": 7},
            corroborations={"candidate_in_pushlog_window": False})
        self.assertNotIn("Suspected regressor", exp)
        self.assertIn("Starting point — NOT a suspected cause: abc (bug 7)", exp)
        self.assertIn("did not land in this build's pushlog window", exp)
        self.assertIn("most useful thing you could leave on this bug", exp)

    def test_an_unrecorded_window_never_licenses_the_regression_claim(self):
        # Old dossiers and offline runs carry no flag. An unproven regression claim is the thing
        # being fixed, so silence must read as "no", not as "sure, go ahead".
        for corrob in (None, {}, {"something_else": True}):
            with self.subTest(corrob=corrob):
                exp = report_bug._explanation_comment({}, {"node": "abc"},
                                                      corroborations=corrob)
                self.assertNotIn("Suspected regressor", exp)
                self.assertFalse(report_bug.is_suspected_regression(corrob))

    def test_the_calibrated_number_replaces_the_rung_name(self):
        # "confidence high" reads as "I am sure this is the cause". The number the pipeline
        # actually calibrated is p_worth_investigating, fit at PERSON level.
        exp = report_bug._explanation_comment(
            {"confidence": "high", "p_worth_investigating": 0.9714,
             "mechanism": {"statement": "null deref"}}, {})
        self.assertIn("97% worth investigating", exp)
        self.assertIn("not that the changeset below caused it", exp)
        self.assertNotIn("confidence high", exp)

    def test_no_calibrated_number_claims_nothing(self):
        # Deliberately no fallback to the rung name: with no calibrated figure the honest thing
        # is to say nothing, not to reach for the word that caused the problem.
        exp = report_bug._explanation_comment(
            {"confidence": "high", "mechanism": {"statement": "null deref"}}, {})
        self.assertIn("Clouseau analysis (automated)", exp)
        self.assertNotIn("worth investigating", exp)
        self.assertNotIn("high", exp)

    def test_the_skeptic_review_travels_with_the_bug(self):
        # It already existed, was already on crashstack.html, and was already dropped on the way
        # to Bugzilla -- including the one finding that mattered.
        block = report_bug.build_skeptic_block({"skeptic": [
            {"status": "pass", "claim_ref": "field_offset_match",
             "note": "mMimeService at offset 40 (0x28)."},
            {"status": "unverifiable", "claim_ref": "restyle_invalidation_gap",
             "note": "Could not find or rule out an nsChangeHint."},
            {"status": "pass", "claim_ref": "no_recent_regressor",
             "note": "a pre-existing latent race, not a new regression."},
        ]})
        self.assertIn("no_recent_regressor", block)
        self.assertIn("not a new regression", block)
        # Open questions first: they are what a reader can most usefully close, and the cap
        # must never drop one in favour of a confirmation.
        self.assertLess(block.find("restyle_invalidation_gap"), block.find("field_offset_match"))
        self.assertIn("a `pass` means the check succeeded", block)
        # No open attribute; blank lines delimit the Markdown body.
        self.assertTrue(block.startswith(
            "<details>\n<summary>What the automated skeptic pass checked</summary>\n\n"))
        self.assertTrue(block.endswith("\n\n</details>"))

    def test_the_skeptic_block_is_capped_without_losing_open_questions(self):
        items = [{"status": "pass", "claim_ref": "p{}".format(i)} for i in range(20)]
        items.append({"status": "unverifiable", "claim_ref": "the_open_one"})
        block = report_bug.build_skeptic_block({"skeptic": items})
        self.assertIn("the_open_one", block)
        self.assertEqual(block.count("\n- "), report_bug._MAX_SKEPTIC_ITEMS)

    def test_no_skeptic_findings_means_no_section(self):
        for d in (None, {}, {"skeptic": []}, {"skeptic": ["junk"]}):
            with self.subTest(d=d):
                self.assertEqual(report_bug.build_skeptic_block(d), "")

    def test_a_blind_refutation_travels_with_the_bug(self):
        """The run's strongest contrary finding reached crashstack.html and stopped there. On the
        500-dossier prod snapshot, 27 of 496 runs carried `second_opinion_refuted` and in 27 of 27
        the run's own skeptic had marked at least one claim `pass`."""
        note = report_bug.build_dissent_note({
            "corroborations": {"second_opinion_refuted": True,
                               "second_opinion_clamped_strong": True},
            "second_opinion": {"confidence": "medium",
                               "refutation": "9239a97af457 left the expression unchanged."},
        })
        self.assertIn("evidence against the analysis above", note)
        self.assertIn("none** of the reasoning above", note)
        self.assertIn("9239a97af457 left the expression unchanged.", note)
        self.assertIn("its own confidence in that: medium", note)
        self.assertIn("lowered a band", note)

    def test_a_refutation_with_no_stated_reason_still_says_it_happened(self):
        note = report_bug.build_dissent_note(
            {"corroborations": {"second_opinion_refuted": True}, "second_opinion": {}})
        self.assertIn("cannot explain it.", note)
        self.assertNotIn("lowered a band", note)     # nothing moved, so claim nothing moved

    def test_agreement_is_never_published(self):
        """Measured and rejected, not an omission: 17 of 17 filed bugs in the snapshot carry a
        corroborating second opinion -- entropy zero on the surface that would print it -- and
        BOTH known-wrong filings carry one at confidence `high` restating the very claim a
        reviewer refuted (2065969 RESOLVED/INVALID, and 2065373 itself)."""
        for c in ({"second_opinion_corroborated": True}, {"second_opinion_boosted": True}, {}):
            with self.subTest(c=c):
                self.assertEqual(report_bug.build_dissent_note(
                    {"corroborations": c,
                     "second_opinion": {"corroborates": True, "confidence": "high",
                                        "mechanism": "agrees"}}), "")

    def test_no_dossier_means_no_section(self):
        for d in (None, {}, {"corroborations": None}):
            with self.subTest(d=d):
                self.assertEqual(report_bug.build_dissent_note(d), "")


class TestNeedinfoAccount(unittest.TestCase):
    """Resolving a BUGZILLA login for the regressor's author.

    An hg commit address is not a Bugzilla account. When it is not one, BMO rejects the
    whole `create_bug` (code 51) and the crash gets no bug at all -- which is what happened
    to f6fe186b, whose hg author is `farre@mozilla.com` while the account is
    `afarre@mozilla.com`. The ladder here is the fix: ask the BUGS who the person is.
    """

    def setUp(self):
        report_bug._USER_CACHE.clear()
        report_bug._BUG_CACHE.clear()
        self.addCleanup(report_bug._USER_CACHE.clear)
        self.addCleanup(report_bug._BUG_CACHE.clear)

    @staticmethod
    def _person(email, real, nick="", role="assignee"):
        return {"email": email, "real": real, "nick": nick, "role": role}

    def _resolve(self, candidate, name, user=None, people=None, others=None):
        user = user if user is not None else {"exists": False, "nick": ""}
        with mock.patch.object(report_bug, "_bugzilla_user", return_value=user), \
                mock.patch.object(report_bug, "_bug_people",
                                  side_effect=lambda ids: {b: (people or {}).get(b, [])
                                                           for b in ids}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author",
                           return_value=list(others or [])):
            return report_bug._needinfo_account(
                candidate, "nightly", candidate.get("_email", ""), name)

    def test_the_hg_address_is_used_when_it_is_an_account(self):
        # The common case: one user lookup, no bug read at all.
        with mock.patch.object(report_bug, "_bugzilla_user",
                               return_value={"exists": True, "nick": "jdm",
                                             "real": "Jan de Mooij [:jdm]"}), \
                mock.patch.object(report_bug, "_bug_people") as bp:
            got = report_bug._needinfo_account(
                {"bug": 1, "node": "n"}, "nightly", "jdemooij@mozilla.com", "Jan de Mooij")
        self.assertEqual(got, {"email": "jdemooij@mozilla.com", "nick": "jdm",
                               "real": "Jan de Mooij [:jdm]"})
        bp.assert_not_called()

    def test_the_regressor_bugs_assignee_answers_when_hg_does_not(self):
        # The f6fe186b case, exactly: hg says farre@, BMO says nobody, bug 2042379 says
        # "Andreas Farre [:farre] <afarre@mozilla.com>".
        got = self._resolve(
            {"bug": 2042379, "node": "n", "_email": "farre@mozilla.com"},
            "Andreas Farre",
            people={2042379: [self._person("afarre@mozilla.com",
                                           "Andreas Farre [:farre]", "farre")]})
        self.assertEqual(got, {"email": "afarre@mozilla.com", "nick": "farre",
                               "real": "Andreas Farre [:farre]"})

    def test_a_private_regressor_bug_falls_back_to_another_one(self):
        # A restricted bug is simply ABSENT from a batched read -- here bug 7 returns no
        # people at all -- so we look at the author's other landings, newest first.
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "dev@x.com"}, "Some Dev",
            people={7: [], 9: [self._person("acct@x.com", "Some Dev [:sd]", "sd")]},
            others=[7, 9])
        self.assertEqual(got, {"email": "acct@x.com", "nick": "sd",
                               "real": "Some Dev [:sd]"})

    def test_the_newest_matching_bug_wins(self):
        # The stub deliberately answers in the WRONG order (8 before 9), the way a warm
        # `_BUG_CACHE` would: cache hits come out first. Iterating the response instead of
        # `others` would then pick the older bug, and nothing else in the suite would notice.
        with mock.patch.object(report_bug, "_bugzilla_user",
                               return_value={"exists": False, "nick": ""}), \
                mock.patch.object(report_bug, "_bug_people", return_value={
                    8: [self._person("old@x.com", "Some Dev")],
                    9: [self._person("new@x.com", "Some Dev")]}), \
                mock.patch("crashclouseau.models.Node.recent_bugs_by_author",
                           return_value=[9, 8]):        # newest-first
            got = report_bug._needinfo_account(
                {"bug": 7, "node": "n"}, "nightly", "dev@x.com", "Some Dev")
        self.assertEqual(got["email"], "new@x.com")

    def test_the_sole_assignee_of_the_changesets_own_bug_answers(self):
        """Rung 2b, and it REPLACES a rule that used to read "a different person on the bug is
        never used". Bug 2067059 is why: a 2017 changeset by ``Michael Layzell
        <michael@thelayzells.com>`` is by the person Bugzilla calls ``Nika Layzell [:nika]
        <nika@thelayzells.com>``, so all three keys in `_match_author` miss, no account
        resolved, no needinfo was set, and the comment asked a name she does not use.

        The old rule's premise -- needinfo-ing the wrong human is worse than needinfo-ing
        nobody -- still holds and still guards rung 3 and the two-people case below. What
        changed is the evidence for THIS rung: over prod's own 3,271 (author, bug) pairs whose
        hg address is not a BMO account, sampled at 400, it fires 39 times and 38 name the same
        human. See `report_bug._sole_bug_person`."""
        got = self._resolve(
            {"bug": 1367406, "node": "n", "_email": "michael@thelayzells.com"},
            "Michael Layzell",
            people={1367406: [self._person("nika@thelayzells.com",
                                           "Nika Layzell [:nika]", "nika")]})
        self.assertEqual(got, {"email": "nika@thelayzells.com", "nick": "nika",
                               "real": "Nika Layzell [:nika]"})

    def test_it_does_not_fire_when_the_hg_address_IS_an_account(self):
        # The whole justification for 2b is that there is no identity to preserve. When BMO
        # knows the hg address, that account wins and the bug is never consulted -- otherwise
        # a patch landed on someone else's bug would be reattributed to its assignee.
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "dev@x.com"}, "Some Dev",
            user={"exists": True, "nick": "sd", "real": "Some Dev [:sd]"},
            people={7: [self._person("triager@x.com", "A Triager")]})
        self.assertEqual(got["email"], "dev@x.com")

    def test_two_people_on_the_bug_still_resolves_nobody(self):
        # Measured and refused: taking the assignee when the bug ALSO has a distinct creator is
        # a further 7.7% of the population and 1 in 8 read is the wrong human. With one person
        # the assignee and the creator are the same account, which is its own corroboration.
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "dev@x.com"}, "Some Dev",
            people={7: [self._person("triager@x.com", "A Triager"),
                        self._person("other@x.com", "Someone Else", role="creator")]})
        self.assertEqual(got, {})

    def test_an_unassigned_bugs_reporter_is_not_asked(self):
        # The sole person on an UNASSIGNED bug is whoever reported it -- often a triager or a
        # fuzzer, which is a much weaker inference than the assignee. Free to require: 39 of
        # the 39 cases the rung fires on in the prod sample are assigned.
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "dev@x.com"}, "Some Dev",
            people={7: [self._person("reporter@x.com", "A Reporter", role="creator")]})
        self.assertEqual(got, {})

    def test_a_different_person_on_ANOTHER_bug_is_never_used(self):
        # Rung 3 is untouched by 2b and keeps the strict rule: across the author's OTHER
        # landings the name match is the only thing tying an account to this human.
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "dev@x.com"}, "Some Dev",
            people={7: [], 9: [self._person("triager@x.com", "A Triager")]},
            others=[9])
        self.assertEqual(got, {})

    def test_two_people_who_share_a_surname_are_not_confused(self):
        # prod hgauthors really does hold farre@mozilla.com "Andreas Farre" AND
        # sfarre@mozilla.com "Simon Farre". The guard lives in `_match_author`, which is what
        # rung 3 leans on, and no surname key was ever added to it.
        self.assertIsNone(report_bug._match_author(
            [self._person("afarre@mozilla.com", "Andreas Farre [:farre]", "farre")],
            "Simon Farre", "sfarre@mozilla.com"))

    def test_no_author_name_is_no_longer_a_reason_to_give_up(self):
        # It used to be: with no name there was nothing for `_match_author` to compare. Rung 2b
        # does not read the name at all -- it reads "this address is not an account" and "this
        # bug has exactly one assignee" -- so the 3 of 975 prod hgauthors with no real name are
        # resolvable now.
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "dev@x.com"}, "",
            people={7: [self._person("someone@x.com", "Someone Else")]})
        self.assertEqual(got["email"], "someone@x.com")

    def test_nothing_to_go_on_at_all(self):
        # No address and no name: `_needinfo_account` returns before any rung.
        self.assertEqual(self._resolve({"bug": 7, "node": "n"}, ""), {})

    def test_an_unverifiable_address_yields_to_a_name_verified_account(self):
        """When BMO will not answer the user lookup we do not know whether the hg address is
        a login. A bug-verified account is better evidence than that guess, so the unverified
        address must not short-circuit rungs 2 and 3."""
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "farre@mozilla.com"}, "Andreas Farre",
            user={"exists": True, "nick": "", "unverified": True},
            people={7: [self._person("afarre@mozilla.com", "Andreas Farre [:farre]",
                                     "farre")]})
        self.assertEqual(got["email"], "afarre@mozilla.com")

    def test_an_unverifiable_address_is_still_better_than_nobody(self):
        # ...but if the bugs identify no one, try it anyway: the create drops the flag and
        # keeps the bug if BMO refuses it.
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "maybe@x.com"}, "Some Dev",
            user={"exists": True, "nick": "", "unverified": True})
        self.assertEqual(got, {"email": "maybe@x.com", "nick": "", "real": ""})

    def test_a_known_non_account_is_never_used_as_a_last_resort(self):
        # The difference that matters: BMO SAID this is nobody, so using it would cost the
        # whole bug. Only an unverifiable address gets the benefit of the doubt.
        got = self._resolve({"bug": 7, "node": "n", "_email": "farre@mozilla.com"},
                            "Andreas Farre", user={"exists": False, "nick": ""})
        self.assertEqual(got, {})

    def test_the_nick_matches_an_hg_name_that_is_a_login(self):
        """Measured: hg records some authors' "real name" as their login — `longsonr`,
        whose account is "Robert Longson [:longsonr]". The name key cannot see them; the
        nick key can, and it added 6 points (59% -> 65%) over 189 prod pairs with zero
        cases of it disagreeing with the name key."""
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "longsonr@gmail.com"}, "longsonr",
            people={7: [self._person("longsonr@gmail.com",
                                     "Robert Longson [:longsonr]", "longsonr")]})
        self.assertEqual(got["email"], "longsonr@gmail.com")

    def test_the_same_address_is_conclusive_even_with_a_different_name(self):
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "evilpies@gmail.com"}, "Tom Schuster",
            people={7: [self._person("evilpies@gmail.com",
                                     "Tom S. (please needinfo tschuster)", "evilpies")]})
        self.assertEqual(got["email"], "evilpies@gmail.com")

    def test_a_bare_local_part_across_domains_is_NOT_a_match(self):
        """Deliberately excluded. It would have taken the rate to 74%, but 10 of the 17 it
        adds are `moz-wptsync-bot` (`wptsync@mozilla.com` vs `wptsync@mozilla.bugs`), and we
        must never ask a bot to investigate a crash. Across domains a bare local part is
        also weak evidence that two addresses are one human."""
        got = self._resolve(
            {"bug": 7, "node": "n", "_email": "wptsync@mozilla.com"}, "moz-wptsync-bot",
            people={7: [self._person("wptsync@mozilla.bugs",
                                     "Web Platform Test Sync Bot [:wpt-sync]", "wpt-sync")]})
        self.assertEqual(got, {})

    def test_nothing_resolves_to_no_account(self):
        self.assertEqual(self._resolve({"bug": 7, "node": "n"}, "Nobody Known"), {})
        self.assertEqual(report_bug._needinfo_account({}, "nightly", "", ""), {})

    def test_name_normalisation(self):
        # BMO decorates real_name with the nick; hg does not.
        self.assertEqual(report_bug._norm_name("Andreas Farre [:farre]"), "andreas farre")
        self.assertEqual(report_bug._norm_name("Andreas  Farre"), "andreas farre")
        self.assertEqual(report_bug._norm_name("  Jan de Mooij (:jandem)  "), "jan de mooij")
        self.assertEqual(report_bug._norm_name(None), "")
        # Annotations are not always LAST, and there is often more than one. An end-anchored
        # strip would leave "andreas farre [:farre] (pto until monday)" and match nobody.
        self.assertEqual(report_bug._norm_name("Andreas Farre [:farre] (PTO until Monday)"),
                         "andreas farre")
        self.assertEqual(report_bug._norm_name("[:jandem] Jan de Mooij"), "jan de mooij")
        self.assertEqual(report_bug._norm_name("Foo Bar [:foo][:bar]"), "foo bar")
        # ...but stripping must not merge two people: an exact full-name match still stands
        # between Andreas and Simon.
        self.assertNotEqual(report_bug._norm_name("Andreas Farre [:farre]"),
                            report_bug._norm_name("Simon Farre [:sfarre]"))
        # An empty name must never match another empty name.
        self.assertIsNone(report_bug._match_author([{"real": ""}], ""))
        self.assertIsNone(report_bug._match_author([{"real": ""}], "Dev"))

    def test_match_author_refuses_an_automation_account(self):
        """The measured hole: hg says "Updatebot", which matches nobody, but "Update Bot"
        matches `update-bot@bmo.tld` by name (key 2) and the bare local part `update-bot`
        matches it by nick (key 3) -- verified against bugs 2059609/2059649/2059934/2059935/
        2064449, all filed by that account. Both keys must now decline."""
        bot = {"email": "update-bot@bmo.tld", "real": "Update Bot", "nick": "update-bot"}
        human = {"email": "dev@mozilla.com", "real": "A Dev", "nick": "adev"}
        self.assertIsNone(report_bug._match_author([bot], "Update Bot"))
        self.assertIsNone(report_bug._match_author([bot], "", "update-bot@elsewhere.com"))
        self.assertIsNone(report_bug._match_author([bot], "x", "update-bot@bmo.tld"))
        # the same list still answers for the human on it, by every key
        self.assertEqual(report_bug._match_author([bot, human], "A Dev"), human)
        self.assertEqual(report_bug._match_author([bot, human], "", "dev@mozilla.com"), human)
        self.assertEqual(report_bug._match_author([bot, human], "", "adev@other.com"), human)
        # ...and a GitHub privacy address is a person, not automation.
        gh = {"email": "keithamus@users.noreply.github.com", "real": "Keith Cirkel",
              "nick": "keithamus"}
        self.assertEqual(report_bug._match_author([gh], "Keith Cirkel"), gh)

    def test_bug_people_skips_the_unassigned_placeholder(self):
        got = {}

        class FakeBZ:
            def __init__(self, bugids=None, include_fields=None, bughandler=None,
                         bugdata=None, **kw):
                for b in bugids:
                    bughandler({
                        "id": int(b),
                        "assigned_to_detail": {"email": "nobody@mozilla.org",
                                               "real_name": "Nobody; OK to take it"},
                        "creator_detail": {"email": "filer@x.com", "real_name": "The Filer",
                                           "nick": "filer"},
                    }, bugdata)

            def get_data(self):
                return self

            def wait(self):
                return self

        with mock.patch.object(report_bug, "Bugzilla", FakeBZ):
            got = report_bug._bug_people([11])
        self.assertEqual(got[11], [{"email": "filer@x.com", "real": "The Filer",
                                    "nick": "filer", "role": "creator"}])

    def test_bug_people_caches_the_unreadable_answer_too(self):
        # A security bug never becomes readable; re-asking every preview buys nothing.
        calls = []

        class FakeBZ:
            def __init__(self, bugids=None, **kw):
                calls.append(list(bugids))

            def get_data(self):
                return self

            def wait(self):
                return self

        with mock.patch.object(report_bug, "Bugzilla", FakeBZ):
            self.assertEqual(report_bug._bug_people([2043188]), {2043188: []})
            self.assertEqual(report_bug._bug_people([2043188]), {2043188: []})
        self.assertEqual(len(calls), 1)

    def test_the_request_asks_for_the_base_fields_not_the_detail_companions(self):
        """The one thing a response fake cannot catch, and it was a real bug: asking for
        `assigned_to_detail` returns NOTHING. Bugzilla emits the detail hash as a companion
        of `assigned_to`, and `filter_wants` does not recognise `assigned_to_detail` as a
        token (its prefix branch wants `assigned_to.`, with a dot). Every people-shaped fake
        in this file fabricates the detail fields regardless of what was requested, so only
        an assertion on the REQUEST can pledge this."""
        seen = {}

        class FakeBZ:
            def __init__(self, bugids=None, include_fields=None, bughandler=None,
                         bugdata=None, **kw):
                seen["fields"] = list(include_fields or [])

            def get_data(self):
                return self

            def wait(self):
                return self

        with mock.patch.object(report_bug, "Bugzilla", FakeBZ):
            report_bug._bug_meta([1])
        self.assertIn("assigned_to", seen["fields"])
        self.assertIn("creator", seen["fields"])
        self.assertNotIn("assigned_to_detail", seen["fields"])
        self.assertNotIn("creator_detail", seen["fields"])
        # product/component still come from the same one fetch
        self.assertIn("product", seen["fields"])
        self.assertIn("component", seen["fields"])

    def test_a_lookup_failure_never_raises_and_is_never_cached(self):
        """"Could not ASK" is not "unreadable". Caching a transport failure as an empty
        answer would make one BMO blip permanently blind this process to that bug."""
        calls = []

        class Boom:
            def __init__(self, bugids=None, **kw):
                calls.append(list(bugids))
                raise RuntimeError("bugzilla down")

        with mock.patch.object(report_bug, "Bugzilla", Boom):
            self.assertEqual(report_bug._bug_people([5]), {})
            self.assertEqual(report_bug._BUG_CACHE, {})       # nothing remembered
            self.assertEqual(report_bug._bug_people([5]), {})
        self.assertEqual(len(calls), 2)                        # so it is asked again
