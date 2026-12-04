# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

# DATABASE_URL=sqlite:// python -m unittest tests.test_orchestrator
# (REDIS_URL is set below before importing worker; run_crash_triage is mocked, so
#  no Redis connection, SDK call, or CLI is ever made.)
import os

os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

import contextlib  # noqa: E402
import unittest  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau.agent import orchestrator as orch  # noqa: E402
from crashclouseau.agent.errors import MissingHandoffError  # noqa: E402
from crashclouseau.agent.result import CrashTriageResult  # noqa: E402
from crashclouseau.agent.schema import (  # noqa: E402
    Candidate,
    Claim,
    Confidence,
    DataFlowHypothesis,
    Decision,
    Dossier,
    SearchfoxCitation,
    StructLayoutCitation,
    Verdict,
)
from tests.offline import OfflineSeedMixin  # noqa: E402

# This module drives `run_evidence_agent` end to end, and one step of it is ONLINE:
# `_resolve_compiled_out` asks searchfox whether the mechanism's machinery is compiled into the
# build, and fetches the candidate's diff. Against this file's synthetic nodes and symbols those
# are pure cost -- a 404 with retries per run -- so the resolver is stubbed for the module. Its
# behaviour, AND the fact that `run_evidence_agent` really does call it, are covered by
# `tests/test_compiled_out_gate.py`, so stubbing it here cannot hide a wiring regression.
_NO_ONLINE_LOOKUP = None


def setUpModule():
    global _NO_ONLINE_LOOKUP, _NO_NIMBUS
    _NO_ONLINE_LOOKUP = mock.patch.object(orch, "_resolve_compiled_out")
    _NO_ONLINE_LOOKUP.start()
    _NO_NIMBUS = mock.patch.object(orch, "_nimbus_onset", return_value={})
    _NO_NIMBUS.start()


def tearDownModule():
    _NO_ONLINE_LOOKUP.stop()
    _NO_NIMBUS.stop()


_SF = SearchfoxCitation(
    permalink="https://searchfox.org/x#1", symbol_id="_Z1", repo="mozilla-central"
)
_SEED = {"uuid": "u-1", "signature": "S", "channel": "nightly", "stack": "#0 f a:1"}


def _strong_result(cost=0.3):
    return CrashTriageResult(
        num_turns=5,
        total_cost_usd=cost,
        result="ok",
        dossier=Dossier(
            verdict=Verdict(
                decision=Decision.strong_evidence,
                confidence=Confidence.high,
                mechanism=Claim(statement="m", citations=[_SF]),
                consistency=Claim(statement="c", citations=[_SF]),
            )
        ),
    )


def _abstain_result():
    return CrashTriageResult(
        num_turns=2,
        total_cost_usd=0.1,
        result="ok",
        dossier=Dossier(
            verdict=Verdict(decision=Decision.abstain, abstain_reason="not enough")
        ),
    )


def _lead_result(cost=0.2, confidence=Confidence.medium):
    return CrashTriageResult(
        num_turns=4,
        total_cost_usd=cost,
        result="ok",
        dossier=Dossier(
            candidate=Candidate(node="abc123def456", bug=42),  # the lead anchor
            verdict=Verdict(
                decision=Decision.lead,
                confidence=confidence,
                needinfo_draft="could you take a look at this crash?",
            )
        ),
    )


def _actionable_result(node="abc123def456", cost=0.3, confidence=Confidence.probable):
    return CrashTriageResult(
        num_turns=4,
        total_cost_usd=cost,
        result="ok",
        dossier=Dossier(
            candidate=Candidate(node=node, bug=42) if node else None,
            verdict=Verdict(
                decision=Decision.actionable,
                confidence=confidence,
                mechanism=Claim(statement="m", citations=[_SF]),
                consistency=Claim(statement="c", citations=[_SF]),
            )
        ),
    )


