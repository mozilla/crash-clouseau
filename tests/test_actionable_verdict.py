# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.
"""The `actionable` verdict (2026-09-17): a crash worth filing on its own facts.

    DATABASE_URL=sqlite:// REDIS_URL=redis://localhost:6379/0 \
        uv run python -m unittest tests.test_actionable_verdict

Crash 0015b3bf (release, `CheckLogMessage::~CheckLogMessage`, 75-day-old signature, 110
installations) was analysed twice on the same evidence and came out culprit 85 then abstain 25,
because the pipeline had no box for "the mechanism is established, the code has an owner, and no
changeset in the window caused it". These tests pin the third box end to end: what the schema
requires of it, what the gates do with it, what the bug says, and what the filer checks before
posting it -- all affirmative, nothing about what the crash is not.
"""
import os
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

import copy  # noqa: E402
import unittest  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau import bugzilla_apply, report_bug  # noqa: E402
from crashclouseau.agent import orchestrator as orch, triage  # noqa: E402
from crashclouseau.agent.schema import (  # noqa: E402
    AbstainKind,
    Candidate,
    Claim,
    Confidence,
    Decision,
    Dossier,
    SearchfoxCitation,
    StateOrigin,
    Verdict,
    kept_analysis,
    parse_and_validate,
)
from tests.test_autofile import _LANDED, _PREVIEW, _Base, _bug  # noqa: E402
# The module, not its classes: binding a TestCase name here would run its tests twice.
from tests import test_product_wiring as tpw  # noqa: E402
from tests.test_prompt_schema_drift import _quoted_tokens  # noqa: E402
from tests.test_signature_age_gate import _FIRST_SEEN, _SEED, _lead, _seed  # noqa: E402

_SF_DICT = {"kind": "searchfox", "permalink": "https://searchfox.org/x#392",
            "symbol_id": "_ZN7sandbox19InterceptionManager10PatchNtdllE", "repo": "mozilla-central"}
_SF = SearchfoxCitation(**{k: v for k, v in _SF_DICT.items() if k != "kind"})
_MECH = ("`CHECK(thunk_base)` in `sandbox::InterceptionManager::PatchNtdll` (interception.cc:392) "
         "fires when `VirtualAllocEx` fails to commit the thunk region in the new child process")
_FACT = "85 crashes from 77 installations on 155.0.1, at a flat 0.5 per 1000 across four versions"


def _handoff(**over):
    """A model handoff that says `actionable`, as the principal would emit it."""
    obj = {
        "candidate": {"node": "507a4c21a8eb", "bug": 2010557, "author": "Bob Owen"},
        "verdict": {"decision": "actionable", "confidence": "probable",
                    "mechanism": {"statement": _MECH, "citations": [_SF_DICT]},
                    "consistency": {"statement": _FACT, "citations": [_SF_DICT]}},
    }
    for key, value in over.items():
        if value is None:
            obj.pop(key, None)
        else:
            obj[key] = value
    return obj


def _actionable(confidence=Confidence.probable, node="abc123def456", **verdict):
    return Dossier(
        candidate=Candidate(node=node, bug=42, author="Bob Owen") if node else None,
        verdict=Verdict(decision=Decision.actionable, confidence=confidence,
                        mechanism=Claim(statement=_MECH, citations=[_SF]),
                        consistency=Claim(statement=_FACT, citations=[_SF]), **verdict),
    )