def _triage_returning(result, record_action=False):
    async def _fake(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
        if record_action and recorder is not None:
            # In production build_result folds the recorder's actions into
            # result.actions; the orchestrator persists result.actions (not the raw
            # recorder), so model that here by reflecting the record on the result.
            act = recorder.record(
                "bugzilla.update_bug", {"bug_id": 1, "changes": {}}, reasoning="x"
            )
            result.actions = [act]
        return result

    return _fake


async def _triage_boom(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
    raise RuntimeError("triage exploded")


async def _triage_transient(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
    raise RuntimeError("API error: Overloaded (529)")


async def _triage_no_handoff(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
    raise MissingHandoffError(
        "crash triage ended after 17 turns with no readable ```json handoff",
        raw_result="Waiting for the background agents; I'll continue once notified.",
        cost_usd=0.81, num_turns=17,
        input_tokens=10, output_tokens=2, cache_read_tokens=5,
    )


async def _triage_must_not_run(**kwargs):
    raise AssertionError("run_crash_triage should not have been called")


_LAYOUT_TYPE = "mozilla::detail::nsTStringRepr"


def _layout(status="verified", type_name=_LAYOUT_TYPE, field="mLength", offset=8,
            actual=None):
    """What `_resolve_struct_layout` leaves on the seed after asking searchfox.

    Every test that expects the fault-offset corroboration to PROMOTE has to carry one of
    these now: the gate fails closed, so an unverified citation is not corroboration."""
    entry = {"type": type_name, "field": field, "offset": offset,
             "actual": actual if actual is not None else field}
    out = {"fault": offset, "status": status,
           "verified": [], "refuted": [], "unresolved": []}
    out[status if status != "unresolved" else "unresolved"].append(entry)
    return out


def _seed_with_fault(addr="0x0000000000000008", layout="verified", **kwargs):
    seed = {"raw_crash": {"json_dump": {"crash_info": {"address": addr}}}}
    if layout:
        seed["struct_layout"] = _layout(layout, **kwargs)
    return seed


def _lead_with_struct(offset=8):
    return Dossier(
        candidate=Candidate(node="abc123def456", bug=42),
        data_flow=DataFlowHypothesis(
            summary="null-deref of mLength",
            operation="null",
            citations=[
                StructLayoutCitation(
                    type_name=_LAYOUT_TYPE,
                    field="mLength",
                    offset=offset,
                )
            ],
        ),
        verdict=Verdict(
            decision=Decision.lead,
            confidence=Confidence.medium,
            needinfo_draft="could you take a look?",
        ),
    )


from crashclouseau.searchfox import FieldEntry, FieldLayout   # noqa: E402


# The REAL `searchfox-cli --field-layout mozilla::detail::nsTStringRepr` output, 2026-08-21
# (size 16, align 8), in the REAL parsed type rather than a hand-rolled stub. That matters:
# `FieldLayout.field_at` falls back to the field whose [offset, offset+size) range CONTAINS
# the address, and `mLength` is offset 8 SIZE 4, so [8,12) contains 0xa. Only a fixture that
# carries the sizes makes `test_refutes_an_offset_that_is_not_a_field_start` a back-test of
# the exact-START rule — against a stub with no `size`/`field_at`, swapping the resolver over
# to `field_at` fails on AttributeError, which proves nothing about the semantics.
_NSTSTRINGREPR = FieldLayout(
    class_name=_LAYOUT_TYPE, size=16, align=8, repo="mozilla-central",
    fields=[
        FieldEntry(offset=0, size=8, type="char *", name="mData"),
        FieldEntry(offset=8, size=4, type="...nsTStringLengthStorage<char>", name="mLength"),
        FieldEntry(offset=12, size=2, type="...StringDataFlags", name="mDataFlags"),
        FieldEntry(offset=14, size=2, type="...StringClassFlags", name="mClassFlags"),
    ],
)


class _FakeClient:
    def __init__(self, layout=_NSTSTRINGREPR, raises=None):
        self.layout, self.raises, self.calls = layout, raises, []

    def field_layout(self, class_name, repo=None, rev_label=None):
        self.calls.append(class_name)
        if self.raises is not None:
            raise self.raises
        return self.layout


class TestStructLayoutResolver(unittest.TestCase):
    """The ONLINE half: make "a signal the model cannot fabricate" true."""

    def _resolve(self, dossier, seed, client):
        import crashclouseau.searchfox as SF
        with mock.patch.object(SF, "SearchfoxClient", return_value=client):
            orch._resolve_struct_layout(dossier, seed)
        return seed.get("struct_layout")

    def test_verifies_the_motivating_case(self):
        # bug 2053521: fault 0x8 == nsTStringRepr::mLength (VERIFIED/FIXED, regressed_by
        # 2053211). searchfox agrees, so the flag is earned rather than echoed.
        d = _lead_with_struct(offset=8)
        seed = _seed_with_fault("0x8", layout=None)
        out = self._resolve(d, seed, _FakeClient())
        self.assertEqual(out["status"], "verified")
        self.assertEqual(out["verified"][0]["type"], _LAYOUT_TYPE)
        orch._apply_corroboration_gate(d, seed)
        self.assertEqual(d.verdict.confidence, Confidence.probable)

    def test_refutes_a_field_that_is_not_at_that_offset(self):
        d = _lead_with_struct(offset=8)
        d.data_flow.citations = [StructLayoutCitation(
            type_name=_LAYOUT_TYPE, field="mDataFlags", offset=8)]
        seed = _seed_with_fault("0x8", layout=None)
        out = self._resolve(d, seed, _FakeClient())
        self.assertEqual(out["status"], "refuted")
        self.assertEqual(out["refuted"][0]["actual"], "mLength")
        orch._apply_corroboration_gate(d, seed)
        self.assertEqual(d.verdict.confidence, Confidence.medium)

    def test_refutes_an_offset_that_is_not_a_field_start(self):
        # 4-alignment is NOT the rule (nsINode really places mChildCount at 68 = 0x44, and
        # production shows live 4-aligned small faults 0x1c / 0x2c); what disqualifies 0xa
        # here is that no field of THIS class begins there.
        d = _lead_with_struct(offset=10)
        seed = _seed_with_fault("0xa", layout=None)
        out = self._resolve(d, seed, _FakeClient())
        self.assertEqual(out["status"], "refuted")
        self.assertIsNone(out["refuted"][0]["actual"])

    def test_base_class_offset_is_unresolved_not_refuted(self):
        """`--field-layout` prints inherited members in a separate table the parser drops, so
        a derived type's `fields` start above 0 (measured: nsINode 48, dom::Element 120). A
        small fault there is UNCHECKABLE, not a fabricated offset — putting it in `refuted`
        would poison the count that exists to measure fabrication."""
        derived = FieldLayout(
            class_name="mozilla::dom::Element", size=200, align=8, repo="mozilla-central",
            fields=[FieldEntry(offset=120, size=8, type="void *", name="mState")],
        )
        d = _lead_with_struct(offset=8)
        seed = _seed_with_fault("0x8", layout=None)
        out = self._resolve(d, seed, _FakeClient(layout=derived))
        self.assertEqual(out["status"], "unresolved")
        self.assertEqual(out["refuted"], [])
        orch._apply_corroboration_gate(d, seed)
        self.assertEqual(d.verdict.confidence, Confidence.medium)

    def test_a_citation_that_names_no_field_verifies_nothing(self):
        """`field` defaults to "", so "the fault is an offset into T" is a legal citation —
        and it asserts only the number `_crash_facts` printed. Verifying it against "T has
        SOME field there" would make the whole check opt-out-able by omitting one key, at a
        coincidence rate the audit measured at 33% mean / 93.5% for nsPresContext."""
        d = _lead_with_struct(offset=8)
        d.data_flow.citations = [StructLayoutCitation(type_name=_LAYOUT_TYPE, offset=8)]
        seed = _seed_with_fault("0x8", layout=None)
        client = _FakeClient()
        out = self._resolve(d, seed, client)
        self.assertEqual(client.calls, [])          # and it costs no lookup
        self.assertEqual(out["status"], "unresolved")
        orch._apply_corroboration_gate(d, seed)
        self.assertEqual(d.verdict.confidence, Confidence.medium)
        self.assertEqual(d.corroborations["fault_offset_unverified"], "unresolved")

    def test_searchfox_no_result_fails_closed(self):
        # `--field-layout` exits 0 with "No field layout information found." for a template
        # or an under-qualified name (`nsTStringRepr<char>`); the client turns that into
        # SearchfoxNoResult. Unverifiable is not corroboration.
        from crashclouseau.searchfox import SearchfoxNoResult
        d = _lead_with_struct(offset=8)
        seed = _seed_with_fault("0x8", layout=None)
        out = self._resolve(d, seed, _FakeClient(raises=SearchfoxNoResult("nope")))
        self.assertEqual(out["status"], "unresolved")
        orch._apply_corroboration_gate(d, seed)
        self.assertEqual(d.verdict.confidence, Confidence.medium)

    def test_missing_binary_fails_closed_without_raising(self):
        from crashclouseau.searchfox import SearchfoxNotFound
        import crashclouseau.searchfox as SF
        d = _lead_with_struct(offset=8)
        seed = _seed_with_fault("0x8", layout=None)
        with mock.patch.object(SF, "SearchfoxClient",
                               side_effect=SearchfoxNotFound("no binary")):
            orch._resolve_struct_layout(d, seed)   # must not raise
        self.assertEqual(seed["struct_layout"]["status"], "unresolved")

    def test_costs_nothing_when_there_is_nothing_to_verify(self):
        client = _FakeClient()
        # No fault address at all (this is every corpus fixture today).
        self._resolve(_lead_with_struct(offset=8), {"raw_crash": {}}, client)
        # A fault the gate would never promote on (0x0 is the generic null pointer).
        self._resolve(_lead_with_struct(offset=0),
                      _seed_with_fault("0x0", layout=None), client)
        # An abstain.
        d = _lead_with_struct(offset=8)
        d.verdict = Verdict(decision=Decision.abstain, confidence=Confidence.low,
                            abstain_reason="nothing credible")
        self._resolve(d, _seed_with_fault("0x8", layout=None), client)
        self.assertEqual(client.calls, [])

    def test_lookup_count_is_bounded_by_the_cap(self):
        d = _lead_with_struct(offset=8)
        d.data_flow.citations = [
            StructLayoutCitation(type_name="T%d" % i, field="f", offset=8)
            for i in range(orch._MAX_LAYOUT_LOOKUPS + 3)
        ]
        client = _FakeClient()
        self._resolve(d, _seed_with_fault("0x8", layout=None), client)
        self.assertEqual(len(client.calls), orch._MAX_LAYOUT_LOOKUPS)

    def test_gates_stay_network_free_and_the_callers_resolve(self):
        """`apply_deterministic_gates` is shared with the offline eval runner, so the lookup
        must live OUTSIDE it — and both online callers must actually make it."""
        import inspect
        from crashclouseau.eval import runner as EV
        self.assertNotIn("_resolve_struct_layout",
                         inspect.getsource(orch.apply_deterministic_gates))
        self.assertIn("_resolve_struct_layout", inspect.getsource(orch._settle))
        self.assertIn("_settle(result, seed)", inspect.getsource(orch.run_evidence_agent))
        self.assertIn("_resolve_struct_layout", inspect.getsource(EV.rerun_corpus))


class TestCorroborationGate(unittest.TestCase):
    def test_fault_address_parsing(self):
        self.assertEqual(orch._fault_address(_seed_with_fault("0x8")["raw_crash"]), 8)
        self.assertEqual(
            orch._fault_address({"json_dump": {"crash_info": {"address": "0x10"}}}), 16
        )
        self.assertIsNone(orch._fault_address(None))
        self.assertIsNone(orch._fault_address({"json_dump": {"crash_info": {}}}))

    def test_gate_promotes_lead_to_probable_on_offset_match(self):
        d = _lead_with_struct(offset=8)
        flags = orch._apply_corroboration_gate(d, _seed_with_fault("0x8"))
        self.assertTrue(flags["fault_address_offset_match"])
        self.assertEqual(flags["fault_field"], "mLength")
        self.assertEqual(d.verdict.confidence, Confidence.probable)
        self.assertEqual(d.corroborations["fault_offset"], 8)

    def test_verdict_row_maps_probable_to_70(self):
        d = _lead_with_struct(offset=8)
        orch._apply_corroboration_gate(d, _seed_with_fault("0x8"))
        row = orch._verdict_row(
            CrashTriageResult(num_turns=1, total_cost_usd=0.1, result="ok", dossier=d)
        )
        self.assertEqual(row["verdict"], "lead")
        self.assertEqual(row["confidence"], 70)

    def test_no_promotion_when_offset_mismatches_fault(self):
        d = _lead_with_struct(offset=12)  # cited field is at 12, fault is 0x8
        orch._apply_corroboration_gate(d, _seed_with_fault("0x8"))
        self.assertNotIn("fault_address_offset_match", d.corroborations)
        self.assertEqual(d.verdict.confidence, Confidence.medium)

    def test_no_promotion_on_zero_fault_address(self):
        # 0x0 is the generic null pointer (ambiguous), not a pinpoint field offset.
        d = _lead_with_struct(offset=0)
        orch._apply_corroboration_gate(d, _seed_with_fault("0x0"))
        self.assertEqual(d.verdict.confidence, Confidence.medium)

    def test_no_promotion_below_the_second_opinion_boost_floor(self):
        """`_fold_second_opinion` refuses to boost a lead/low ("a boost would jump two rungs,
        p_worth 0.50 -> 0.72 ... the corroborate side was never part of the calibration
        fit"). The corroboration gate is the OTHER promoter and lands on exactly
        `autofile.min_confidence`, so it takes the same floor. Ship-corpus cost: 2 of 90."""
        d = _lead_with_struct(offset=8)
        d.verdict = Verdict(decision=Decision.lead, confidence=Confidence.low,
                            needinfo_draft="?")
        flags = orch._apply_corroboration_gate(d, _seed_with_fault("0x8"))
        # The FLAG is still recorded — the floor withholds the jump, not the evidence.
        self.assertTrue(flags["fault_address_offset_match"])
        self.assertTrue(d.corroborations["fault_address_offset_match"])
        self.assertEqual(d.verdict.confidence, Confidence.low)

    def test_medium_is_at_the_floor_and_still_promotes(self):
        # 50 >= min_boost_confidence(50): the floor must not eat the 7-of-90 medium arm.
        self.assertEqual(
            orch.config.get_agent_second_opinion()["min_boost_confidence"], 50)
        d = _lead_with_struct(offset=8)
        orch._apply_corroboration_gate(d, _seed_with_fault("0x8"))
        self.assertEqual(d.verdict.confidence, Confidence.probable)

    def test_will_corroboration_promote_mirrors_the_floor(self):
        """The SO peek and the gate must agree, or a lead buys a ~$1 review for a promotion
        that can no longer happen."""
        low = _lead_with_struct(offset=8)
        low.verdict = Verdict(decision=Decision.lead, confidence=Confidence.low,
                              needinfo_draft="?")
        self.assertFalse(
            orch._will_corroboration_promote(low, _seed_with_fault("0x8")))
        self.assertTrue(
            orch._will_corroboration_promote(
                _lead_with_struct(offset=8), _seed_with_fault("0x8")))

    def test_no_promotion_when_the_citation_was_never_verified(self):
        """FAIL CLOSED. `_crash_facts` hands the model the fault address and `roles.py` tells
        it to answer with a matching `struct_layout` citation, so agreement alone is
        agreement-by-construction. No searchfox answer on the seed -> no flag."""
        d = _lead_with_struct(offset=8)
        flags = orch._apply_corroboration_gate(d, _seed_with_fault("0x8", layout=None))
        self.assertNotIn("fault_address_offset_match", flags)
        self.assertEqual(d.verdict.confidence, Confidence.medium)

    def test_refuted_citation_is_recorded_and_does_not_promote(self):
        d = _lead_with_struct(offset=8)
        seed = _seed_with_fault("0x8", layout="refuted", actual="mData")
        orch._apply_corroboration_gate(d, seed)
        self.assertEqual(d.verdict.confidence, Confidence.medium)
        # Countable: an absent flag cannot be told apart from "no citation at all".
        self.assertEqual(d.corroborations["fault_offset_unverified"], "refuted")

    def test_searchfox_outage_does_not_promote(self):
        d = _lead_with_struct(offset=8)
        orch._apply_corroboration_gate(d, _seed_with_fault("0x8", layout="unresolved"))
        self.assertEqual(d.verdict.confidence, Confidence.medium)
        self.assertEqual(d.corroborations["fault_offset_unverified"], "unresolved")

    def test_no_promotion_without_struct_citation(self):
        d = Dossier(
            candidate=Candidate(node="abc123def456", bug=42),
            verdict=Verdict(
                decision=Decision.lead,
                confidence=Confidence.medium,
                needinfo_draft="take a look?",
            ),
        )
        orch._apply_corroboration_gate(d, _seed_with_fault("0x8"))
        self.assertEqual(d.verdict.confidence, Confidence.medium)
        self.assertFalse(d.corroborations.get("fault_address_offset_match"))

    def test_strong_evidence_not_touched_by_gate(self):
        d = _strong_result().dossier
        d.data_flow = DataFlowHypothesis(
            summary="x", operation="null",
            citations=[StructLayoutCitation(
                type_name="T", field="f", offset=8)],
        )
        orch._apply_corroboration_gate(
            d, _seed_with_fault("0x8", type_name="T", field="f"))
        # gate only promotes leads; a strong-evidence verdict is left alone
        self.assertEqual(d.verdict.decision, Decision.strong_evidence)
        self.assertEqual(d.verdict.confidence, Confidence.high)

    def test_lead_may_self_assert_up_to_probable(self):
        # Worth-investigating pivot: a lead MAY self-assert up to probable (a strong
        # worth-investigating estimate); only `high` is reserved (clamped to probable).
        self.assertEqual(
            Verdict(decision=Decision.lead, confidence=Confidence.probable,
                    needinfo_draft="?").confidence, Confidence.probable)
        self.assertEqual(
            Verdict(decision=Decision.lead, confidence=Confidence.high,
                    needinfo_draft="?").confidence, Confidence.probable)
        self.assertEqual(
            Verdict(decision=Decision.lead, confidence=Confidence.medium,
                    needinfo_draft="?").confidence, Confidence.medium)


class TestEnqueueGating(unittest.TestCase):
    def test_disabled_is_noop(self):
        with mock.patch.object(orch.config, "get_agent_enabled", return_value=False), \
             mock.patch.object(orch.worker, "get_queue") as gq:
            orch.enqueue_agent("u-1")
        gq.assert_not_called()

    def test_enabled_enqueues(self):
        q = mock.MagicMock()
        with mock.patch.object(orch.config, "get_agent_enabled", return_value=True), \
             mock.patch.object(orch, "_proto_already_triaged", return_value=False), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            orch.enqueue_agent("u-1")
        q.enqueue_call.assert_called_once()
        kwargs = q.enqueue_call.call_args.kwargs
        self.assertIs(kwargs["func"], orch.run_evidence_agent)
        self.assertEqual(kwargs["args"], ("u-1",))
        # RQ's enqueue_call takes `timeout`, not `job_timeout` — the wrong kwarg raised
        # TypeError and silently dropped every agent job. Lock the correct name + that
        # the value is passed (RQ's 180s default would kill a ~20-min triage).
        self.assertIn("timeout", kwargs)
        self.assertNotIn("job_timeout", kwargs)
        self.assertEqual(kwargs["timeout"], orch.config.get_agent_job_timeout())
        # And it must actually match rq.Queue.enqueue_call's real signature.
        import inspect
        import rq
        sig = inspect.signature(rq.Queue.enqueue_call)
        self.assertLessEqual(set(kwargs), set(sig.parameters))

    def test_force_bypasses_channel_and_proto(self):
        # A retrigger forces past both the channel gate and proto dedup, and tells
        # run_evidence_agent to re-run past its own guards (kwargs force=True).
        q = mock.MagicMock()
        with mock.patch.object(orch.config, "get_agent_enabled", return_value=True), \
             mock.patch.object(orch.config, "get_agent_channels", return_value=["nightly"]), \
             mock.patch.object(orch, "_proto_already_triaged", return_value=True), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            orch.enqueue_agent("u-1", "beta", force=True)  # wrong channel + proto dup
        q.enqueue_call.assert_called_once()
        self.assertEqual(q.enqueue_call.call_args.kwargs["kwargs"], {"force": True})

    def test_non_nightly_channel_skipped(self):
        q = mock.MagicMock()
        with mock.patch.object(orch.config, "get_agent_enabled", return_value=True), \
             mock.patch.object(orch.config, "get_agent_channels", return_value=["nightly"]), \
             mock.patch.object(orch, "_proto_already_triaged", return_value=False), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            orch.enqueue_agent("u-1", "beta")
            orch.enqueue_agent("u-1", "release")
        q.enqueue_call.assert_not_called()

    def test_nightly_channel_enqueues(self):
        q = mock.MagicMock()
        with mock.patch.object(orch.config, "get_agent_enabled", return_value=True), \
             mock.patch.object(orch.config, "get_agent_channels", return_value=["nightly"]), \
             mock.patch.object(orch, "_proto_already_triaged", return_value=False), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            orch.enqueue_agent("u-1", "nightly")
        q.enqueue_call.assert_called_once()

    def test_proto_already_triaged_not_enqueued(self):
        q = mock.MagicMock()
        with mock.patch.object(orch.config, "get_agent_enabled", return_value=True), \
             mock.patch.object(orch.config, "get_agent_skip_if_existing", return_value=True), \
             mock.patch.object(orch, "_proto_already_triaged", return_value=True), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            orch.enqueue_agent("u-1", "nightly")
        q.enqueue_call.assert_not_called()

    def test_proto_dedup_fails_open(self):
        # A DB error in the dedup check must NOT skip the crash (fail-open to enqueue).
        q = mock.MagicMock()
        with mock.patch.object(orch.config, "get_agent_enabled", return_value=True), \
             mock.patch.object(orch.models.UUID, "proto_already_analyzed",
                               side_effect=RuntimeError("db down")), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            orch.enqueue_agent("u-1", "nightly")  # must not raise
        q.enqueue_call.assert_called_once()


class TestReaper(unittest.TestCase):
    def test_reap_reenqueues_stale_running(self):
        q = mock.MagicMock()
        with mock.patch.object(orch.models.Dossier, "get_stale_running",
                               return_value=["u1", "u2"]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending", return_value=[]), \
             mock.patch.object(orch.models.Dossier, "bump_reap_attempts", return_value=1), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            n = orch.reap_stale_agent_jobs()
        self.assertEqual(n, 2)
        self.assertEqual(q.enqueue_call.call_count, 2)
        kwargs = q.enqueue_call.call_args.kwargs
        self.assertIs(kwargs["func"], orch.run_evidence_agent)
        self.assertEqual(kwargs["kwargs"], {"force": False})  # running orphans aren't forced
        self.assertIn("timeout", kwargs)      # not job_timeout (RQ signature)

    def test_reap_reenqueues_stale_pending_forced(self):
        # A retrigger that got orphaned (pending, job lost to a restart) is recovered,
        # forced so proto-dedup can't skip the explicit re-run.
        q = mock.MagicMock()
        with mock.patch.object(orch.models.Dossier, "get_stale_running", return_value=[]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending",
                               return_value=["p1"]), \
             mock.patch.object(orch.models.Dossier, "bump_reap_attempts", return_value=1), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            n = orch.reap_stale_agent_jobs()
        self.assertEqual(n, 1)
        q.enqueue_call.assert_called_once()
        self.assertEqual(q.enqueue_call.call_args.kwargs["kwargs"], {"force": True})

    def test_reap_leaves_a_pending_run_that_is_merely_queued(self):
        """The one that cost 68 runs. `pending` past the stale window is only a LOST job
        if nothing is going to pick it up; behind a backlog it is a perfectly healthy run
        waiting its turn. Three workers drain ~11 jobs/hour, so any batch bigger than that
        guarantees a tail older than the 35-min window, and re-enqueueing it just moves it
        to the back of the same queue until the cap fails it."""
        q = mock.MagicMock()
        with mock.patch.object(orch.models.Dossier, "get_stale_running", return_value=[]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending",
                               return_value=["queued", "lost"]), \
             mock.patch.object(orch, "_live_job_uuids", return_value={"queued"}), \
             mock.patch.object(orch.models.Dossier, "bump_reap_attempts", return_value=1), \
             mock.patch.object(orch.models.Dossier, "set_status") as set_status, \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            n = orch.reap_stale_agent_jobs()
        self.assertEqual(n, 1)                      # only the genuinely lost one
        q.enqueue_call.assert_called_once()
        self.assertEqual(q.enqueue_call.call_args.kwargs["args"], ("lost",))
        set_status.assert_not_called()              # and nothing was failed

    def test_reap_skips_the_pending_sweep_when_the_queue_is_unreadable(self):
        # Fails SAFE. Not knowing whether a job is alive must not be read as "it is dead":
        # a wrong give-up is terminal, while skipping one pass costs a few minutes. The
        # running sweep is unaffected -- it never consults the queue.
        q = mock.MagicMock()
        with mock.patch.object(orch.models.Dossier, "get_stale_running",
                               return_value=["orphan"]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending",
                               return_value=["p1", "p2"]), \
             mock.patch.object(orch, "_live_job_uuids", side_effect=RuntimeError("redis")), \
             mock.patch.object(orch.models.Dossier, "bump_reap_attempts", return_value=1), \
             mock.patch.object(orch.models.Dossier, "set_status") as set_status, \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            n = orch.reap_stale_agent_jobs()
        self.assertEqual(n, 1)
        self.assertEqual(q.enqueue_call.call_args.kwargs["args"], ("orphan",))
        set_status.assert_not_called()

    def test_reap_does_not_filter_running_by_queue_membership(self):
        """A `running` orphan must still be reaped even though its job is in
        StartedJobRegistry -- which is where a job sits whether its worker is alive or was
        SIGKILLed, so membership proves nothing. The heartbeat is the signal there."""
        # A pending candidate has to be present or the filter block never runs and this
        # asserts nothing -- the first version of this test passed with the running sweep
        # filtered too.
        q = mock.MagicMock()
        with mock.patch.object(orch.models.Dossier, "get_stale_running",
                               return_value=["oom"]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending",
                               return_value=["queued"]), \
             mock.patch.object(orch, "_live_job_uuids", return_value={"oom", "queued"}), \
             mock.patch.object(orch.models.Dossier, "bump_reap_attempts", return_value=1), \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            n = orch.reap_stale_agent_jobs()
        self.assertEqual(n, 1)                      # the running orphan, not the queued one
        q.enqueue_call.assert_called_once()
        self.assertEqual(q.enqueue_call.call_args.kwargs["args"], ("oom",))


class TestConfirmBeforePublishing(unittest.TestCase):
    """A verdict that may reach Bugzilla is re-run at `publish_effort`, and the re-run is the
    one persisted and filed, whatever it concludes."""

    def setUp(self):
        p = mock.patch.object(orch, "_proto_already_triaged", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        self.calls = []
        # Reject real filing calls; tests can override the dry-run result or error.
        self.plan = {"filed": False, "dry_run": True, "would_publish": "new_bug", "bug": None}
        self.plan_error = None
        self.dry_runs = []

        self.during_dry_run = None

        self.floor_waivers = []

        def _filer(uuid, uuid_info, stack, dossier, verdict, confidence, *,
                   floor_waiver=None, planning=False):
            self.assertTrue(planning, "confirmation planning must say so")
            self.dry_runs.append((verdict, confidence))
            self.floor_waivers.append(floor_waiver)
            if self.during_dry_run:
                self.during_dry_run()
            if self.plan_error:
                raise self.plan_error
            return self.plan

        for p in (mock.patch("crashclouseau.bugzilla_apply.autofile_bug", _filer),
                  mock.patch.object(orch.models.CrashStack, "get_by_uuid",
                                    return_value=([], {"channel": "nightly"})),
                  # Avoid network lookups for synthetic nodes.
                  mock.patch("crashclouseau.sigage.json_rev", return_value={})):
            p.start()
            self.addCleanup(p.stop)

    def _triage(self, *results):
        queue = list(results)

        async def _fake(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
            self.calls.append(((llm_cfg or {}).get("principal") or {}).get("effort"))
            nxt = queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        return mock.patch("crashclouseau.agent.triage.run_crash_triage", _fake)

    def _run(self, *results, publishable=True, effort="high", settle=None):
        pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": effort,
               "max_cost_usd_per_crash": 2.0}
        real_settle = orch._settle
        settle_calls = []

        def _settle(result, seed):
            settle_calls.append(result)
            if settle and len(settle_calls) in settle:
                raise settle[len(settle_calls)]
            return real_settle(result, seed)

        with pD, pV, pC, pS, pSc, self._triage(*results), \
             mock.patch.object(orch, "_settle", _settle), \
             mock.patch.object(orch.config, "get_llm", return_value=llm), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=publishable) as gate, \
             mock.patch.object(orch, "_autofile") as autofile:
            orch.run_evidence_agent("u-1")
        done = TestRunEvidenceAgent._done_upsert(self, MDoss)
        return done, MVerd, gate, autofile

    def test_a_publishable_verdict_is_rerun_and_the_rerun_is_kept(self):
        done, MVerd, gate, autofile = self._run(_lead_result(cost=0.4), _strong_result(cost=1.1))
        self.assertEqual(self.calls, ["medium", "high"])
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "culprit")
        self.assertEqual(MVerd.set.call_args.kwargs["effort"], "high")
        self.assertAlmostEqual(done.kwargs["cost_usd"], 1.5)
        conf = done.kwargs["payload"]["publish_confirmation"]
        self.assertEqual(conf["effort"], "high")
        self.assertTrue(conf["kept"])
        self.assertEqual(conf["cost_usd"], 1.1)
        self.assertEqual((conf["first_pass"]["verdict"], conf["first_pass"]["effort"]),
                         ("lead", "medium"))
        # The filer is handed the confirmed verdict.
        self.assertEqual(autofile.call_args.args[2]["verdict"], "culprit")

    def test_a_verdict_the_filer_would_decline_is_not_confirmed(self):
        self.plan = {"filed": False, "dry_run": True,
                     "skipped": "already filed bug 2073887 for this signature; it was resolved "
                                "WONTFIX — not filing again"}
        done, MVerd, _gate, autofile = self._run(_lead_result(confidence=Confidence.probable))
        self.assertEqual(self.calls, ["medium"])
        self.assertEqual(self.dry_runs, [("lead", 70)])
        conf = done.kwargs["payload"]["publish_confirmation"]
        self.assertEqual(conf["plan"], self.plan)
        self.assertNotIn("kept", conf)
        self.assertNotIn("planned_confidence", conf)
        # Pass the decline through for recording, without repeating filing checks.
        self.assertEqual(autofile.call_args.kwargs["planned"], self.plan)

    def test_a_decline_planned_at_a_raised_rung_files_at_the_verdicts_own(self):
        self.plan = {"filed": False, "dry_run": True,
                     "skipped": "bug 4242 already names its regressor (bug 41)"}
        done, MVerd, _gate, autofile = self._run(_lead_result())
        self.assertEqual(self.calls, ["medium"])
        self.assertEqual(self.dry_runs, [("lead", 70)])
        conf = done.kwargs["payload"]["publish_confirmation"]
        self.assertEqual((conf["plan"], conf["planned_confidence"]), (self.plan, 70))
        # Keep the incomplete-fix fallback at the actual confidence.
        self.assertNotIn("planned", autofile.call_args.kwargs)
        self.assertEqual(autofile.call_args.args[2]["confidence"], 50)

    def test_a_dry_run_that_crosses_the_cutoff_starts_no_confirmation(self):
        # Planning crosses the 1800 s cutoff of a 3600 s job.
        now = [1700.0]
        self.during_dry_run = lambda: now.__setitem__(0, 1900.0)
        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": "high"}
        with self._triage(_strong_result()), \
             mock.patch.object(orch, "_clock", lambda: now[0]), \
             mock.patch.object(orch.config, "get_llm", return_value=llm), \
             mock.patch.object(orch, "_current_job", return_value=mock.Mock(timeout=3600)), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=True):
            first = _lead_result()
            result, conf = orch._confirm_before_publishing("u-1", dict(_SEED), first, llm, {},
                                                           started=0.0)
        self.assertIs(result, first)
        self.assertEqual(len(self.dry_runs), 1)
        self.assertEqual(self.calls, [])
        self.assertIn("1900s of the 3600s job timeout already used", conf["skipped"])

    def test_a_write_refused_in_the_dry_run_is_recorded_as_a_filing_error(self):
        error = {"error": "LinkRefused: offsite link", "mode": "new_bug"}
        plan = {"filed": False, "dry_run": True,
                "skipped": "bugzilla write failed: LinkRefused: offsite link",
                "filing_error": error}
        with mock.patch.object(orch.models, "Dossier") as MDoss:
            orch._autofile("u-1", {"dossier": {}}, {"verdict": "lead", "confidence": 70},
                           planned=plan)
        MDoss.record_filing_error.assert_called_once_with("u-1", error)
        self.assertIn("bugzilla write failed",
                      MDoss.record_filing_decline.call_args.args[1]["skipped"])

    def test_a_dry_run_that_fails_is_a_decline(self):
        self.plan_error = RuntimeError("bmo down")
        done, _MVerd, _gate, autofile = self._run(_lead_result(confidence=Confidence.probable))
        self.assertEqual(self.calls, ["medium"])
        planned = autofile.call_args.kwargs["planned"]
        self.assertIn("could not plan the filing: RuntimeError: bmo down", planned["skipped"])

    def test_a_planned_decline_is_recorded_without_asking_the_filer(self):
        plan = {"filed": False, "dry_run": True, "skipped": "open bug 1505660 exists"}
        with mock.patch.object(orch.models, "Dossier") as MDoss:
            orch._autofile("u-1", {"dossier": {}}, {"verdict": "lead", "confidence": 70},
                           planned=plan)
        self.assertEqual(self.dry_runs, [])
        decline = MDoss.record_filing_decline.call_args.args[1]
        self.assertEqual((decline["skipped"], decline["dry_run"]),
                         ("open bug 1505660 exists", True))

    def test_the_planned_write_is_recorded(self):
        self.plan = {"filed": False, "dry_run": True, "would_publish": "comment", "bug": 1505660}
        done, _MVerd, _gate, _autofile = self._run(_lead_result(), _strong_result())
        self.assertEqual(done.kwargs["payload"]["publish_confirmation"]["would_publish"],
                         "comment")

    def test_an_abstain_at_high_effort_files_nothing_new(self):
        done, MVerd, _gate, autofile = self._run(_lead_result(), _abstain_result())
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "abstain")
        self.assertEqual(autofile.call_args.args[2]["verdict"], "abstain")

    def test_a_verdict_that_cannot_be_published_runs_once(self):
        done, MVerd, gate, _autofile = self._run(_lead_result(), publishable=False)
        self.assertEqual(self.calls, ["medium"])
        gate.assert_called_once()
        self.assertNotIn("publish_confirmation", done.kwargs["payload"])
        self.assertEqual(MVerd.set.call_args.kwargs["effort"], "medium")

    def test_no_publish_effort_or_the_same_effort_runs_once(self):
        for effort in (None, "medium"):
            with self.subTest(effort=effort):
                self.calls = []
                _done, _MVerd, gate, _autofile = self._run(_lead_result(), effort=effort)
                self.assertEqual(self.calls, ["medium"])
                gate.assert_not_called()

    def test_a_confirming_pass_that_cannot_be_settled_keeps_the_first_and_its_cost(self):
        done, MVerd, _gate, _autofile = self._run(
            _lead_result(cost=1.0), _strong_result(cost=2.0), settle={2: RuntimeError("gate")})
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "lead")
        self.assertEqual(MVerd.set.call_args.kwargs["effort"], "medium")
        self.assertAlmostEqual(done.kwargs["cost_usd"], 3.0)
        conf = done.kwargs["payload"]["publish_confirmation"]
        self.assertIn("gate", conf["error"])
        self.assertEqual(conf["cost_usd"], 2.0)
        self.assertNotIn("kept", conf)

    def test_a_job_timeout_keeps_the_first_pass_unpublished(self):
        # RQ kills the job 60 s after raising it: enough to persist, not to publish.
        from rq.timeouts import JobTimeoutException

        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": "high"}
        with self._triage(JobTimeoutException("late")), \
             mock.patch.object(orch.config, "get_llm", return_value=llm), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=True):
            first = _lead_result()
            result, conf = orch._confirm_before_publishing("u-1", dict(_SEED), first, llm, {})
        self.assertIs(result, first)
        self.assertTrue(conf["withheld"])
        self.assertIn("JobTimeoutException", conf["error"])

    def test_a_timed_out_confirmation_is_persisted_and_not_filed(self):
        from rq.timeouts import JobTimeoutException

        for name, results, settle, cost in (
                ("triage", (_lead_result(cost=1.0), JobTimeoutException("late")), None, 1.0),
                ("settle", (_lead_result(cost=1.0), _strong_result(cost=2.0)),
                 {2: JobTimeoutException("late")}, 3.0)):
            with self.subTest(name):
                self.calls = []
                pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
                llm = {"principal": {"model": "opus", "effort": "medium"},
                       "publish_effort": "high"}
                real_settle = orch._settle
                seen = []

                def _settle(r, s, settle=settle, seen=seen):
                    seen.append(r)
                    if settle and len(seen) in settle:
                        raise settle[len(seen)]
                    return real_settle(r, s)

                with pD, pV, pC, pS, pSc, self._triage(*results), \
                     mock.patch.object(orch, "_settle", _settle), \
                     mock.patch.object(orch.config, "get_llm", return_value=llm), \
                     mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                                return_value=True), \
                     mock.patch.object(orch, "_autofile") as autofile:
                    orch.run_evidence_agent("u-1")
                done = TestRunEvidenceAgent._done_upsert(self, MDoss)
                self.assertIsNotNone(done)
                self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "lead")
                self.assertAlmostEqual(done.kwargs["cost_usd"], cost)
                self.assertTrue(done.kwargs["payload"]["publish_confirmation"]["withheld"])
                autofile.assert_not_called()
                decline = MDoss.record_filing_decline.call_args.args[1]
                self.assertIn("job timeout", decline["skipped"])

    def test_no_confirming_pass_when_the_first_used_half_the_job(self):
        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": "high"}
        with self._triage(_strong_result()), \
             mock.patch.object(orch.config, "get_llm", return_value=llm), \
             mock.patch.object(orch.config, "get_agent_job_timeout", return_value=3600), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=True):
            first = _lead_result()
            result, conf = orch._confirm_before_publishing(
                "u-1", dict(_SEED), first, llm, {}, started=orch.time.monotonic() - 2000)
        self.assertIs(result, first)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.dry_runs, [])
        self.assertIn("2000s of the 3600s", conf["skipped"])
        self.assertNotIn("kept", conf)

    def test_the_budget_holds_each_pass_not_the_sum(self):
        done, _MVerd, _g, _a = self._run(_lead_result(cost=1.5), _strong_result(cost=1.5))
        self.assertNotIn("over_budget", done.kwargs["payload"])     # $3 over two passes
        self.assertAlmostEqual(done.kwargs["cost_usd"], 3.0)
        self.calls = []
        done, _MVerd, _g, _a = self._run(_lead_result(cost=0.5), _strong_result(cost=2.5))
        self.assertTrue(done.kwargs["payload"]["over_budget"])     # the confirming pass ran away

    def test_a_timeout_swallowed_inside_a_resolver_does_not_publish(self):
        # `_resolve_candidate_git_commit` catches Exception, so RQ's JobTimeoutException raised
        # in its hg lookup never reaches `_withhold`; the clock still says the job is out of time.
        from rq.timeouts import JobTimeoutException

        import inspect

        now = [1000.0]
        swallowed = []

        def _json_rev(node, channel=None):
            # Only the git-commit resolver's lookup, and only in the confirming pass.
            if (len(self.calls) == 2
                    and inspect.stack()[1].function == "_resolve_candidate_git_commit"):
                now[0] = 1000.0 + 3600 - 30
                swallowed.append(node)
                raise JobTimeoutException("late")
            return {}

        pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": "high"}
        with pD, pV, pC, pS, pSc, self._triage(_lead_result(), _lead_result()), \
             mock.patch.object(orch, "_clock", lambda: now[0]), \
             mock.patch.object(orch.config, "get_agent_job_timeout", return_value=3600), \
             mock.patch("crashclouseau.sigage.json_rev", _json_rev), \
             mock.patch.object(orch.config, "get_llm", return_value=llm), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=True), \
             mock.patch.object(orch, "_autofile") as autofile:
            orch.run_evidence_agent("u-1")
        self.assertEqual(self.calls, ["medium", "high"])
        self.assertEqual(len(swallowed), 1)
        done = TestRunEvidenceAgent._done_upsert(self, MDoss)
        # The resolver hid the timeout, so the confirmation reads as kept...
        self.assertTrue(done.kwargs["payload"]["publish_confirmation"]["kept"])
        # ...and the clock still stops the publish.
        autofile.assert_not_called()
        decline = MDoss.record_filing_decline.call_args.args[1]
        self.assertIn("30s of job time left", decline["skipped"])

    def test_any_run_out_of_job_time_is_not_published(self):
        now = [0.0]

        async def _slow(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
            now[0] = 3500.0
            return _lead_result()

        pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _slow), \
             mock.patch.object(orch, "_clock", lambda: now[0]), \
             mock.patch.object(orch.config, "get_agent_job_timeout", return_value=3600), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=False), \
             mock.patch.object(orch, "_autofile") as autofile:
            orch.run_evidence_agent("u-1")
        autofile.assert_not_called()
        self.assertIn("100s of job time left",
                      MDoss.record_filing_decline.call_args.args[1]["skipped"])

    def test_the_running_jobs_timeout_wins_over_the_config(self):
        # A job queued before the deploy keeps its 1800 s RQ timeout while the config says 3600.
        now = [0.0]

        async def _slow(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
            now[0] = 1800.0 - 30
            return _lead_result()

        pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _slow), \
             mock.patch.object(orch, "_clock", lambda: now[0]), \
             mock.patch.object(orch, "_current_job",
                               return_value=mock.Mock(id="j", timeout=1800)), \
             mock.patch.object(orch.config, "get_agent_job_timeout", return_value=3600), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=False), \
             mock.patch.object(orch, "_autofile") as autofile:
            orch.run_evidence_agent("u-1")
        autofile.assert_not_called()
        self.assertIn("30s of job time left",
                      MDoss.record_filing_decline.call_args.args[1]["skipped"])

    def test_the_filer_waits_for_the_lock_only_with_time_beyond_its_margin(self):
        now = [0.0]

        async def _slow(*, crash, tools_cfg=None, llm_cfg=None, recorder=None, extra=None):
            now[0] = 1000.0
            return _lead_result()

        pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _slow), \
             mock.patch.object(orch, "_clock", lambda: now[0]), \
             mock.patch.object(orch.config, "get_agent_job_timeout", return_value=3600), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=False), \
             mock.patch.object(orch, "_autofile") as autofile:
            orch.run_evidence_agent("u-1")
        self.assertEqual(autofile.call_args.kwargs["lock_wait"],
                         3600 - 1000 - orch._PUBLISH_MARGIN_S)

    def test_autofile_passes_the_lock_wait_to_the_filer(self):
        with mock.patch("crashclouseau.bugzilla_apply.autofile_bug",
                        return_value={"filed": False, "skipped": "autofile disabled"}) as filer, \
             mock.patch.object(orch.models.CrashStack, "get_by_uuid",
                               return_value=([], {"uuid": "u-1"})):
            orch._autofile("u-1", {"dossier": {}}, {"verdict": "actionable", "confidence": 70},
                           lock_wait=42)
        self.assertEqual(filer.call_args.kwargs["lock_wait"], 42)

    def test_job_timeout_sources(self):
        with mock.patch.object(orch.config, "get_agent_job_timeout", return_value=3600):
            for job, expected in ((None, 3600),                          # outside RQ
                                  (mock.Mock(timeout=1800), 1800),       # the job's own
                                  (mock.Mock(timeout="1800"), 1800),
                                  (mock.Mock(timeout=None), 3600),       # no usable value
                                  (mock.Mock(timeout=-1), None)):        # RQ: no timeout
                with self.subTest(job=job), \
                     mock.patch.object(orch, "_current_job", return_value=job):
                    self.assertEqual(orch._job_timeout(), expected)

    def test_the_half_the_job_rule_reads_the_jobs_timeout(self):
        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": "high"}
        with self._triage(_strong_result()), \
             mock.patch.object(orch.config, "get_llm", return_value=llm), \
             mock.patch.object(orch, "_current_job", return_value=mock.Mock(timeout=1800)), \
             mock.patch.object(orch.config, "get_agent_job_timeout", return_value=3600), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=True):
            _r, conf = orch._confirm_before_publishing(
                "u-1", dict(_SEED), _lead_result(), llm, {}, started=orch._clock() - 1000)
        self.assertEqual(self.calls, [])
        self.assertIn("of the 1800s job timeout", conf["skipped"])

    def test_a_paid_failure_merges_its_tokens(self):
        from crashclouseau.agent.errors import MissingHandoffError

        exc = MissingHandoffError("no handoff", raw_result="x", cost_usd=2.0, num_turns=9,
                                  input_tokens=100, output_tokens=200, cache_read_tokens=300)
        first = _lead_result(cost=1.0)
        first.input_tokens, first.output_tokens, first.cache_read_tokens = 10, 20, 30
        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": "high"}
        with self._triage(exc), \
             mock.patch.object(orch.config, "get_llm", return_value=llm), \
             mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                        return_value=True):
            result, conf = orch._confirm_before_publishing("u-1", dict(_SEED), first, llm, {})
        self.assertIs(result, first)
        self.assertAlmostEqual(result.total_cost_usd, 3.0)
        self.assertEqual((result.input_tokens, result.output_tokens, result.cache_read_tokens),
                         (110, 220, 330))
        self.assertEqual(conf["cost_usd"], 2.0)

    def test_an_agreeing_actionable_pass_waives_the_floor(self):
        done, MVerd, _gate, autofile = self._run(_actionable_result(), _actionable_result())
        self.assertEqual(self.floor_waivers, ["pending"])
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "actionable")
        self.assertEqual(done.kwargs["payload"]["publish_confirmation"]["floor_waiver"],
                         "agreed")
        self.assertEqual(autofile.call_args.args[1]["publish_confirmation"]["floor_waiver"],
                         "agreed")

    def test_another_origin_or_verdict_disagrees(self):
        for name, confirmed in (("origin", _actionable_result(node="fff000111222")),
                                ("lead", _lead_result()),
                                ("abstain", _abstain_result())):
            with self.subTest(name):
                done, _MVerd, _gate, _autofile = self._run(_actionable_result(), confirmed)
                self.assertEqual(done.kwargs["payload"]["publish_confirmation"]["floor_waiver"],
                                 "disagreed")

    def test_disputed_origins_need_the_same_failing_line(self):
        permalink = "https://searchfox.org/firefox-main/source/dom/base/Foo.cpp#L{}"
        for line, waiver in ((122, "same_line"), (300, "disagreed")):
            with self.subTest(line=line):
                first = _actionable_result()
                confirmed = _actionable_result(node="fff000111222")
                for result, at in ((first, 120), (confirmed, line)):
                    result.dossier.verdict.mechanism.citations = [
                        _SF.model_copy(update={"permalink": permalink.format(at)})]
                done, _MVerd, _gate, autofile = self._run(first, confirmed)
                conf = done.kwargs["payload"]["publish_confirmation"]
                self.assertEqual(conf["floor_waiver"], waiver)
                self.assertEqual(conf["first_pass"]["citations"], [["dom/base/foo.cpp", 120]])
                self.assertEqual(conf["first_pass"]["candidate_bug"], 42)
                corro = autofile.call_args.args[1]["dossier"].get("corroborations") or {}
                self.assertEqual(corro.get("actionable_origin_disputed"),
                                 {"node": "abc123def456", "bug": 42} if waiver == "same_line" else None)

    def test_cited_lines_are_crash_side_code(self):
        cites = [
            {"kind": "stack_frame", "filename": "hg:hg.mozilla.org/mozilla-central:dom/base/Foo.cpp:abcdef",
             "line": 12},
            {"kind": "stack_frame", "filename": "gfx\\wr\\src\\Renderer.rs", "line": 5},
            {"kind": "searchfox", "permalink": "https://searchfox.org/m/source/gfx/wr/src/gl.rs#3622-3626"},
            {"kind": "searchfox",
             "permalink": "https://searchfox.org/m/rev/0123456789abcdef/dom/base/Foo.cpp#L14"},
            {"kind": "diff_line", "filename": "dom/base/Bar.cpp", "line": 7},
            {"kind": "searchfox", "permalink": "https://searchfox.org/x#1"},
            {"kind": "stack_frame", "filename": "", "line": 9},
        ]
        self.assertEqual(orch._cited_lines(cites), [
            ["dom/base/foo.cpp", 12], ["dom/base/foo.cpp", 14], ["gfx/wr/src/gl.rs", 3622],
            ["gfx/wr/src/renderer.rs", 5]])

    def test_files_sharing_a_name_are_not_the_same_line(self):
        confirmed = _actionable_result(node="fff000111222")
        confirmed.dossier.verdict.mechanism.citations = [
            _SF.model_copy(update={"permalink": "https://searchfox.org/m/source/gfx/example/mod.rs#121"})]
        first = {"verdict": "actionable", "citations": [["dom/example/mod.rs", 120]]}
        self.assertEqual(orch._actionable_floor_waiver(first, confirmed), "disagreed")
        first["citations"] = [["gfx/example/mod.rs", 120]]
        self.assertEqual(orch._actionable_floor_waiver(first, confirmed), "same_line")

    def test_a_stack_frame_and_a_searchfox_range_of_one_line_agree(self):
        confirmed = _actionable_result(node="fff000111222")
        confirmed.dossier.verdict.mechanism.citations = [
            _SF.model_copy(update={"permalink": "https://searchfox.org/m/source/dom/base/Foo.cpp#L121"})]
        first = {"verdict": "actionable",
                 "citations": orch._cited_lines([{"kind": "stack_frame",
                                                  "filename": "dom/base/Foo.cpp", "line": 120}])}
        self.assertEqual(orch._actionable_floor_waiver(first, confirmed), "same_line")
        first["verdict"] = "lead"
        self.assertEqual(orch._actionable_floor_waiver(first, confirmed), "disagreed")

    def test_origins_compare_on_the_short_node(self):
        first = {"verdict": "actionable", "candidate": "ABC123DEF456"}
        self.assertEqual(orch._actionable_floor_waiver(
            first, _actionable_result(node="abc123def4567890abcdef")), "agreed")
        self.assertEqual(orch._actionable_floor_waiver(
            {"verdict": "actionable", "candidate": None}, _actionable_result(node=None)), "disagreed")

    def test_a_lead_is_not_offered_the_waiver(self):
        done, _MVerd, _gate, _autofile = self._run(_lead_result(), _strong_result())
        self.assertEqual(self.floor_waivers, [None])
        self.assertNotIn("floor_waiver", done.kwargs["payload"]["publish_confirmation"])

    def test_hangs_ooms_and_stack_overflows_keep_the_floor(self):
        seeds = {
            "shutdown hang": dict(_SEED, signature="shutdownhang | Foo"),
            "hang report": dict(_SEED, raw_crash={"report_type": "hang",
                                                  "ipc_channel_error": "ShutDownKill"}),
            "OOM signature": dict(_SEED, signature="OOM | large | Foo"),
            "OOM reason": dict(_SEED, raw_crash={"moz_crash_reason": "[unhandlable oom] x"}),
            "Java OOM": dict(_SEED, signature="java.lang.OutOfMemoryError: at Foo.bar"),
            "stack overflow signature": dict(_SEED, signature="stackoverflow | Foo"),
            "stack overflow reason": dict(_SEED, raw_crash={"reason": "EXCEPTION_STACK_OVERFLOW"}),
            "stack overflow crash type": dict(_SEED, raw_crash={"json_dump": {"crash_info": {
                "type": "EXCEPTION_STACK_OVERFLOW"}}}),
            "Java stack overflow": dict(_SEED, signature="java.lang.StackOverflowError: at A.b"),
            "Java stack overflow cause": dict(
                _SEED, signature="java.lang.RuntimeException: at A.b",
                raw_crash={"java_exception": {"exception": {"values": [
                    {"stacktrace": {"module": "java.lang", "type": "StackOverflowError"}},
                    {"stacktrace": {"module": "java.lang", "type": "RuntimeException"}}]}}}),
        }
        for name, seed in seeds.items():
            with self.subTest(name):
                self.assertEqual(self._offered(seed), (None, False))
        # A frame name is not the exception class.
        seed = dict(_SEED, signature="java.lang.IllegalStateException: at "
                                     "OutOfMemoryErrorHandler.report")
        self.assertEqual(self._offered(seed), ("pending", True))

    def _offered(self, seed):
        llm = {"principal": {"model": "opus", "effort": "medium"}, "publish_effort": "high"}
        with self._triage(_actionable_result()), \
                mock.patch.object(orch.config, "get_llm", return_value=llm), \
                mock.patch("crashclouseau.bugzilla_apply.passes_local_filing_gates",
                           return_value=True):
            self.floor_waivers.clear()
            _result, conf = orch._confirm_before_publishing(
                "u-1", seed, _actionable_result(), llm, {})
        return self.floor_waivers[-1], "floor_waiver" in conf

    def test_the_filer_is_handed_the_recorded_waiver(self):
        for confirmation, expected in (({"floor_waiver": "agreed"}, "agreed"), (None, None)):
            payload = {"dossier": {}}
            if confirmation:
                payload["publish_confirmation"] = confirmation
            with self.subTest(expected=expected), \
                    mock.patch.object(orch.models, "Dossier"), \
                    mock.patch("crashclouseau.samesite.record_for_dossier"), \
                    mock.patch("crashclouseau.bugzilla_apply.autofile_bug",
                               return_value={"filed": False, "skipped": "x"}) as filer:
                orch._autofile("u-1", payload, {"verdict": "actionable", "confidence": 70})
            self.assertEqual(filer.call_args.kwargs["floor_waiver"], expected)

    def test_a_medium_actionable_verdict_is_planned_at_the_rung_and_confirmed(self):
        done, MVerd, gate, _autofile = self._run(
            _actionable_result(confidence=Confidence.medium), _actionable_result())
        self.assertEqual(gate.call_args.args[3:], ("actionable", 70))
        self.assertEqual(self.dry_runs, [("actionable", 70)])
        self.assertEqual(self.floor_waivers, ["pending"])
        self.assertEqual(self.calls, ["medium", "high"])
        self.assertEqual((MVerd.set.call_args.kwargs["verdict"],
                          MVerd.set.call_args.kwargs["confidence"]), ("actionable", 70))
        conf = done.kwargs["payload"]["publish_confirmation"]
        self.assertEqual(conf["first_pass"]["confidence"], 50)
        self.assertEqual(conf["floor_waiver"], "agreed")

    def test_a_confirmation_that_stays_medium_keeps_its_rung(self):
        done, MVerd, _gate, autofile = self._run(
            _actionable_result(confidence=Confidence.medium),
            _actionable_result(confidence=Confidence.medium))
        self.assertEqual(MVerd.set.call_args.kwargs["confidence"], 50)
        self.assertEqual(autofile.call_args.args[2]["confidence"], 50)

    def test_the_planning_rung(self):
        seed = dict(_SEED)

        def planned(result, cfg=None):
            with mock.patch.object(orch.config, "get_agent_autofile", return_value=dict(
                    {"min_confidence": 70, "verdicts": ["lead", "culprit", "actionable"],
                     "confirm_min_confidence": 50}, **(cfg or {}))):
                if result.dossier and result.dossier.verdict:
                    result.dossier.raw_verdict = result.dossier.raw_verdict or \
                        result.dossier.verdict.model_copy(deep=True)
                return orch._planning_confidence(seed, result, orch._verdict_row(result))

        self.assertEqual(planned(_lead_result()), 70)
        self.assertEqual(planned(_actionable_result(confidence=Confidence.medium)), 70)
        self.assertEqual(planned(_actionable_result()), 70)
        self.assertEqual(planned(_actionable_result(confidence=Confidence.low)), 25)
        self.assertEqual(planned(_lead_result(), {"confirm_min_confidence": None}), 50)
        self.assertEqual(planned(_lead_result(), {"verdicts": ["culprit"]}), 50)
        # Model: 70; after gates: 50.
        lowered = _lead_result()
        lowered.dossier.raw_verdict = lowered.dossier.verdict.model_copy(
            update={"confidence": Confidence.probable})
        self.assertEqual(planned(lowered), 50)
        # Promotion then clamp: 50 -> 70 -> 50.
        clamped = _lead_result()
        clamped.dossier.corroborations = {"fault_address_offset_match": True,
                                          "stale_signature_clamped": True}
        self.assertEqual(planned(clamped), 50)
        promoted = _lead_result()
        promoted.dossier.corroborations = {"fault_address_offset_match": True}
        self.assertEqual(planned(promoted), 70)

    def test_a_failed_confirming_pass_keeps_the_first(self):
        done, MVerd, _gate, autofile = self._run(_lead_result(), RuntimeError("boom"))
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "lead")
        self.assertEqual(MVerd.set.call_args.kwargs["effort"], "medium")
        self.assertIn("boom", done.kwargs["payload"]["publish_confirmation"]["error"])
        self.assertEqual(autofile.call_args.args[2]["verdict"], "lead")


class TestOwnJobIdWiring(unittest.TestCase):
    """The model-level arms are useless if the call site never passes the id — and
    deleting both kwargs left the whole suite green before these existed."""

    def _patches(self):
        return TestRunEvidenceAgent._patches(self)

    def test_both_liveness_checks_get_our_own_job_id(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        MDoss.skip_triage.return_value = False
        MDoss.claim_running.return_value = True
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_current_job", return_value=mock.Mock(id="job-abc")), \
             mock.patch.object(orch.config, "get_agent_skip_if_existing", return_value=True), \
             mock.patch.object(orch, "_proto_already_triaged", return_value=False), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_abstain_result())):
            orch.run_evidence_agent("u-1")
        self.assertEqual(MDoss.skip_triage.call_args.kwargs.get("own_job_id"), "job-abc")
        self.assertEqual(MDoss.claim_running.call_args.kwargs.get("own_job_id"), "job-abc")

    def test_outside_a_worker_it_degrades_to_the_old_behaviour(self):
        # `_current_job()` is None in unit tests and direct calls; the id must then be
        # None, i.e. neither arm can fire.
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        MDoss.skip_triage.return_value = False
        MDoss.claim_running.return_value = True
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_current_job", return_value=None), \
             mock.patch.object(orch.config, "get_agent_skip_if_existing", return_value=True), \
             mock.patch.object(orch, "_proto_already_triaged", return_value=False), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_abstain_result())):
            orch.run_evidence_agent("u-1")
        self.assertIsNone(MDoss.claim_running.call_args.kwargs.get("own_job_id"))


class TestOwnInterruptedRun(unittest.TestCase):
    """Retries wait until their own running dossier can be reclaimed."""

    def _dossier(self, quiet_s, job_id="job-abc", status="running", naive=False):
        updated = datetime.now(timezone.utc) - timedelta(seconds=quiet_s)
        if naive:
            updated = updated.replace(tzinfo=None)
        return mock.Mock(status=status, updated=updated, payload={"job_id": job_id})

    def test_the_wait_until_the_row_may_be_reclaimed(self):
        reclaim = orch.models._OWN_JOB_RECLAIM_AFTER_S
        with mock.patch.object(orch.models, "Dossier") as MDoss:
            MDoss.get_by_uuid.return_value = self._dossier(60)
            self.assertAlmostEqual(orch._own_run_wait("u-1", "job-abc"), reclaim - 60 + 1,
                                   delta=2)
            MDoss.get_by_uuid.return_value = self._dossier(60, naive=True)
            self.assertAlmostEqual(orch._own_run_wait("u-1", "job-abc"), reclaim - 60 + 1,
                                   delta=2)
            for d in (self._dossier(reclaim + 10), self._dossier(60, job_id="other"),
                      self._dossier(60, status="done"), None):
                MDoss.get_by_uuid.return_value = d
                self.assertEqual(orch._own_run_wait("u-1", "job-abc"), 0)
            MDoss.get_by_uuid.reset_mock()
            self.assertEqual(orch._own_run_wait("u-1", None), 0)
            MDoss.get_by_uuid.assert_not_called()

    def test_the_retry_comes_back_instead_of_skipping(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
        MDoss.get_by_uuid.return_value = self._dossier(60)
        with pD, pV, pC, pS as seed, pSc, \
             mock.patch.object(orch, "_current_job", return_value=mock.Mock(id="job-abc")), \
             mock.patch.object(orch.config, "get_agent_skip_if_existing", return_value=True):
            out = orch.run_evidence_agent("u-1")
            forced = orch.run_evidence_agent("u-1", force=True)
        for res in (out, forced):
            self.assertIsInstance(res, orch.Retry)
            self.assertEqual(res.max, 1)
            self.assertAlmostEqual(res.intervals[0], orch.models._OWN_JOB_RECLAIM_AFTER_S - 60
                                   + 1 + orch._OWN_RETRY_MARGIN_S, delta=2)
        seed.assert_not_called()
        MDoss.skip_triage.assert_not_called()
        MDoss.claim_running.assert_not_called()

    def test_a_second_interruption_gets_its_own_wait(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = TestRunEvidenceAgent._patches(self)
        MDoss.get_by_uuid.return_value = self._dossier(60)
        for used, expected in ((None, 1), (1, 2), (2, 3)):
            job = mock.Mock(id="job-abc", number_of_retries=used)
            with pD, pV, pC, pS, pSc, \
                 mock.patch.object(orch, "_current_job", return_value=job), \
                 mock.patch.object(orch.config, "get_agent_skip_if_existing", return_value=True):
                self.assertEqual(orch.run_evidence_agent("u-1").max, expected)


class TestLiveJobUuids(unittest.TestCase):
    """`_live_job_uuids` matches on the job's first ARG, not on a recorded job_id: a job
    that is still queued has never had its id written to the dossier (`set_job_id` runs
    when the run STARTS), and that is precisely the state we need to recognise."""

    def _queue(self, queued_ids, jobs):
        q = mock.MagicMock()
        q.get_job_ids.return_value = list(queued_ids)
        q.job_class.fetch_many.return_value = jobs
        return q

    def _run(self, q, registry_ids=()):
        reg = mock.MagicMock()
        reg.return_value.get_job_ids.return_value = list(registry_ids)
        with mock.patch("rq.registry.StartedJobRegistry", reg), \
             mock.patch("rq.registry.ScheduledJobRegistry", reg), \
             mock.patch("rq.registry.DeferredJobRegistry", reg):
            return orch._live_job_uuids(q)

    def test_collects_the_uuid_from_each_job(self):
        jobs = [mock.Mock(args=("u1",)), mock.Mock(args=("u2",))]
        self.assertEqual(self._run(self._queue(["j1", "j2"], jobs)), {"u1", "u2"})

    def test_includes_the_registries_not_just_the_queue(self):
        # A job parked for an RQ retry lives in ScheduledJobRegistry, not on the queue --
        # `Retry(...)` is how a transient failure is requeued, and that run is alive.
        jobs = [mock.Mock(args=("scheduled",))]
        q = self._queue([], jobs)
        self.assertEqual(self._run(q, registry_ids=["s1"]), {"scheduled"})

    def test_tolerates_an_expired_job_and_an_argless_one(self):
        # fetch_many yields None for an id that expired between listing and fetching.
        jobs = [None, mock.Mock(args=()), mock.Mock(args=("real",))]
        self.assertEqual(self._run(self._queue(["a", "b", "c"], jobs)), {"real"})

    def test_empty_queue_short_circuits_without_fetching(self):
        q = self._queue([], [])
        self.assertEqual(self._run(q), set())
        q.job_class.fetch_many.assert_not_called()

    def test_reap_gives_up_past_cap(self):
        # A crash that keeps orphaning must be failed VISIBLY, not re-enqueued forever.
        q = mock.MagicMock()
        with mock.patch.object(orch.models.Dossier, "get_stale_running",
                               return_value=["oomer"]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending", return_value=[]), \
             mock.patch.object(orch.models.Dossier, "bump_reap_attempts", return_value=3), \
             mock.patch.object(orch.config, "get_agent_reap_max_attempts", return_value=2), \
             mock.patch.object(orch.models.Dossier, "set_status") as set_status, \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            n = orch.reap_stale_agent_jobs()
        self.assertEqual(n, 0)                 # nothing re-enqueued
        q.enqueue_call.assert_not_called()     # gave up instead of re-running
        set_status.assert_called_once()
        self.assertEqual(set_status.call_args.args[0], "oomer")
        self.assertEqual(set_status.call_args.args[1], "error")

    def test_reap_still_reenqueues_within_cap(self):
        # A one-off transient orphan (attempt within cap) is still retried.
        q = mock.MagicMock()
        with mock.patch.object(orch.models.Dossier, "get_stale_running",
                               return_value=["blip"]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending", return_value=[]), \
             mock.patch.object(orch.models.Dossier, "bump_reap_attempts", return_value=2), \
             mock.patch.object(orch.config, "get_agent_reap_max_attempts", return_value=2), \
             mock.patch.object(orch.models.Dossier, "set_status") as set_status, \
             mock.patch.object(orch.worker, "get_queue", return_value=q):
            n = orch.reap_stale_agent_jobs()
        self.assertEqual(n, 1)
        q.enqueue_call.assert_called_once()
        set_status.assert_not_called()

    def test_reap_noop_when_none(self):
        with mock.patch.object(orch.models.Dossier, "get_stale_running", return_value=[]), \
             mock.patch.object(orch.models.Dossier, "get_stale_pending", return_value=[]), \
             mock.patch.object(orch.worker, "get_queue") as gq:
            self.assertEqual(orch.reap_stale_agent_jobs(), 0)
        gq.assert_not_called()

    def test_reap_never_raises(self):
        with mock.patch.object(orch.models.Dossier, "get_stale_running",
                               side_effect=RuntimeError("db down")):
            self.assertEqual(orch.reap_stale_agent_jobs(), 0)  # swallowed

    def test_reap_pushes_app_context_off_main_thread(self):
        # The clock runs the reaper on an APScheduler pool thread with no Flask app
        # context; the reaper must push one or its DB query raises. Run it on a fresh
        # thread and assert the DB call sees an app context.
        import threading
        import flask
        seen = {}

        def _fake_get_stale(stale):
            seen["ctx"] = flask.has_app_context()
            return []

        def _run():
            with mock.patch.object(orch.models.Dossier, "get_stale_running",
                                   side_effect=_fake_get_stale), \
                 mock.patch.object(orch.models.Dossier, "get_stale_pending",
                                   return_value=[]):
                orch.reap_stale_agent_jobs()

        t = threading.Thread(target=_run)
        t.start()
        t.join()
        self.assertTrue(seen.get("ctx"))  # reaper established an app context off-thread


class TestBuildSeed(OfflineSeedMixin, unittest.TestCase):
    def test_none_for_unknown_uuid(self):
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=({}, {})):
            self.assertIsNone(orch.build_seed("u-x"))

    def test_none_when_no_changesets(self):
        res = {"frames": [{"stackpos": 0, "function": "f", "filename": "a.cpp",
                           "line": 1, "changesets": {}}]}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})):
            self.assertIsNone(orch.build_seed("u-x"))

    def test_seed_built(self):
        res = {"frames": [{"stackpos": 0, "function": "Foo::Bar", "filename": "a.cpp",
                           "line": 42, "changesets": {"abc": {"score": 3}}}]}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})), \
             mock.patch.object(orch.models.UUID, "get_info",
                               return_value={"signature": "Foo::Bar", "channel": "nightly",
                                             "product": "Firefox", "buildid": "x", "version": "1"}), \
             mock.patch("crashclouseau.inspector.get_crash_data", return_value={}):
            seed = orch.build_seed("u-1")
        self.assertEqual(seed["uuid"], "u-1")
        self.assertEqual(seed["signature"], "Foo::Bar")
        self.assertIn("Foo::Bar", seed["stack"])

    def test_seed_candidates_ranked_and_deduped(self):
        res = {"frames": [
            {"stackpos": 0, "function": "F", "filename": "a.cpp", "line": 1,
             "changesets": {"n1": {"score": 3, "bugid": 111, "backedout": False},
                            "n2": {"score": 9, "bugid": 222, "backedout": True}}},
            {"stackpos": 1, "function": "G", "filename": "b.cpp", "line": 2,
             "changesets": {"n1": {"score": 5, "bugid": 111, "backedout": False}}},
        ]}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})), \
             mock.patch.object(orch.models.UUID, "get_info",
                               return_value={"signature": "F", "channel": "nightly",
                                             "product": "Firefox", "buildid": "x", "version": "1"}), \
             mock.patch("crashclouseau.inspector.get_crash_data", return_value={}):
            seed = orch.build_seed("u-1")
        cands = seed["candidates"]
        self.assertEqual([c["node"] for c in cands], ["n2", "n1"])  # by score desc
        self.assertEqual(
            cands[0],
            {"node": "n2", "score": 9, "bug": 222, "backedout": True,
             "pushdate": None, "noise": False},
        )
        self.assertEqual(cands[1]["score"], 5)  # n1 deduped to its max score across frames

    def test_seed_surfaces_pushdate_and_inlines(self):
        res = {"frames": [
            {"stackpos": 4, "function": "nsGenericHTMLElement::AfterSetAttr",
             "filename": "nsGenericHTMLElement.cpp", "line": 960,
             "changesets": {"d86be929745b": {"score": 7, "bugid": 2053211,
                                             "backedout": False,
                                             "pushdate": "2026-07-10T12:00:00"}}},
        ]}
        raw = {"json_dump": {"crashing_thread": {"frames": [
            {"frame": 4, "function": "nsGenericHTMLElement::AfterSetAttr",
             "inlines": [{"function": "HashString"},
                         {"function": "nsTStringRepr::Length"}]},
        ]}}}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})), \
             mock.patch.object(orch.models.UUID, "get_info",
                               return_value={"signature": "S", "channel": "nightly",
                                             "product": "Firefox", "buildid": "x", "version": "1"}), \
             mock.patch("crashclouseau.inspector.get_crash_data", return_value=raw):
            seed = orch.build_seed("u-1")
        # pushdate is no longer dropped
        self.assertEqual(seed["candidates"][0]["pushdate"], "2026-07-10T12:00:00")
        # the inlined leaf functions (invisible before) reach the agent's stack text
        self.assertIn("inlined: HashString, nsTStringRepr::Length", seed["stack"])

    def test_inlines_by_stackpos_shapes_and_degradation(self):
        # crashing_thread as a dict
        raw = {"json_dump": {"crashing_thread": {"frames": [
            {"frame": 0, "inlines": [{"function": "A"}]},
            {"frame": 1},  # no inlines
        ]}}}
        self.assertEqual(orch._inlines_by_stackpos(raw), {0: ["A"]})
        # threads[idx] shape
        raw2 = {"json_dump": {"crashing_thread": 1, "threads": [
            {"frames": []},
            {"frames": [{"frame": 3, "inlines": [{"function": "B"}]}]},
        ]}}
        self.assertEqual(orch._inlines_by_stackpos(raw2), {3: ["B"]})
        # garbage degrades to {}
        self.assertEqual(orch._inlines_by_stackpos(None), {})
        self.assertEqual(orch._inlines_by_stackpos({"json_dump": {}}), {})

    def test_seed_downranks_anchor_frame_only_candidate(self):
        # A candidate supported ONLY by a universal anchor frame is down-ranked below a
        # lower-raw-score candidate on a real frame (#15 phase 3), never dropped.
        res = {"frames": [
            {"stackpos": 0, "function": "MessageLoop::Run", "filename": "ipc/x.cpp",
             "line": 1, "changesets": {"anchor": {"score": 100, "bugid": 1, "backedout": False}}},
            {"stackpos": 1, "function": "RealCode::doThing", "filename": "dom/y.cpp",
             "line": 2, "changesets": {"real": {"score": 5, "bugid": 2, "backedout": False}}},
        ]}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})), \
             mock.patch.object(orch.models.UUID, "get_info",
                               return_value={"channel": "nightly"}), \
             mock.patch.object(orch.models.Node, "authors_for", return_value={}), \
             mock.patch("crashclouseau.inspector.get_crash_data", return_value={}):
            seed = orch.build_seed("u-1")
        cands = {c["node"]: c for c in seed["candidates"]}
        self.assertTrue(cands["anchor"]["noise"])
        self.assertFalse(cands["real"]["noise"])
        # 100*0.1=10 > 5, so anchor still ranks first here — but it's tagged noise so
        # the agent/prompt down-ranks it; the raw score is preserved for fidelity.
        self.assertEqual(cands["anchor"]["score"], 100)
        self.assertEqual([c["node"] for c in seed["candidates"]], ["anchor", "real"])

    def test_candidate_on_real_and_anchor_frame_not_noise(self):
        # A node supported by BOTH an anchor frame and a real code frame is NOT tagged
        # noise (regression: the per-node all-noise fix), and keeps its max raw score.
        res = {"frames": [
            {"stackpos": 0, "function": "MessageLoop::Run", "filename": "ipc/x.cpp",
             "line": 1, "changesets": {"both": {"score": 100, "bugid": 1, "backedout": False}}},
            {"stackpos": 1, "function": "RealCode::doThing", "filename": "dom/y.cpp",
             "line": 2, "changesets": {"both": {"score": 5, "bugid": 1, "backedout": False}}},
        ]}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})), \
             mock.patch.object(orch.models.UUID, "get_info", return_value={"channel": "nightly"}), \
             mock.patch.object(orch.models.Node, "authors_for", return_value={}), \
             mock.patch("crashclouseau.inspector.get_crash_data", return_value={}):
            seed = orch.build_seed("u-1")
        both = {c["node"]: c for c in seed["candidates"]}["both"]
        self.assertFalse(both["noise"])
        self.assertEqual(both["score"], 100)

    def test_ubiquitous_symbol_frame_is_noise(self):
        # A frame whose FUNCTION is a ubiquitous primitive (not just its path) is noise.
        res = {"frames": [
            {"stackpos": 0, "function": "mozilla::HashMap<int>::lookup", "filename": "dom/z.cpp",
             "line": 1, "changesets": {"n": {"score": 9, "bugid": 1, "backedout": False}}},
        ]}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})), \
             mock.patch.object(orch.models.UUID, "get_info", return_value={"channel": "nightly"}), \
             mock.patch.object(orch.models.Node, "authors_for", return_value={}), \
             mock.patch("crashclouseau.inspector.get_crash_data", return_value={}):
            seed = orch.build_seed("u-1")
        self.assertTrue(seed["candidates"][0]["noise"])

    def test_seed_attaches_area_experts(self):
        res = {"frames": [
            {"stackpos": 0, "function": "F", "filename": "dom/a.cpp", "line": 1,
             "changesets": {"n1": {"score": 9, "bugid": 111, "backedout": False}}},
        ]}
        authors = {"n1": {"email": "dev@m.org", "real": "Dev", "nick": "d",
                          "bug": 111, "backedout": False}}
        with mock.patch.object(orch.models.CrashStack, "get_by_uuid", return_value=(res, {})), \
             mock.patch.object(orch.models.UUID, "get_info",
                               return_value={"channel": "nightly"}), \
             mock.patch.object(orch.models.Node, "authors_for", return_value=authors), \
             mock.patch("crashclouseau.inspector.get_crash_data", return_value={}):
            seed = orch.build_seed("u-1")
        self.assertEqual(len(seed["experts"]), 1)
        self.assertEqual(seed["experts"][0]["email"], "dev@m.org")
        self.assertIn("n1", seed["experts"][0]["reason"])