class TestWhatTheSchemaRequires(unittest.TestCase):
    def test_a_cited_mechanism_and_an_origin_make_an_actionable_verdict(self):
        d = parse_and_validate(_handoff())
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertEqual(d.verdict.confidence, Confidence.probable)
        self.assertEqual(d.candidate.node, "507a4c21a8eb")
        self.assertIn("CHECK(thunk_base)", d.verdict.mechanism.statement)

    def test_high_is_clamped_to_probable_like_a_lead(self):
        # Actionable verdicts cannot self-assert confidence above `probable`.
        v = parse_and_validate(_handoff(verdict={**_handoff()["verdict"], "confidence": "high"}))
        self.assertEqual(v.verdict.decision, Decision.actionable)
        self.assertEqual(v.verdict.confidence, Confidence.probable)

    def test_without_a_cited_mechanism_there_is_no_actionable_verdict(self):
        verdict = {"decision": "actionable", "confidence": "probable",
                   "consistency": {"statement": _FACT, "citations": [_SF_DICT]}}
        d = parse_and_validate(_handoff(verdict=verdict))
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertEqual(d.verdict.abstain_kind, AbstainKind.pipeline_error)
        # The uncited claim was the whole verdict, so nothing survived to file on.
        self.assertIn("verdict unusable", d.verdict.abstain_reason)

    def test_without_an_origin_it_is_a_pre_existing_abstain_that_keeps_the_mechanism(self):
        # Nobody to route it to is not an error; it is exactly `pre_existing` ("you DID find the
        # mechanism and it is old"), and the page still shows what was found.
        d = parse_and_validate(_handoff(candidate=None))
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertEqual(d.verdict.abstain_kind, AbstainKind.pre_existing)
        self.assertIn("no origin changeset", d.verdict.abstain_reason)
        self.assertIn("CHECK(thunk_base)", d.verdict.mechanism.statement)

    def test_a_stray_abstain_reason_is_dropped_not_fatal(self):
        verdict = {**_handoff()["verdict"], "abstain_reason": "it is old"}
        d = parse_and_validate(_handoff(verdict=verdict))
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertIsNone(d.verdict.abstain_reason)

    def test_a_skeptic_fail_on_the_mechanism_is_noise(self):
        skeptic = [{"claim_ref": "mechanism", "status": "fail",
                    "note": "the cited line is a DCHECK compiled out of release builds",
                    "citations": [_SF_DICT]}]
        d = parse_and_validate(_handoff(skeptic=skeptic))
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertEqual(d.verdict.abstain_kind, AbstainKind.noise)
        self.assertIn("this actionable as noise", d.verdict.abstain_reason)

    def test_a_presence_objection_does_not_bind(self):
        # (1d) as for a lead: "already in the build" is the precondition, not a refutation.
        skeptic = [{"claim_ref": "candidate", "status": "fail",
                    "note": "507a4c21a8eb is already present in this build, so it cannot be new",
                    "citations": [_SF_DICT]}]
        d = parse_and_validate(_handoff(skeptic=skeptic))
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertEqual(d.corroborations["skeptic_presence_unbound"], ["candidate"])

    def test_the_prompt_offers_exactly_the_schemas_decisions(self):
        toks = _quoted_tokens(triage._system_prompt(), "decision")
        self.assertIn("actionable", toks)
        self.assertLessEqual(toks, {d.value for d in Decision})

    def test_the_state_origin_is_read_and_an_unknown_word_is_not_fatal(self):
        for given, want in (("unreachable_unknown", StateOrigin.unreachable_unknown),
                            ("Unreachable-Suspect", StateOrigin.unreachable_suspect),
                            ("impossible", None), (None, None)):
            with self.subTest(given):
                handoff = _handoff()
                handoff["verdict"]["state_origin"] = given
                d = parse_and_validate(handoff)
                self.assertEqual(d.verdict.decision, Decision.actionable)
                self.assertEqual(d.verdict.state_origin, want)

    def test_the_state_origin_survives_a_rebuild_and_a_python_dump(self):
        v = _actionable(state_origin="unreachable_unknown").verdict
        rebuilt = Verdict(decision=Decision.abstain, abstain_reason="r", **kept_analysis(v))
        self.assertEqual(rebuilt.state_origin, StateOrigin.unreachable_unknown)
        self.assertEqual(Verdict.model_validate(v.model_dump()).state_origin,
                         StateOrigin.unreachable_unknown)

    def test_the_prompt_offers_exactly_the_schemas_state_origins(self):
        self.assertEqual(_quoted_tokens(triage._system_prompt(), "state_origin"),
                         {s.value for s in StateOrigin})

    def test_the_origin_is_not_a_last_touch_that_kept_the_behaviour(self):
        prompt = " ".join(triage._system_prompt().split())
        self.assertIn("names only the LAST change to it", prompt)
        self.assertIn("blame the line it replaced (the `-` side of that change's "
                      "`mcp__patch__diff`) at the change's parent", prompt)