class TestRunEvidenceAgent(unittest.TestCase):
    def setUp(self):
        # Default: proto-signature not seen (so runs proceed). The dedicated dedup test
        # overrides this locally. Avoids these tests hitting the real DB-less query.
        p = mock.patch.object(orch, "_proto_already_triaged", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def _patches(self):
        MDoss = mock.MagicMock()
        MDoss.get_by_uuid.return_value = None
        MDoss.skip_triage.return_value = False  # not skipped (no dossier / fresh run)
        MDoss.claim_running.return_value = True  # this worker wins the atomic claim
        MVerd = mock.MagicMock()
        return (
            mock.patch.object(orch.models, "Dossier", MDoss),
            mock.patch.object(orch.models, "Verdict", MVerd),
            mock.patch.object(orch.models, "commit"),
            mock.patch.object(orch, "build_seed", return_value=dict(_SEED)),
            mock.patch.object(orch, "_seed_score", return_value=5),
            MDoss,
            MVerd,
        )

    def _done_upsert(self, MDoss):
        for c in MDoss.upsert.call_args_list:
            if c.kwargs.get("status") == "done":
                return c
        return None

    def test_happy_strong_persists_culprit(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_strong_result())):
            orch.run_evidence_agent("u-1")
        self.assertIsNotNone(self._done_upsert(MDoss))
        MVerd.set.assert_called_once()
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "culprit")
        self.assertEqual(MVerd.set.call_args.kwargs["confidence"], 85)

    _HARDWARE_SEED = dict(_SEED, hardware_noise={
        "reports": 124, "bit_flip_reports": 62, "bit_flip_rate": 0.5, "bit_flip_aligned": 0,
        "broken_cpu_reports": 0, "broken_cpu_rate": 0.0, "cpu_reports": None, "cpu_terms": None,
        "top_cpu_term": None, "top_cpu_share": None}, signature_report_count=124)
    _BIT_FLIP_CFG = {"enabled": True, "min_confidence": 50, "max_reports": 1,
                     "min_signature_reports": 5, "max_bit_flip_rate": 0.2,
                     "max_broken_cpu_rate": 0.7}

    _REAL_LOOKUP = object()

    def _hardware_run(self, seed, force=False, incomplete_fix=None, reap_attempts=None):
        pD, pV, pC, _pS, pSc, MDoss, MVerd = self._patches()
        MDoss.get_reap_attempts.return_value = reap_attempts
        triage_run = mock.AsyncMock(return_value=_lead_result())
        lookup = (contextlib.nullcontext() if incomplete_fix is self._REAL_LOOKUP else
                  mock.patch("crashclouseau.bugzilla_apply._incomplete_fix_bug",
                             return_value=incomplete_fix))
        with pD, pV, pC, pSc, lookup, \
             mock.patch.object(orch, "build_seed", return_value=dict(seed)), \
             mock.patch.object(orch.config, "get_agent_bit_flip", return_value=self._BIT_FLIP_CFG), \
             mock.patch.object(orch, "_autofile") as autofile, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", triage_run):
            orch.run_evidence_agent("u-1", force=force)
        return triage_run, MDoss, MVerd, autofile

    def test_a_mostly_hardware_signature_is_decided_without_a_run(self):
        triage_run, MDoss, MVerd, autofile = self._hardware_run(self._HARDWARE_SEED)
        triage_run.assert_not_called()
        done = self._done_upsert(MDoss)
        self.assertEqual(done.kwargs["cost_usd"], 0.0)
        payload = done.kwargs["payload"]
        self.assertEqual(payload["decided_before_run"], "bit_flip_gate")
        corr = payload["dossier"]["corroborations"]
        self.assertTrue(corr["hardware_noise_signature_suppressed"])
        self.assertEqual(corr["signature_bit_flip_rate"], 0.5)
        self.assertIn("mostly hardware error", payload["dossier"]["verdict"]["abstain_reason"])
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "abstain")
        autofile.assert_called_once()
        self.assertNotIn("reap_attempts", payload)

    def test_a_flat_hot_engine_signature_is_decided_without_a_run(self):
        seed = dict(_SEED, product="Firefox", buildid="20261019073400",
                    signature_first_seen_ever="20190619235516",
                    frames=[{"filename": "js/src/vm/BytecodeUtil.cpp"}])
        with mock.patch.object(orch.config, "get_agent_hot_engine",
                               return_value={"enabled": True, "paths": ("js/src/",)}), \
                mock.patch("crashclouseau.sigtrend.rate_unchanged", return_value=True), \
                mock.patch.object(orch, "_spike_reopens", return_value=False), \
                mock.patch.object(orch, "_hardware_decided_before_run", return_value=None), \
                mock.patch.object(orch.models.HotEngineAudit, "record") as record:
            triage_run, MDoss, MVerd, autofile = self._hardware_run(seed)
        triage_run.assert_not_called()
        self.assertFalse(record.call_args.args[0]["holdout"])
        done = self._done_upsert(MDoss)
        self.assertEqual(done.kwargs["cost_usd"], 0.0)
        payload = done.kwargs["payload"]
        self.assertEqual(payload["decided_before_run"], "hot_engine_gate")
        self.assertIs(payload["dossier"]["corroborations"]["hot_engine_suppressed"], True)
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "abstain")
        autofile.assert_called_once()

    def test_a_held_out_hot_engine_crash_is_analysed_and_never_filed(self):
        seed = dict(_SEED, product="Firefox", buildid="20261019073400",
                    signature_first_seen_ever="20190619235516",
                    frames=[{"filename": "js/src/vm/BytecodeUtil.cpp"}])
        with mock.patch.object(orch.config, "get_agent_hot_engine",
                               return_value={"enabled": True, "paths": ("js/src/",),
                                             "holdout_percent": 100}), \
                mock.patch("crashclouseau.sigtrend.rate_unchanged", return_value=True), \
                mock.patch.object(orch, "_spike_reopens", return_value=False), \
                mock.patch.object(orch, "_hardware_decided_before_run", return_value=None), \
                mock.patch.object(orch, "_cooldown_decided_before_run", return_value=None), \
                mock.patch.object(orch.models.HotEngineAudit, "record") as record, \
                mock.patch.object(orch.models.CrashStack, "get_by_uuid",
                                  return_value=([], {"uuid": "u-1"})), \
                mock.patch("crashclouseau.bugzilla_apply.autofile_bug",
                           return_value={"filed": False, "dry_run": True,
                                         "would_publish": "new_bug"}) as plan:
            triage_run, MDoss, MVerd, autofile = self._hardware_run(seed)
        triage_run.assert_called_once()
        self.assertEqual([c.kwargs.get("dry_run") for c in plan.call_args_list], [True])
        self.assertEqual(plan.call_args.args[4], "lead")
        self.assertEqual(triage_run.call_args.kwargs["crash"]["hot_engine_holdout"],
                         {"path": "js/src/vm/BytecodeUtil.cpp", "age_days": 2678})
        payload = self._done_upsert(MDoss).kwargs["payload"]
        self.assertNotIn("decided_before_run", payload)
        corr = payload["dossier"]["corroborations"]
        self.assertEqual((corr["hot_engine_holdout"]["decision"],
                          corr["hot_engine_holdout"]["confidence"],
                          corr["hot_engine_holdout"]["would_publish"]), ("lead", "medium", "new_bug"))
        self.assertIs(corr["hot_engine_suppressed"], True)
        self.assertEqual(payload["dossier"]["verdict"]["decision"], "abstain")
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "abstain")
        self.assertEqual(autofile.call_args.args[2]["verdict"], "abstain")
        self.assertTrue(record.call_args.args[0]["holdout"])

    def test_a_signature_a_fixed_bug_owns_still_runs(self):
        # Preserve the filer's incomplete-fix path for abstains.
        fix = {"id": 2062219, "node": "abcdef123456", "pushdate": "2026-09-01"}
        triage_run, MDoss, _MVerd, _a = self._hardware_run(self._HARDWARE_SEED, incomplete_fix=fix)
        triage_run.assert_called_once()
        self.assertNotIn("decided_before_run", self._done_upsert(MDoss).kwargs["payload"])

    def _lookup_seed(self):
        from crashclouseau import bugzilla_apply

        bugzilla_apply._FIXED_BUGS_CACHE.clear()
        self.addCleanup(bugzilla_apply._FIXED_BUGS_CACHE.clear)
        return dict(self._HARDWARE_SEED, product="Firefox", buildid="20260910095525",
                    signature_first_seen_ever="20260801000000")

    def test_a_bugzilla_outage_runs_instead_of_deciding(self):
        from crashclouseau import bugzilla_apply

        seed = self._lookup_seed()
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=OSError("BMO is down")):
            triage_run, MDoss, _V, _a = self._hardware_run(seed, incomplete_fix=self._REAL_LOOKUP)
        triage_run.assert_called_once()
        self.assertNotIn("decided_before_run", self._done_upsert(MDoss).kwargs["payload"])

    def test_a_failed_landing_query_rolls_back_and_runs(self):
        from crashclouseau import bugzilla_apply, sigage

        seed = self._lookup_seed()
        owner = {"id": 2062219, "creation_time": "2026-08-01T00:00:00Z"}
        resolved = sigage.to_datetime("20260901000000")
        with mock.patch.object(bugzilla_apply, "_fixed_bugs_about",
                               return_value=[(owner, resolved)]), \
             mock.patch.object(bugzilla_apply.models.Node, "landing_for_bug",
                               side_effect=RuntimeError("SSL connection has been closed")):
            # Isolate this rollback from unrelated database reads in run_evidence_agent.
            with mock.patch.object(orch.config, "get_agent_bit_flip",
                                   return_value=self._BIT_FLIP_CFG), \
                 mock.patch.object(orch.db.session, "rollback") as rollback:
                self.assertIsNone(orch._hardware_decided_before_run(seed))
            rollback.assert_called_once()
            triage_run, MDoss, _V, _a = self._hardware_run(seed, incomplete_fix=self._REAL_LOOKUP)
        triage_run.assert_called_once()
        self.assertNotIn("decided_before_run", self._done_upsert(MDoss).kwargs["payload"])

    def test_an_answered_lookup_with_no_fixed_bug_decides(self):
        from crashclouseau import bugzilla_apply

        seed = self._lookup_seed()
        answer = mock.Mock(raise_for_status=mock.Mock(), json=mock.Mock(return_value={"bugs": []}))
        with mock.patch.object(bugzilla_apply.net, "get", return_value=answer) as get:
            triage_run, MDoss, _V, _a = self._hardware_run(seed, incomplete_fix=self._REAL_LOOKUP)
        get.assert_called_once()
        triage_run.assert_not_called()
        self.assertEqual(self._done_upsert(MDoss).kwargs["payload"]["decided_before_run"],
                         "bit_flip_gate")

    def test_a_recovered_job_keeps_its_reap_counter(self):
        _t, MDoss, _V, _a = self._hardware_run(self._HARDWARE_SEED, reap_attempts=2)
        self.assertEqual(self._done_upsert(MDoss).kwargs["payload"]["reap_attempts"], 2)

    def test_a_retrigger_and_a_clean_signature_still_run(self):
        clean = dict(self._HARDWARE_SEED, hardware_noise=dict(
            self._HARDWARE_SEED["hardware_noise"], bit_flip_rate=0.01))
        for seed, force in ((self._HARDWARE_SEED, True), (clean, False), (_SEED, False)):
            with self.subTest(force=force, noise=seed.get("hardware_noise")):
                triage_run, MDoss, _MVerd, _a = self._hardware_run(seed, force=force)
                triage_run.assert_called_once()
                self.assertNotIn("decided_before_run", self._done_upsert(MDoss).kwargs["payload"])

    def test_the_decision_is_the_gate_itself(self):
        with mock.patch.object(orch.config, "get_agent_bit_flip", return_value=self._BIT_FLIP_CFG), \
             mock.patch("crashclouseau.bugzilla_apply._incomplete_fix_bug", return_value=None):
            decided = orch._hardware_decided_before_run(self._HARDWARE_SEED)
            self.assertEqual(decided.total_cost_usd, 0.0)
            self.assertEqual(decided.dossier.verdict.decision.value, "abstain")
            with mock.patch.object(orch.config, "get_agent_bit_flip",
                                   return_value=dict(self._BIT_FLIP_CFG, enabled=False)):
                self.assertIsNone(orch._hardware_decided_before_run(self._HARDWARE_SEED))

    _TEST_CASE_SEED = dict(_SEED, raw_crash={
        "url": "https://bug12345.bmoattachments.org/attachment.cgi?id=1"})

    def test_bugzilla_attachment_urls_are_test_cases(self):
        is_test_case = orch.utils.is_test_case_page
        self.assertTrue(is_test_case("https://BUG12.BMOATTACHMENTS.ORG/attachment.cgi?id=1"))
        self.assertTrue(is_test_case("https://bmoattachments.org/attachment.cgi?id=1"))
        self.assertTrue(is_test_case("https://bugzilla.mozilla.org/attachment.cgi?id=1"))

    def test_other_urls_are_not_test_cases(self):
        is_test_case = orch.utils.is_test_case_page
        self.assertFalse(is_test_case("https://bugzilla.mozilla.org/show_bug.cgi?id=1"))
        self.assertFalse(is_test_case("https://example.com/bug1.bmoattachments.org"))
        self.assertFalse(is_test_case("https://bug1.bmoattachments.org.example.com/"))
        self.assertFalse(is_test_case("http://[::1"))
        self.assertFalse(is_test_case(None))
        self.assertFalse(is_test_case(""))

    def test_a_replayed_test_case_is_decided_without_a_run_or_a_filing(self):
        from crashclouseau import bugzilla_apply

        decided = orch._test_case_decided_before_run(self._TEST_CASE_SEED)
        self.assertEqual(decided.total_cost_usd, 0.0)
        dossier = decided.dossier.model_dump(mode="json")
        self.assertIn("a Bugzilla attachment", dossier["verdict"]["abstain_reason"])
        # Protected data: neither the URL nor the bug it names is published.
        self.assertNotIn("bmoattachments", str(dossier))
        self.assertNotIn("12345", str(dossier))
        self.assertIn("test_case_suppressed", orch.models._INSTANCE_SUPPRESSED)
        # The incomplete-fix arm ignores the verdict; the suppression stops it.
        self.assertEqual(bugzilla_apply._suppressions(dossier), ["test_case_suppressed"])
        self.assertIsNone(orch._test_case_decided_before_run(_SEED))
        self.assertIsNone(orch._test_case_decided_before_run(dict(_SEED, raw_crash=None)))

    def test_the_test_case_gate_runs_first(self):
        pD, pV, pC, _pS, pSc, MDoss, _MVerd = self._patches()
        MDoss.get_reap_attempts.return_value = None
        triage_run = mock.AsyncMock(return_value=_lead_result())
        with pD, pV, pC, pSc, \
             mock.patch.object(orch, "build_seed", return_value=dict(self._TEST_CASE_SEED)), \
             mock.patch.object(orch, "_hardware_decided_before_run") as hardware, \
             mock.patch.object(orch, "_autofile") as autofile, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", triage_run):
            orch.run_evidence_agent("u-1")
        triage_run.assert_not_called()
        hardware.assert_not_called()
        payload = self._done_upsert(MDoss).kwargs["payload"]
        self.assertEqual(payload["decided_before_run"], "test_case_gate")
        autofile.assert_called_once()

    # Repeat-run cooldown.

    _COOLDOWN_SEED = dict(_SEED, product="Firefox", buildid="20261005090000", version="159.0a1")

    @staticmethod
    def _settled(uuid, kind="hardware", decision="abstain", version="159.0a1",
                 buildid="20261005090000", suppressed=False):
        return {"uuid": uuid, "buildid": buildid, "version": version, "decision": decision,
                "abstain_kind": kind, "suppressed": suppressed}

    def _cooldown_run(self, settled, seed=None, force=False, incomplete_fix=None, reopens=False):
        pD, pV, pC, _pS, pSc, MDoss, MVerd = self._patches()
        MDoss.get_reap_attempts.return_value = None
        MDoss.ran_on_signature.return_value = settled
        triage_run = mock.AsyncMock(return_value=_lead_result())
        with pD, pV, pC, pSc, \
             mock.patch.object(orch, "build_seed", return_value=dict(seed or self._COOLDOWN_SEED)), \
             mock.patch.object(orch, "_hardware_decided_before_run", return_value=None), \
             mock.patch("crashclouseau.bugzilla_apply._incomplete_fix_bug",
                        return_value=incomplete_fix), \
             mock.patch.object(orch, "_spike_reopens", return_value=reopens) as spike, \
             mock.patch.object(orch, "_autofile") as autofile, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", triage_run):
            orch.run_evidence_agent("u-1", force=force)
        return triage_run, MDoss, MVerd, autofile, spike

    def test_two_settled_abstains_of_a_cooldown_kind_decide_without_a_run(self):
        settled = [self._settled("u-3", "third_party"), self._settled("u-2", "hardware"),
                   self._settled("u-0", "noise")]
        triage_run, MDoss, MVerd, autofile, spike = self._cooldown_run(settled)
        triage_run.assert_not_called()
        done = self._done_upsert(MDoss)
        self.assertEqual(done.kwargs["cost_usd"], 0.0)
        payload = done.kwargs["payload"]
        self.assertEqual(payload["decided_before_run"], "repeat_cooldown")
        corr = payload["dossier"]["corroborations"]
        # Cluster dedup checks for boolean true, not the diagnostic dict.
        self.assertIs(corr["repeat_cooldown_suppressed"], True)
        self.assertIn("repeat_cooldown_suppressed", orch.models._INSTANCE_SUPPRESSED)
        self.assertEqual(corr["repeat_cooldown_runs"],
                         {"runs": ["u-3", "u-2"], "kinds": ["third_party", "hardware"],
                          "version": "159"})
        self.assertIn("Firefox nightly 159", payload["dossier"]["verdict"]["abstain_reason"])
        self.assertIsNone(payload["dossier"]["verdict"]["abstain_kind"])
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "abstain")
        autofile.assert_called_once()
        # Spike reopening is checked only on newer builds.
        spike.assert_not_called()
        kwargs = MDoss.ran_on_signature.call_args.kwargs
        self.assertEqual(kwargs["exclude_uuid"], "u-1")
        self.assertIn("hardware_noise_signature_suppressed", kwargs["suppressions"])

    def test_one_run_or_a_disagreeing_one_does_not_arm_it(self):
        for settled in ([self._settled("u-2")],
                        [self._settled("u-3", "noise"), self._settled("u-2")],
                        [self._settled("u-3", None, decision="lead"), self._settled("u-2")],
                        [self._settled("u-3", suppressed=True), self._settled("u-2")],
                        [self._settled("u-3", "pre_existing"), self._settled("u-2")]):
            with self.subTest(settled=settled):
                triage_run, MDoss, _V, _a, _s = self._cooldown_run(settled)
                triage_run.assert_called_once()
                self.assertNotIn("decided_before_run", self._done_upsert(MDoss).kwargs["payload"])

    def test_a_new_version_disarms_it(self):
        settled = [self._settled("u-3", version="158.0a1"), self._settled("u-2", version="158.0a1")]
        triage_run, _M, _V, _a, _s = self._cooldown_run(settled)
        triage_run.assert_called_once()
        settled = [self._settled("u-4")] + settled
        triage_run, _M, _V, _a, _s = self._cooldown_run(settled)
        triage_run.assert_called_once()

    def test_a_real_spike_on_a_newer_build_disarms_it(self):
        settled = [self._settled("u-3", buildid="20261003090000"),
                   self._settled("u-2", buildid="20261002090000")]
        triage_run, _M, _V, _a, spike = self._cooldown_run(settled, reopens=True)
        spike.assert_called_once()
        triage_run.assert_called_once()
        triage_run, MDoss, _V, _a, spike = self._cooldown_run(settled, reopens=False)
        spike.assert_called_once()
        triage_run.assert_not_called()

    def test_a_retrigger_an_incomplete_fix_and_the_kill_switch_run(self):
        settled = [self._settled("u-3"), self._settled("u-2")]
        fix = {"id": 2062219, "node": "abcdef123456", "pushdate": "2026-09-01"}
        for kwargs in ({"force": True}, {"incomplete_fix": fix}):
            with self.subTest(**kwargs):
                triage_run, _M, _V, _a, _s = self._cooldown_run(settled, **kwargs)
                triage_run.assert_called_once()
        with mock.patch.dict(os.environ, {"REPEAT_COOLDOWN_ENABLED": "0"}):
            triage_run, _M, _V, _a, _s = self._cooldown_run(settled)
        triage_run.assert_called_once()

    def test_unreadable_prior_runs_run(self):
        pD, pV, pC, _pS, pSc, MDoss, _MVerd = self._patches()
        MDoss.ran_on_signature.side_effect = RuntimeError("SSL connection has been closed")
        with pD, mock.patch.object(orch.db.session, "rollback") as rollback:
            self.assertIsNone(orch._cooldown_decided_before_run(dict(self._COOLDOWN_SEED)))
        rollback.assert_called_once()

    def test_an_unknown_version_runs(self):
        settled = [self._settled("u-3"), self._settled("u-2")]
        for version in (None, "", "abc"):
            with self.subTest(version=version):
                seed = dict(self._COOLDOWN_SEED, version=version)
                triage_run, _M, _V, _a, _s = self._cooldown_run(settled, seed=seed)
                triage_run.assert_called_once()

    def test_the_version_train(self):
        for version, channel, train in (("157.0b3", "beta", "157"), ("157.0.1", "release", "157"),
                                        ("159.0a1", "nightly", "159"),
                                        ("140.17.0esr", "esr140", "140.17"),
                                        ("153.3.0esr", "esr153", "153.3"),
                                        ("153", "esr153", None), (None, "nightly", None)):
            with self.subTest(version=version):
                self.assertEqual(orch._version_train(version, channel), train)

    def test_abstain_persists_abstain(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_abstain_result())):
            orch.run_evidence_agent("u-1")
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "abstain")

    def test_lead_persists_lead(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_lead_result())):
            orch.run_evidence_agent("u-1")
        self.assertEqual(MVerd.set.call_args.kwargs["verdict"], "lead")
        self.assertEqual(MVerd.set.call_args.kwargs["confidence"], 50)

    def test_a_channel_dropped_from_agent_channels_does_not_run(self):
        """The money switch reaches a job that is already queued. `AGENT_CHANNELS` was read at
        enqueue time only, so on 2026-09-07 dropping esr115/esr140 left 36 of their jobs in the
        `agent` queue and 9 orphans for the reaper, each about to run at $1-3."""
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS as seed, pSc, \
             mock.patch.object(orch.models.UUID, "get_channel", return_value="esr115"), \
             mock.patch.object(orch.config, "get_agent_channels",
                               return_value=["nightly", "beta", "release", "esr153"]), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_strong_result())):
            orch.run_evidence_agent("u-1")
        seed.assert_not_called()                 # nothing fetched, nothing spent
        MDoss.claim_running.assert_not_called()
        MVerd.set.assert_not_called()

    def test_the_gate_lets_a_named_channel_an_unknown_uuid_and_a_forced_run_through(self):
        for channel, force in (("esr153", False), (None, False), ("esr115", True)):
            with self.subTest(channel=channel, force=force):
                pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
                with pD, pV, pC, pS as seed, pSc, \
                     mock.patch.object(orch.models.UUID, "get_channel", return_value=channel), \
                     mock.patch.object(orch.config, "get_agent_channels",
                                       return_value=["nightly", "esr153"]), \
                     mock.patch("crashclouseau.agent.triage.run_crash_triage",
                                _triage_returning(_strong_result())):
                    orch.run_evidence_agent("u-1", force=force)
                seed.assert_called_once()
                MVerd.set.assert_called_once()

    def test_exception_isolation(self):
        # A non-transient error: settle on `error`, record the reason, do NOT raise.
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_boom):
            orch.run_evidence_agent("u-1")  # must not raise
        call = MDoss.set_status.call_args
        self.assertEqual(call.args[:2], ("u-1", "error"))
        self.assertIn("triage exploded", call.kwargs.get("error", ""))
        MVerd.set.assert_not_called()

    def test_transient_failure_requeues_when_retries_left(self):
        # A transient blip with RQ retries remaining: reset to `pending` (so the retry
        # can re-claim it), record the reason, and RE-RAISE so RQ requeues the job.
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_current_job", return_value=mock.Mock(retries_left=2)), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_transient):
            with self.assertRaises(RuntimeError):
                orch.run_evidence_agent("u-1")
        call = MDoss.set_status.call_args
        self.assertEqual(call.args[:2], ("u-1", "pending"))
        self.assertIn("Overloaded", call.kwargs.get("error", ""))

    def test_transient_failure_errors_when_no_retries_left(self):
        # Same transient blip, but retries are exhausted -> settle on `error`, no raise.
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_current_job", return_value=mock.Mock(retries_left=0)), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_transient):
            orch.run_evidence_agent("u-1")  # must not raise
        call = MDoss.set_status.call_args
        self.assertEqual(call.args[:2], ("u-1", "error"))
        self.assertIn("Overloaded", call.kwargs.get("error", ""))

    def test_missing_handoff_errors_and_keeps_the_forensics(self):
        """A run that never emitted a ```json handoff must settle on `error` — never on
        a status=done abstain that reads like a considered verdict — and must keep the
        agent's final text and the money it cost: `set_status` records neither, and this
        is exactly the spend that went unnoticed for three days."""
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_current_job", return_value=mock.Mock(retries_left=2)), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_no_handoff):
            orch.run_evidence_agent("u-1")  # must not raise: NOT retryable
        call = MDoss.set_status.call_args
        self.assertEqual(call.args[:2], ("u-1", "error"))
        self.assertIn("no readable", call.kwargs.get("error", ""))
        self.assertEqual(MDoss.upsert.call_args.kwargs["cost_usd"], 0.81)
        merged = MDoss.merge_payload.call_args.args[1]
        self.assertIn("Waiting for the background agents", merged["result"])
        self.assertEqual(merged["num_turns"], 17)
        MVerd.set.assert_not_called()          # no phantom abstain in the verdict table
        self.assertIsNone(self._done_upsert(MDoss))

    def test_missing_handoff_is_not_retryable(self):
        """Classified by TYPE, not by what the message happens to say — an RQ retry
        re-runs the whole ~20-min triage at full price, while an `error` row leaves the
        proto cluster recoverable for free.

        The marker word goes in the MESSAGE, which is the only thing `_should_retry`
        looks at: put it in ``raw_result`` instead and the assertion passes with the
        isinstance branch DELETED, which is how this test previously failed to test
        anything. `build_result` builds this message from the agent's own run, so
        quoting its final text is a plausible future edit — and a crash-triage run
        talks about timeouts and streams for a living."""
        marker_in_the_message = MissingHandoffError(
            "crash triage: the shutdownhang timed out on the stream, and the run "
            "ended with no readable ```json handoff",
        )
        self.assertTrue(  # the message really would match, absent the type check
            any(m in str(marker_in_the_message) for m in orch._TRANSIENT_MARKERS))
        self.assertFalse(orch._should_retry(marker_in_the_message))
        self.assertTrue(orch._should_retry(RuntimeError("connection reset")))

    def test_failed_row_keeps_the_tail_where_the_broken_handoff_is(self):
        # A plain `[:8000]` would drop the malformed block entirely: it is the LAST
        # thing the model writes, and that family's results run 8.5k-15.5k chars.
        text = "HEAD" + ("x" * 20000) + "```json\n{,}\n```"
        elided = orch._elide(text)
        self.assertTrue(elided.startswith("HEAD"))
        self.assertTrue(elided.endswith("```json\n{,}\n```"))
        self.assertIn("chars elided", elided)
        self.assertLess(len(elided), 8200)
        short = "no fence here"
        self.assertEqual(orch._elide(short), short)  # kept whole, no marker

    def test_skip_if_existing(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        MDoss.skip_triage.return_value = True  # already done / a fresh run in progress
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_must_not_run):
            orch.run_evidence_agent("u-1")  # must not raise (triage not called)
        MDoss.upsert.assert_not_called()

    def test_lost_atomic_claim_skips(self):
        # skip_triage passed (looked stale/absent) but another worker won the atomic
        # claim first -> this worker must NOT run (no double-pay).
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        MDoss.skip_triage.return_value = False
        MDoss.claim_running.return_value = False  # lost the race
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_proto_already_triaged", return_value=False), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_must_not_run):
            orch.run_evidence_agent("u-1")  # must not raise (triage not called)
        MVerd.set.assert_not_called()
        self.assertIsNone(self._done_upsert(MDoss))  # no "done" persisted

    def test_skip_if_proto_already_triaged(self):
        # No dossier for THIS uuid, but a proto-sibling was already triaged -> skip
        # (one paid run per proto-signature cluster, across builds).
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        MDoss.skip_triage.return_value = False  # this uuid not itself done/running
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_proto_already_triaged", return_value=True), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_must_not_run):
            orch.run_evidence_agent("u-1")  # must not raise (triage not called)
        MDoss.upsert.assert_not_called()

    def test_build_seed_none_skips(self):
        pD, pV, pC, _, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pSc, \
             mock.patch.object(orch, "build_seed", return_value=None), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_must_not_run):
            orch.run_evidence_agent("u-1")
        MDoss.upsert.assert_not_called()

    def test_over_budget_flagged_but_persists(self):
        # real cap is 2.0 (config); a $5 run is over budget.
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_strong_result(cost=5.0))):
            orch.run_evidence_agent("u-1")
        done = self._done_upsert(MDoss)
        self.assertIsNotNone(done)
        self.assertTrue(done.kwargs["payload"].get("over_budget"))

    def test_recorded_actions_persisted(self):
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_strong_result(), record_action=True)):
            orch.run_evidence_agent("u-1")
        done = self._done_upsert(MDoss)
        self.assertEqual(len(done.kwargs["payload"]["actions"]), 1)
        self.assertEqual(done.kwargs["payload"]["actions"][0]["type"], "bugzilla.update_bug")

    def test_tokens_persisted(self):
        # The aggregate token usage on the result is written to the done dossier
        # (previously never passed -> the tasks view always showed 0/0/0).
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        res = _strong_result()
        res.input_tokens, res.output_tokens, res.cache_read_tokens = 1234, 56, 7890
        with pD, pV, pC, pS, pSc, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_returning(res)):
            orch.run_evidence_agent("u-1")
        done = self._done_upsert(MDoss)
        self.assertEqual(done.kwargs["input_tokens"], 1234)
        self.assertEqual(done.kwargs["output_tokens"], 56)
        self.assertEqual(done.kwargs["cache_read_tokens"], 7890)

    def test_force_reruns_via_claim(self):
        # A retrigger (force=True) bypasses the skip_triage/proto EARLY-OUT but STILL goes
        # through the atomic claim (the concurrency guard); it does not unconditionally
        # upsert running. retrigger_agent resets the dossier to pending so the claim wins.
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        MDoss.skip_triage.return_value = True  # would normally skip
        MDoss.claim_running.return_value = True  # claimable (reset to pending)
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_proto_already_triaged", return_value=True), \
             mock.patch.object(orch, "_test_case_decided_before_run") as gate, \
             mock.patch("crashclouseau.agent.triage.run_crash_triage",
                        _triage_returning(_strong_result())):
            orch.run_evidence_agent("u-1", force=True)
        gate.assert_not_called()
        MDoss.claim_running.assert_called_once()  # went through the guard
        self.assertIsNotNone(self._done_upsert(MDoss))
        MVerd.set.assert_called_once()

    def test_force_loser_of_claim_does_not_double_pay(self):
        # Two concurrent retriggers of one uuid: the job that loses claim_running must NOT
        # run a triage or persist -- this is what prevents the double-pay.
        pD, pV, pC, pS, pSc, MDoss, MVerd = self._patches()
        MDoss.claim_running.return_value = False  # lost the atomic claim
        with pD, pV, pC, pS, pSc, \
             mock.patch.object(orch, "_proto_already_triaged", return_value=True), \
             mock.patch("crashclouseau.agent.triage.run_crash_triage", _triage_must_not_run):
            orch.run_evidence_agent("u-1", force=True)  # must not run / not raise
        self.assertIsNone(self._done_upsert(MDoss))
        MVerd.set.assert_not_called()