class TestWhatTheGatesDoWithIt(unittest.TestCase):
    def test_the_verdict_row_carries_its_own_label_and_the_mechanism(self):
        row = orch._verdict_row(SimpleNamespace(dossier=_actionable()))
        self.assertEqual((row["verdict"], row["confidence"]), ("actionable", 70))
        self.assertIn("CHECK(thunk_base)", row["rationale"])

    def test_no_calibrated_probability_is_read_off_the_regressor_table(self):
        d = _actionable()
        with mock.patch.object(orch.config, "get_agent_calibration",
                               return_value={70: 0.7234, 85: 0.7234}):
            orch._apply_worth_investigating(d, {"channel": "nightly", "product": "Firefox"})
        self.assertIsNone(d.verdict.p_worth_investigating)

    def test_an_origin_that_postdates_the_signature_is_not_the_origin(self):
        # The age gate's sign flips: for a lead a late candidate is a downweight (it may still
        # have made an old crash frequent); for `actionable` the candidate is the ORIGIN and a
        # late one routes the bug off the wrong changeset.
        d = _actionable()
        orch._apply_signature_age_gate(d, _seed(178.0))
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertEqual(d.verdict.abstain_kind, AbstainKind.pre_existing)
        self.assertIn("178 days after", d.verdict.abstain_reason)
        self.assertEqual(d.corroborations["actionable_origin_postdates_signature"], 178.0)
        self.assertNotIn("stale_signature_clamped", d.corroborations)
        self.assertIn("CHECK(thunk_base)", d.verdict.mechanism.statement)

    def test_an_origin_that_predates_the_signature_stands(self):
        d = _actionable()
        orch._apply_signature_age_gate(d, _seed(-4.0))
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertNotIn("actionable_origin_postdates_signature", d.corroborations or {})

    def test_a_fresh_origin_is_recorded_with_its_age(self):
        # The origin predates the first-seen build by 6.5 days; the verdict stays actionable.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(-6.5), "buildid": _FIRST_SEEN})
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertEqual(d.corroborations["actionable_origin_age"],
                         {"landed": "2025-12-25", "days_before_build": 6.5,
                          "predates_signature": True})

    def test_wake_routing_uses_the_unrounded_landing_window(self):
        for landed_after in (-90.01, 0.01):
            with self.subTest(landed_after=landed_after):
                d = _actionable()
                orch._apply_signature_age_gate(d, dict(_seed(landed_after), buildid=_FIRST_SEEN))
                self.assertAlmostEqual(d.corroborations["origin_days_before_build"], -landed_after)
                self.assertFalse(bugzilla_apply._recent_origin(d.model_dump(), 90))

    def test_a_known_landing_can_route_a_wake_without_signature_history(self):
        d = _actionable()
        seed = dict(_seed(-6.5), buildid=_FIRST_SEEN, signature_first_seen_buildid=None)
        orch._apply_signature_age_gate(d, seed)
        self.assertEqual(d.corroborations["origin_days_before_build"], 6.5)
        self.assertNotIn("actionable_origin_age", d.corroborations)
        self.assertTrue(bugzilla_apply._recent_origin(d.model_dump(), 90))

    def test_an_origin_the_signature_was_reported_before_is_not_fresh(self):
        # Three days after the first-seen build is within the age gate's tolerance,
        # but fails the waiver's stricter ordering check.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(3.0), "buildid": "20260110000000"})
        self.assertEqual(d.verdict.decision, Decision.actionable)
        age = d.corroborations["actionable_origin_age"]
        self.assertEqual((age["landed"], age["days_before_build"]), ("2026-01-04", 6.0))
        self.assertFalse(age["predates_signature"])

    def test_every_first_seen_clock_must_agree_the_signature_is_younger(self):
        # An older build in SignatureFirstDate vetoes the windowed ordering.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(-6.5), "buildid": _FIRST_SEEN,
                                           "signature_first_seen_ever": "20251201000000"})
        self.assertFalse(d.corroborations["actionable_origin_age"]["predates_signature"])
        # So does an older build in the unfloored all-channel history.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(-6.5), "buildid": _FIRST_SEEN,
                                           "signature_first_seen_any": "20251201000000"})
        self.assertFalse(d.corroborations["actionable_origin_age"]["predates_signature"])
        # All three first-seen builds postdate the landing.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(-6.5), "buildid": _FIRST_SEEN,
                                           "signature_first_seen_ever": _FIRST_SEEN,
                                           "signature_first_seen_any": _FIRST_SEEN})
        self.assertTrue(d.corroborations["actionable_origin_age"]["predates_signature"])

    def test_an_older_same_crash_sibling_is_recorded_but_is_not_a_clock(self):
        def row(sig, relation, build):
            date = "{}-{}-{}".format(build[:4], build[4:6], build[6:8]) if build else None
            return {"signature": sig, "relation": relation, "first_seen_ever": build,
                    "first_seen_ever_date": date}
        rows = [row("Deeper", "pushed-down", "20100101000000"),
                row("Variant", "frame-variant", "20170101000000"),
                row("Spelling", "spelling", "20140608211132"),
                row("Newer", "frame-variant", "20260105000000"),
                row("Unknown", "frame-variant", None)]
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(-6.5), "buildid": _FIRST_SEEN,
                                           "signature_sibling_reports": {"rows": rows}})
        age = d.corroborations["actionable_origin_age"]
        self.assertTrue(age["predates_signature"])
        self.assertEqual(age["older_sibling"], {"signature": "Spelling",
                                                "first_build": "20140608211132",
                                                "first_date": "2014-06-08"})
        # Ignore pushed-down, newer, and undated siblings.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(-6.5), "buildid": _FIRST_SEEN,
                                           "signature_sibling_reports": {"rows": [
                                               rows[0], rows[3], rows[4]]}})
        self.assertNotIn("older_sibling", d.corroborations["actionable_origin_age"])

    def test_the_origin_age_is_recorded_before_the_gate_returns_and_on_nothing_else(self):
        # Timing is recorded even when the age gate subsequently changes the verdict to abstain.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(178.0), "buildid": "20260701000000"})
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertFalse(d.corroborations["actionable_origin_age"]["predates_signature"])
        # Leads do not get actionable origin timing.
        d = _lead(Confidence.probable)
        orch._apply_signature_age_gate(d, {**_seed(-6.5), "buildid": _FIRST_SEEN})
        self.assertNotIn("actionable_origin_age", d.corroborations or {})
        # A missing crash build date leaves the timing unrecorded.
        d = _actionable()
        orch._apply_signature_age_gate(d, _seed(-6.5))
        self.assertNotIn("actionable_origin_age", d.corroborations or {})

    def test_the_blind_second_opinion_is_not_bought_for_it(self):
        with mock.patch.object(orch.config, "get_agent_second_opinion",
                               return_value={"enabled": True, "min_confidence": 25,
                                             "min_boost_confidence": 50}):
            so, status = orch._maybe_run_second_opinion(
                SimpleNamespace(dossier=_actionable()), _SEED)
        self.assertIsNone(so)
        self.assertEqual(status, "skipped_actionable")


_UI = {"uuid": "u-1", "signature": "logging::CheckLogMessage::~CheckLogMessage",
       "channel": "release", "product": "Firefox", "version": "155.0.1",
       "buildid": "20260903215306"}


def _preview_dossier(**corro):
    return {
        "candidate": {"node": "507a4c21a8eb", "bug": 2010557, "author": "Bob Owen <bob@x.com>",
                      "git_commit": "def44d35"},
        "corroborations": {"candidate_in_pushlog_window": True,
                           "signature_first_seen_ever": "20260621080854",
                           "signature_age_days_ever": 75.0, **corro},
        "verdict": {"decision": "actionable", "confidence": "probable",
                    "mechanism": {"statement": _MECH, "citations": [_SF_DICT]},
                    "consistency": {"statement": _FACT, "citations": [_SF_DICT]}},
    }


def _older_origin_age(**over):
    return {"landed": "2023-08-16", "days_before_build": 30.0, "predates_signature": True,
            "older_sibling": {"signature": "mozilla::EventListenerManager::MarkForCC",
                              "first_build": "20140608211132", "first_date": "2014-06-12"},
            **over}


def _build_preview(dossier, ui=_UI, recent=None, active=True, owner=None, fixes=50,
                   details=None, users=None, onsets=None, **preview_options):
    """Render with stubbed crash counts and recipient lookups; ``users`` overrides
    ``_bugzilla_user`` per address."""
    details = details or {"reason": "EXCEPTION_BREAKPOINT", "address": "0x7ff6fb034c43"}
    found = {"exists": True, "nick": "bobowen"}
    with mock.patch.object(report_bug, "resolve_product_component",
                           return_value=("Core", "Security: Process Sandboxing")), \
            mock.patch.object(report_bug, "fetch_crash_reason", return_value=details), \
            mock.patch.object(report_bug, "fetch_signature_stats",
                              return_value=(False, {"count": 85, "installs": 77})), \
            mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
            mock.patch.object(report_bug, "_bugzilla_user",
                              side_effect=lambda e: (users or {}).get(e, found)), \
            mock.patch.object(report_bug, "fetch_recent_channel_stats", return_value=recent), \
            mock.patch.object(report_bug, "fetch_channel_onsets", return_value=onsets), \
            mock.patch.object(report_bug, "_component_activity", return_value=active), \
            mock.patch.object(report_bug, "_recent_fixes", return_value=fixes), \
            mock.patch.object(report_bug, "_component_triage_owner", return_value=owner):
        return report_bug.build_bug_preview(ui, {"frames": [
            {"stackpos": 0, "function": "logging::LogMessage::~LogMessage()",
             "filename": "security/sandbox/chromium-shim/base/logging.cpp", "line": 101,
             "module": "firefox.exe"}]}, dossier, **preview_options)


# Every phrase the regressor filing uses to say what the crash is NOT, or to hedge a claim this
# bug does not make. Calixte, 2026-09-17: "no need to say what this bug isn't ... just be
# affirmative".
_FORBIDDEN = ("NOT a suspected cause", "did not land", "not a regression", "not new",
              "not a spike", "Suspected regressor", "worth investigating", "Skeptic",
              "not proven end-to-end", "Starting point")