class TestRetrigger(unittest.TestCase):
    def test_cancel_running_job_sends_stop(self):
        d = mock.MagicMock(status="running", payload={"job_id": "job-1"})
        with mock.patch.object(orch.models.Dossier, "get_by_uuid", return_value=d), \
             mock.patch("rq.command.send_stop_job_command") as stop:
            self.assertTrue(orch.cancel_running_job("u-1"))
        stop.assert_called_once()
        self.assertEqual(stop.call_args.args[1], "job-1")  # (connection, job_id)

    def test_cancel_noop_when_not_running(self):
        d = mock.MagicMock(status="done", payload={"job_id": "job-1"})
        with mock.patch.object(orch.models.Dossier, "get_by_uuid", return_value=d), \
             mock.patch("rq.command.send_stop_job_command") as stop:
            self.assertFalse(orch.cancel_running_job("u-1"))
        stop.assert_not_called()

    def test_cancel_noop_without_job_id(self):
        d = mock.MagicMock(status="running", payload={})
        with mock.patch.object(orch.models.Dossier, "get_by_uuid", return_value=d), \
             mock.patch("rq.command.send_stop_job_command") as stop:
            self.assertFalse(orch.cancel_running_job("u-1"))
        stop.assert_not_called()

    def test_retrigger_cancels_resets_then_force_enqueues(self):
        with mock.patch.object(orch, "cancel_running_job", return_value=True) as cxl, \
             mock.patch.object(orch.models.Dossier, "reset_for_retrigger") as rst, \
             mock.patch.object(orch, "enqueue_agent") as enq:
            out = orch.retrigger_agent("u-1")
        cxl.assert_called_once_with("u-1")
        rst.assert_called_once_with("u-1")  # reset so claim_running can re-take it
        enq.assert_called_once()
        self.assertTrue(enq.call_args.kwargs.get("force"))
        self.assertEqual(out, {"uuid": "u-1", "cancelled": True, "already_filed": None})

    def test_retriggering_a_run_that_already_filed_warns_and_says_which_bug(self):
        """A retrigger of a filed run is a request to re-analyse a crash whose analysis is
        already public. On 2026-08-24 a 20-uuid retrigger experiment put a second copy of one
        analysis on bug 2065072 (the component owner replied "No need for it to post again")
        and filed a new bug 2066051, and neither was visible in advance."""
        with mock.patch.object(orch, "cancel_running_job", return_value=False), \
             mock.patch.object(orch.models.Dossier, "already_filed",
                               return_value={"filed": True, "bug": 2065072,
                                             "mode": "new_bug"}), \
             mock.patch.object(orch.models.Dossier, "reset_for_retrigger"), \
             mock.patch.object(orch, "enqueue_agent"), \
             self.assertLogs(level="WARNING") as cm:
            out = orch.retrigger_agent("u-1")
        self.assertEqual(out["already_filed"], 2065072)
        joined = "\n".join(cm.output)
        self.assertIn("ALREADY went to bugzilla", joined)
        self.assertIn("2065072", joined)
        self.assertIn("new_bug", joined)

    def test_a_retrigger_of_a_never_filed_run_is_silent_about_bugzilla(self):
        with mock.patch.object(orch, "cancel_running_job", return_value=False), \
             mock.patch.object(orch.models.Dossier, "already_filed", return_value=None), \
             mock.patch.object(orch.models.Dossier, "reset_for_retrigger"), \
             mock.patch.object(orch, "enqueue_agent"), \
             self.assertLogs(level="INFO") as cm:
            out = orch.retrigger_agent("u-1")
        self.assertIsNone(out["already_filed"])
        self.assertNotIn("ALREADY went to bugzilla", "\n".join(cm.output))


class TestStackText(unittest.TestCase):
    """_stack_text: presentation-only panic-prologue stripping for the agent prompt."""

    @staticmethod
    def _f(pos, fn, filename="", line=-1):
        return {"stackpos": pos, "function": fn, "filename": filename, "line": line}

    def test_strips_leading_prologue_keeps_stackpos(self):
        frames = [
            self._f(0, "rust_begin_unwind"),
            self._f(1, "core::panicking::panic_fmt"),
            self._f(2, "core::option::unwrap_failed"),
            self._f(3, "mozilla::dom::Foo::Process", "Foo.cpp", 42),
            self._f(4, "nsThread::ProcessNextEvent", "nsThread.cpp", 1),
        ]
        before = [dict(f) for f in frames]
        text = orch._stack_text(frames)
        self.assertNotIn("rust_begin_unwind", text)          # prologue elided
        self.assertIn("#3 mozilla::dom::Foo::Process", text)  # real frame, original stackpos
        self.assertIn("elided", text)                         # note present
        self.assertEqual(frames, before)                      # input NOT mutated (presentation-only)

    def test_normal_stack_unchanged(self):
        frames = [self._f(0, "mozilla::dom::Bar::Do", "Bar.cpp", 10),
                  self._f(1, "Caller::run", "Caller.cpp", 5)]
        text = orch._stack_text(frames)
        self.assertTrue(text.startswith("#0 "))
        self.assertNotIn("elided", text)

    def test_all_prologue_not_emptied(self):
        frames = [self._f(0, "rust_begin_unwind"), self._f(1, "MOZ_Crash")]
        self.assertIn("rust_begin_unwind", orch._stack_text(frames))  # kept (would be empty)

    def test_abort_adjacent_real_frame_not_stripped(self):
        # a real crash in abort-adjacent code (AbortController) must survive — it's not a
        # runtime machinery symbol.
        frames = [self._f(0, "mozilla::dom::AbortController::Abort", "AbortController.cpp", 9),
                  self._f(1, "x::y", "a.cpp", 1)]
        self.assertTrue(orch._stack_text(frames).startswith("#0 "))