class TestTheBugItFiles(unittest.TestCase):
    def test_the_bug_argues_from_what_is(self):
        p = _build_preview(_preview_dossier())
        c = p["comment"]
        self.assertIn("**This bug looks actionable because:**", c)
        self.assertIn("- " + _MECH, c)
        # Consistency stays in the dossier; the bug gets deterministic age and volume lines.
        self.assertNotIn("- " + _FACT, c)
        self.assertIn("- The failing code comes from [507a4c21a8eb](", c)
        self.assertIn("(bug 2010557) by :bobowen.", c)
        self.assertIn("There are 85 crashes (from 77 installations) in 155.0.1 starting with "
                      "buildid 20260903215306.", c)
        self.assertIn("This signature has been reported since build 20260621080854 (2026-06-21), "
                      "75 days before the build above.", c)
        self.assertIn(":bobowen, can you have a look please?", c)
        self.assertTrue(c.endswith(report_bug._provenance("release")))
        for phrase in _FORBIDDEN:
            self.assertNotIn(phrase, c, phrase)

    def test_a_mechanism_with_a_list_stays_inside_its_bullet(self):
        d = _preview_dossier()
        d["verdict"]["mechanism"]["statement"] = (
            "`A` fails.\n\n1. `B` sets it.\n2. `C` reads it.\n\nFits the fault.")
        c = _build_preview(d)["comment"]
        self.assertIn("- `A` fails.\n\n  1. `B` sets it.\n  2. `C` reads it.\n\n"
                      "  Fits the fault.\n- The failing code comes from [507a4c21a8eb](", c)

    def test_the_sections_come_in_the_reading_order(self):
        c = _build_preview(_preview_dossier())["comment"]
        order = ["Crash report:", "Crash Reason:", "Top 1 frames:", "There are 85 crashes",
                 "has been reported since", "looks actionable because", "The failing code",
                 ":bobowen, can you have a look please?", "Filed automatically"]
        at = [c.find(x) for x in order]
        self.assertNotIn(-1, at, list(zip(order, at)))
        self.assertEqual(at, sorted(at))

    def test_it_claims_no_regression_even_when_the_origin_is_in_the_window(self):
        # `candidate_in_pushlog_window` is True in the fixture on purpose: the window says
        # nothing about a verdict that makes no causal claim.
        p = _build_preview(_preview_dossier())
        self.assertEqual(p["keywords"], ["crash"])
        self.assertEqual(p["regressed_by"], [])
        self.assertEqual(p["blocked"], ["clouseau"])

    def test_release_marks_are_regression_marks_and_stay_off(self):
        p = _build_preview(_preview_dossier())
        self.assertEqual(p["title"], "Crash in [@ logging::CheckLogMessage::~CheckLogMessage]")
        self.assertIsNone(p["tracking_flag"])
        # ...and the routing still comes from the origin, as for a regressor filing.
        self.assertEqual((p["product"], p["component"]), ("Core", "Security: Process Sandboxing"))
        self.assertEqual(p["needinfo_email"], "bob@x.com")

    def test_a_regressor_filing_is_untouched(self):
        d = _preview_dossier()
        d["verdict"]["decision"] = "lead"
        p = _build_preview(d)
        self.assertEqual(p["title"], "[new in release] Crash in [@ logging::CheckLogMessage::"
                                     "~CheckLogMessage]")
        self.assertEqual(p["keywords"], ["crash", "regression"])
        self.assertIn("Suspected regressor:", p["comment"])

    def test_an_origin_after_the_first_seen_build_is_named_as_the_last_change(self):
        late = {"landed": "2024-04-22", "days_before_build": 900.0, "predates_signature": False}
        p = _build_preview(_preview_dossier(actionable_origin_age=late))
        c = p["comment"]
        self.assertIn("- The failing code was last changed in [507a4c21a8eb](", c)
        self.assertIn("(bug 2010557) by :bobowen, which landed on 2024-04-22; this signature "
                      "is also reported on builds made before that date.", c)
        self.assertNotIn("comes from", c)
        self.assertIn(":bobowen, can you have a look please?", c)
        self.assertEqual(p["needinfo_email"], "bob@x.com")
        for phrase in _FORBIDDEN:
            self.assertNotIn(phrase, c, phrase)

    def test_an_older_sibling_names_the_origin_as_the_last_change(self):
        # Cover both sides of the waiver's age limit.
        for landed, days in (("2024-04-22", 900.0), ("2026-09-12", 6.5)):
            age = _older_origin_age(landed=landed, days_before_build=days)
            p = _build_preview(_preview_dossier(actionable_origin_age=age))
            c = p["comment"]
            self.assertIn("- The failing code was last changed in [507a4c21a8eb](", c)
            self.assertIn("(bug 2010557) by :bobowen, which landed on {}; `[@ mozilla::"
                          "EventListenerManager::MarkForCC]`, which shares frames with this "
                          "signature, is reported on builds made before that date.".format(landed),
                          c)
            self.assertNotIn("comes from", c)
            self.assertNotIn("first-seen data contains no build", c)
            self.assertEqual(p["needinfo_email"], "bob@x.com")
            for phrase in _FORBIDDEN:
                self.assertNotIn(phrase, c, phrase)
        self.assertEqual(report_bug.fresh_origin_days({"actionable_origin_age": age}, 14), 6.5)
        # Prefer the signature's own earlier builds over sibling history.
        age = dict(age, predates_signature=False)
        c = _build_preview(_preview_dossier(actionable_origin_age=age))["comment"]
        self.assertIn("this signature is also reported on builds made before that date.", c)
        self.assertNotIn("shares frames", c)

    def test_the_page_names_the_older_sibling(self):
        import pathlib

        import jinja2
        page = (pathlib.Path(__file__).resolve().parent.parent / "templates"
                / "crashstack.html").read_text()
        start = page.index("{% if is_actionable and corrob.get('actionable_origin_age') -%}")
        chips = page[start:page.index("</div>", start)] + "</div>{% endif %}"
        start = page.index("{% with age = corrob.get('actionable_origin_age') or {} -%}")
        heading = page[start:page.index("{% endwith -%}", start)] + "{% endwith %}"
        env = jinja2.Environment(autoescape=True)
        age = {"landed": "2023-08-16", "days_before_build": 1172.5, "predates_signature": True,
               "older_sibling": {"signature": "a::B<T>", "first_build": "20140608211132",
                                 "first_date": "2014-06-12"}}
        ctx = {"is_actionable": True, "is_abstain": False, "is_lead": False,
               "corrob": {"actionable_origin_age": age}}
        out = env.from_string(chips).render(**ctx)
        self.assertIn("[@ a::B&lt;T&gt;] was first reported on build 20140608211132", out)
        self.assertIn("Last change to the failing code", env.from_string(heading).render(**ctx))
        del age["older_sibling"]
        self.assertNotIn("first reported on build", env.from_string(chips).render(**ctx))
        self.assertIn("Where the failing code comes from",
                      env.from_string(heading).render(**ctx))

    def test_the_origins_own_bug_is_named_as_the_last_change_too(self):
        late = {"landed": "2024-04-22", "days_before_build": 900.0, "predates_signature": False}
        c = report_bug.build_actionable_comment(
            _UI, {"frames": []}, _preview_dossier(actionable_origin_age=late),
            stale_since="2025-01-01", stale_bug=2010557)
        self.assertIn("- The failing code was last changed in this bug: [507a4c21a8eb](", c)

    def test_the_all_channel_raptor_lake_share_is_quoted(self):
        dossier = _preview_dossier(signature_broken_cpu_reports_all_channels=4,
                                   signature_hardware_sample_all_channels=5)
        comment = _build_preview(dossier)["comment"]
        self.assertIn("Across all channels", comment)
        self.assertIn("4 of this signature's 5 reports (80%)", comment)

    def test_an_unknown_landing_keeps_the_origin_wording(self):
        for age in ({}, {"predates_signature": None, "landed": "2024-04-22"},
                    {"predates_signature": False}):
            c = _build_preview(_preview_dossier(actionable_origin_age=age))["comment"]
            self.assertIn("- The failing code comes from [507a4c21a8eb](", c, age)

    def test_a_fresh_origin_says_when_it_landed_and_that_nothing_predates_it(self):
        fresh = {"landed": "2026-09-12", "days_before_build": 6.5, "predates_signature": True}
        c = _build_preview(_preview_dossier(actionable_origin_age=fresh))["comment"]
        self.assertIn("- The failing code comes from [507a4c21a8eb](", c)
        self.assertIn("(bug 2010557) by :bobowen, which landed on 2026-09-12 (6 days before this "
                      "build); the available first-seen data contains no build from before "
                      "that landing.", c)
        for phrase in _FORBIDDEN:
            self.assertNotIn(phrase, c, phrase)
        # An origin older than the configured limit gets no timing clause.
        c = _build_preview(_preview_dossier(actionable_origin_age={
            **fresh, "landed": "2026-01-12", "days_before_build": 250.0}))["comment"]
        self.assertIn("(bug 2010557) by :bobowen.", c)
        self.assertNotIn("which landed on", c)

    def test_the_predicate_the_filer_and_the_bug_share(self):
        age = {"landed": "2026-09-12", "days_before_build": 6.5, "predates_signature": True}
        fresh = report_bug.fresh_origin_days
        self.assertEqual(fresh({"actionable_origin_age": age}, 14), 6.5)
        self.assertEqual(fresh({"actionable_origin_age": {**age, "days_before_build": 14.0}}, 14),
                         14.0)
        for corro, limit in (
            ({"actionable_origin_age": age}, 0),                              # knob off
            ({"actionable_origin_age": age}, None),
            ({}, 14),                                                         # never dated
            ({"actionable_origin_age": {**age, "days_before_build": 14.1}}, 14),
            ({"actionable_origin_age": {**age, "days_before_build": -0.5}}, 14),
            ({"actionable_origin_age": {**age, "predates_signature": False}}, 14),
            ({"actionable_origin_age": age, "signature_novelty_unreliable": "module_frames"}, 14),
            ({"actionable_origin_age": age, "signature_rename_suspected": True}, 14),
        ):
            with self.subTest(corro=corro, limit=limit):
                self.assertIsNone(fresh(corro, limit))

    def test_the_onset_line_in_its_three_shapes(self):
        c = {"signature_first_seen_ever": "20260903215306", "signature_age_days_ever": 0.0}
        self.assertEqual(report_bug.build_signature_since_note(c, "20260903215306"),
                         "This signature's first report anywhere is in the build above.")
        c = {"signature_first_seen_ever": "20260903100000", "signature_age_days_ever": 0.4}
        self.assertEqual(report_bug.build_signature_since_note(c, "20260903215306"),
                         "This signature has been reported since build 20260903100000 "
                         "(2026-09-03), less than a day before the build above.")
        c = {"signature_first_seen_ever": "20260621080854", "signature_age_days_ever": 75.0,
             "signature_clock_drift_days": 300.0, "signature_rename_suspected": True}
        self.assertIn("under an earlier name", report_bug.build_signature_since_note(c))
        self.assertEqual(report_bug.build_signature_since_note({}), "")