class TestSpikeReopens(unittest.TestCase):
    _SEED = dict(_SEED, product="Firefox", buildid="20261005090000",
                 signature_trend={"signature_trend_installs": 9})
    # Clears judge_rate's installation and excess thresholds.
    _STRONG = {"signature_trend_ratio": 18.0, "signature_trend_installs": 45,
               "signature_trend_expected_installs": 2.5, "signature_trend_window_days": 7,
               "signature_trend_baseline_days": 56}

    def _reopens(self, rows, judged=None, raises=None, seed=None):
        from crashclouseau import spikes

        judge = mock.Mock(return_value=judged, side_effect=raises)
        with mock.patch.object(orch.models.Selection, "for_signature", return_value=rows), \
             mock.patch.object(spikes, "judge_selection", judge), \
             mock.patch.object(orch.db.session, "rollback"):
            return orch._spike_reopens(dict(seed or self._SEED)), judge

    def test_no_selection_row_for_the_build_day_runs(self):
        # Selection.record_many can fail without stopping ingestion.
        got, judge = self._reopens([{"build_day": "2026-10-04", "outcome": "selected"}])
        self.assertTrue(got)
        judge.assert_not_called()

    def test_a_long_signature_is_looked_up_as_the_log_stores_it(self):
        with mock.patch.object(orch.models.Selection, "for_signature", return_value=[]) as rows, \
             mock.patch.object(orch.db.session, "rollback"):
            orch._spike_reopens(dict(self._SEED, signature="A" * 600))
        self.assertEqual(rows.call_args.args[0], "A" * 512)

    def test_the_build_day_is_judged_on_its_counts_whatever_its_label(self):
        for outcome in ("selected", "not_spiking", "immature", "untestable_prefix"):
            with self.subTest(outcome=outcome):
                row = {"build_day": "2026-10-05", "outcome": outcome, "number": 40,
                       "picked": None}
                got, judge = self._reopens([row], judged={"kind": "build_day"})
                self.assertTrue(got)
                pick = judge.call_args.args[0]
                self.assertEqual((pick["outcome"], pick["number"], pick["picked"]),
                                 ("selected", 40, "20261005090000"))
                self.assertTrue(judge.call_args.kwargs["strict"])
                got, _j = self._reopens([row], judged=None)
                self.assertFalse(got)

    def test_the_rate_is_the_seeds_trend_whatever_the_label(self):
        seed = dict(self._SEED, signature_trend=self._STRONG)
        for outcome in ("rising_rate", "not_spiking"):
            with self.subTest(outcome=outcome):
                got, judge = self._reopens([{"build_day": "2026-10-05", "outcome": outcome}],
                                           seed=seed)
                self.assertTrue(got)
                judge.assert_not_called()
        # An unavailable trend allows triage; a measured non-spike does not.
        got, judge = self._reopens([{"build_day": "2026-10-05", "outcome": "rising_rate"}])
        self.assertFalse(got)
        judge.assert_not_called()
        got, _j = self._reopens([{"build_day": "2026-10-05", "outcome": "rising_rate"}],
                                seed=dict(self._SEED, signature_trend={}))
        self.assertTrue(got)

    def test_an_unreadable_history_runs(self):
        from crashclouseau import spikes

        row = {"build_day": "2026-10-05", "outcome": "selected"}
        got, _j = self._reopens([row], raises=spikes.HistoryUnavailable("503"))
        self.assertTrue(got)


def _is_postgres():
    try:
        return orch.db.engine.dialect.name == "postgresql"
    except Exception:
        return False


@unittest.skipUnless(_is_postgres(), "the selection log's upsert needs a disposable Postgres")
class TestSpikeReopensAcrossASelectorPass(unittest.TestCase):
    """Reopening must survive a selector update between enqueue and execution."""

    SIG = "test::spike_reopens_across_a_pass"
    DAY = "2026-10-05"
    SEED = dict(_SEED, signature=SIG, product="Firefox", buildid="20261005090000",
                signature_trend=TestSpikeReopens._STRONG)

    def _record(self, outcome, count, baseline):
        from datetime import datetime

        return {"signature": self.SIG, "day": datetime(2026, 10, 5), "count": count, "index": 3,
                "evaluable": True, "baseline": baseline, "bids": {"20261005090000": count},
                "installs": {"20261005090000": count}, "picked": "20261005090000",
                "outcome": outcome}

    def setUp(self):
        orch.models.create()
        self._clean()

    def _clean(self):
        orch.db.session.rollback()
        orch.db.session.query(orch.models.Selection).filter(
            orch.models.Selection.signature == self.SIG).delete(synchronize_session=False)
        orch.db.session.commit()

    tearDown = _clean

    def test_a_rate_pick_relabelled_before_the_run_still_reopens(self):
        Selection = orch.models.Selection
        Selection.record_many([self._record("rising_rate", 6, [])], "Firefox", "nightly")
        # Simulate the next selector pass overwriting the outcome.
        Selection.record_many([self._record("not_spiking", 6, [4, 5, 6])], "Firefox", "nightly")
        row = Selection.for_signature(self.SIG, "Firefox", "nightly")[0]
        self.assertEqual((row["outcome"], row["ever_selected"]), ("not_spiking", True))
        self.assertTrue(orch._spike_reopens(dict(self.SEED)))
        # These build-day counts alone do not qualify as a spike.
        with mock.patch("crashclouseau.spikes.build_history", return_value=[]):
            self.assertFalse(orch._spike_reopens(dict(self.SEED, signature_trend={})))


if __name__ == "__main__":
    unittest.main()