class TestWhatTheFilerChecks(_Base):
    """`autofile_bug` on an `actionable` verdict: the two gates of its own, and the ordinary
    ones it shares. `_Base` fakes every Bugzilla and DB collaborator; the preview is `_PREVIEW`."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(report_bug, "fetch_signature_stats",
                              return_value=(True, {"count": 30, "installs": 12}))
        self.stats = p.start()
        self.addCleanup(p.stop)

    def _actionable(self, **cfg_over):
        return self._file(verdict="actionable", confidence=70, **cfg_over)

    def test_a_probable_actionable_verdict_files(self):
        res = self._actionable()
        self.assertTrue(res["filed"], res)
        self.assertEqual((res["bug"], res["mode"]), (999, "new_bug"))
        self.assertEqual(len(self.created), 1)

    def test_a_frequency_regression_on_an_old_unreachable_state_still_files(self):
        self.enterContext(mock.patch.object(report_bug, "fetch_recent_channel_stats",
                                            return_value={"release": {"installs": 300}}))
        self.enterContext(mock.patch.object(report_bug, "fetch_channel_onsets", return_value={}))
        for signal, facts in (
                ("step", {"version_rates": {"step": {"version": "155.0.1"}}}),
                ("rate", {"signature_trend": {"signature_trend_ratio": 5,
                                              "signature_trend_installs": 100}}),
                ("none", {})):
            with self.subTest(signal):
                d = _actionable(state_origin="unreachable_unknown")
                seed = {**_seed(-10), "buildid": "20261001000000", "version": "155.0.1",
                        "signature_first_seen_ever": "20160907153016", **facts}
                orch._apply_signature_age_gate(d, seed)
                orch._record_signature_age_facts(d, seed)
                res = self._file("actionable", 70, d.model_dump(mode="json"),
                                 unreachable_min_age_days=1095, onset=report_bug.config.ONSET_DEFAULT)
                self.assertEqual(res["filed"], signal != "none", res)

    def test_below_the_rung_it_does_not(self):
        res = self._file(verdict="actionable", confidence=50)
        self.assertFalse(res["filed"])
        self.assertIn("below 70", res["skipped"])
        self.assertEqual(self.created, [])

    def test_one_installation_is_below_the_floor(self):
        # The shipped floor on Firefox nightly (`spike.real_installs`, the spike path's own bar):
        # one imaged fleet can mint two "installations" in a minute, so it asks for three.
        self.stats.return_value = (True, {"count": 4, "installs": 1})
        res = self._actionable()
        self.assertFalse(res["filed"])
        floor = bugzilla_apply.config.get_spike("real_installs", "Firefox", "nightly")
        self.assertGreaterEqual(floor, 3)
        self.assertEqual(res["skipped"], "1 installation on this signature, below the actionable "
                                         "floor of {}".format(floor))
        self.assertEqual(self.created, [])

    _FIX = {"id": 2063678, "node": "bbdaf4e3b2c2", "pushdate": _LANDED, "product": "Core",
            "component": "Audio/Video: Playback", "assigned_to": "dev@x.com",
            "resolved": "2026-08-01T00:00:00Z", "predates_days": 3.0}

    def test_below_the_floor_an_incomplete_fix_files_as_it_does_below_the_rung(self):
        self.stats.return_value = (True, {"count": 1, "installs": 1})
        # Filing mutates the preview; copy the shared fixture.
        report_bug.build_bug_preview.side_effect = lambda *a, **k: copy.deepcopy(_PREVIEW)
        filed = {}
        for confidence in (50, 70):
            with mock.patch.object(bugzilla_apply, "_incomplete_fix_bug",
                                   return_value=dict(self._FIX)) as det:
                res = self._file(verdict="actionable", confidence=confidence)
            det.assert_called_once()
            self.assertTrue(res["filed"], (confidence, res))
            self.assertEqual(res["incomplete_fix"]["bug"], 2063678)
            filed[confidence] = (res["bug"], res["mode"])
        self.assertEqual(filed[50], filed[70])

    def test_below_the_floor_without_an_incomplete_fix_the_floor_decline_stands(self):
        self.stats.return_value = (True, {"count": 4, "installs": 1})
        with mock.patch.object(bugzilla_apply, "_incomplete_fix_bug", return_value=None) as det:
            res = self._actionable()
        det.assert_called_once()
        self.assertFalse(res["filed"])
        self.assertIn("1 installation on this signature, below the actionable floor of",
                      res["skipped"])
        self.assertEqual(self.created, [])

    def test_a_suppressed_verdict_below_the_floor_never_looks_for_an_incomplete_fix(self):
        self.stats.return_value = (True, {"count": 4, "installs": 1})
        dossier = {"candidate": {"node": "n"},
                   "corroborations": {"bad_machine_suppressed": True}}
        with mock.patch.object(bugzilla_apply, "_incomplete_fix_bug",
                               return_value=dict(self._FIX)) as det:
            res = self._file(verdict="actionable", confidence=70, dossier=dossier)
        det.assert_not_called()
        self.assertFalse(res["filed"])
        self.assertIn("below the actionable floor", res["skipped"])
        self.assertEqual(self.created, [])

    def _fresh(self, **over):
        age = {"landed": "2026-09-12", "days_before_build": 6.5, "predates_signature": True}
        age.update(over)
        return {"candidate": {"node": "n"}, "corroborations": {"actionable_origin_age": age}}

    def test_one_installation_on_fresh_code_files(self):
        # Eligible timing allows filing below the installation floor.
        self.stats.return_value = (True, {"count": 1, "installs": 1})
        res = self._file(verdict="actionable", confidence=70, dossier=self._fresh())
        self.assertTrue(res["filed"], res)
        self.assertEqual((res["bug"], res["mode"]), (999, "new_bug"))
        self.assertEqual(len(self.created), 1)

    def test_the_waiver_needs_a_recent_origin_a_younger_signature_and_a_trustworthy_name(self):
        self.stats.return_value = (True, {"count": 1, "installs": 1})
        unreliable = self._fresh()
        unreliable["corroborations"]["signature_novelty_unreliable"] = "module_frames"
        renamed = self._fresh()
        renamed["corroborations"]["signature_rename_suspected"] = True
        cases = {
            "old code": self._fresh(days_before_build=30.0),
            "the signature was reported before the code": self._fresh(predates_signature=False),
            "landed after the build": self._fresh(days_before_build=-0.5),
            "a name a symbol gap minted": unreliable,
            "an older crash re-signatured onto the name": renamed,
            "never dated": {"candidate": {"node": "n"}},
        }
        for name, dossier in cases.items():
            with self.subTest(name):
                res = self._file(verdict="actionable", confidence=70, dossier=dossier)
                self.assertFalse(res["filed"], res)
                self.assertIn("1 installation on this signature, below the actionable floor of",
                              res["skipped"])
        self.assertEqual(self.created, [])

    def test_the_waiver_is_a_knob(self):
        self.stats.return_value = (True, {"count": 1, "installs": 1})
        # None/zero disables the waiver; a limit below the recorded age also rejects it.
        for limit in (None, 0, 6):
            with self.subTest(limit=limit):
                res = self._file(verdict="actionable", confidence=70, dossier=self._fresh(),
                                 fresh_origin_days=limit)
                self.assertFalse(res["filed"], res)
                self.assertIn("below the actionable floor", res["skipped"])
        self.assertEqual(self.created, [])

    def test_an_unknown_population_is_not_waived(self):
        # Missing counts are rejected before the waiver check.
        self.stats.return_value = (True, {})
        res = self._file(verdict="actionable", confidence=70, dossier=self._fresh())
        self.assertFalse(res["filed"])
        self.assertIn("population unknown", res["skipped"])

    def test_an_unknown_population_does_not_file(self):
        self.stats.return_value = (True, {})
        res = self._actionable()
        self.assertFalse(res["filed"])
        self.assertIn("population unknown", res["skipped"])

    def test_the_floor_is_the_spike_paths_real_installs(self):
        with mock.patch.object(bugzilla_apply.config, "get_spike", return_value=20) as spike:
            res = self._actionable()
        self.assertFalse(res["filed"])
        self.assertIn("below the actionable floor of 20", res["skipped"])
        spike.assert_called_once_with("real_installs", "Firefox", "nightly")

    def test_an_open_bug_declines_on_every_channel_policy(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(5)]
        for mode in ("comment", "skip", "file_new"):
            with self.subTest(mode=mode):
                res = self._actionable(comment_on_existing=mode)
                self.assertFalse(res["filed"])
                self.assertEqual(res["bug"], 5)
                self.assertEqual(res["skipped"],
                                 "open bug 5 exists; an actionable crash is filed only where no "
                                 "bug is")
        self.assertEqual((self.created, self.comments), ([], []))

    def test_a_meta_tracker_or_another_application_is_not_an_open_bug(self):
        # ...and a tracker on the signature makes the filing a BUCKET bug, which needs a name
        # (`verdict.title`); without one the filer declines rather than file the catch-all --
        # bug 2073349, the actionable filing that taught the filer this, had none.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(6, keywords=("meta",)), _bug(7, product="MailNews Core")]
        res = self._file(verdict="actionable", confidence=70, dossier={
            "candidate": {"node": "n"},
            "verdict": {"title": "SuggestStore::ingest blocks BgIOThreadPool shutdown"}})
        self.assertTrue(res["filed"], res)
        self.assertEqual((res["meta_bugs"], res["other_app_bugs"]), ([6], [7]))
        res = self._actionable()
        self.assertFalse(res["filed"])
        self.assertIn("held by [meta] bug 6", res["skipped"])

    def test_a_prior_filing_on_the_signature_stops_it_even_where_comments_are_allowed(self):
        bugzilla_apply.models.Dossier.already_filed_for_signature.return_value = {
            "bug": 7, "uuid": "u-0"}
        res = self._actionable(comment_on_existing="comment")
        self.assertFalse(res["filed"])
        self.assertIn("already filed bug 7", res["skipped"])

    def test_the_verdict_can_be_taken_out_of_the_filing_list(self):
        res = self._actionable(verdicts=["lead", "culprit"])
        self.assertFalse(res["filed"])
        self.assertEqual(res["skipped"], "verdict actionable not fileable")


class TestThePage(unittest.TestCase):
    def test_the_badge_and_the_headings_speak_in_its_own_voice(self):
        ev = tpw._evidence(verdict="actionable", confidence=70)
        ev["dossier"]["verdict"]["decision"] = "actionable"
        panel = tpw.TestCrashstackPanel(methodName="setUp")
        panel.setUp()
        html = panel._get(ev).get_data(as_text=True)
        self.assertIn("ACTIONABLE", html)
        self.assertIn("70%", html)
        self.assertIn("Where the failing code comes from", html)
        self.assertIn("What fails and where", html)
        self.assertNotIn("Suspected regressor", html)
        self.assertNotIn("Working hypothesis", html)
        # The bug preview is built for it, in its own words.
        self.assertIn("This bug looks actionable because", html)

    def test_how_new_the_code_is_shows_as_a_chip(self):
        for predates, tail in ((True, "no available first-seen build predates it"),
                               (False, "an available first-seen build predates it")):
            with self.subTest(predates=predates):
                ev = tpw._evidence(verdict="actionable", confidence=70)
                ev["dossier"]["verdict"]["decision"] = "actionable"
                ev["dossier"]["corroborations"] = {"actionable_origin_age": {
                    "landed": "2026-09-12", "days_before_build": 6.5,
                    "predates_signature": predates}}
                panel = tpw.TestCrashstackPanel(methodName="setUp")
                panel.setUp()
                html = panel._get(ev).get_data(as_text=True)
                self.assertIn("the cited changeset landed 2026-09-12, ", html)
                self.assertIn("d before this build; " + tail, html)
                heading = ("Where the failing code comes from" if predates
                           else "Last change to the failing code")
                self.assertIn(heading, html)


if __name__ == "__main__":
    unittest.main()
