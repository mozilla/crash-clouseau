# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""A REAL spike files a bug, culprit or not; Claude Opus 5 gets one shot at the culprit.

    DATABASE_URL=sqlite:// REDIS_URL=redis://localhost:6379/0 \\
        uv run python -m unittest tests.test_spike_escalation

Pure logic and wiring only: the sweep's gates, the investigator's options / prompt / handoff
parsing, the validation of what it says, the filer's branches, and the bug text. No network, no
SDK process, no Postgres. The predicate and the table are in tests/test_spikes.py.
"""
import asyncio
import contextlib
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

from crashclouseau import bugzilla_apply, config, models, report_bug, spike_report, spikes, utils  # noqa: E402
from crashclouseau.agent import spike_agent, spike_escalation as se  # noqa: E402
from crashclouseau.agent.spike_agent import SpikeFindings  # noqa: E402
from crashclouseau.agent.tools import crashstats  # noqa: E402
from tests.test_autofile import _judge  # noqa: E402


def _row(number, baseline, installs, outcome=utils.SELECTED, signature="mozilla::Foo::Bar",
         build_day="2026-09-03", picked="20260903093145", first_run=None, ever_selected=True):
    first_run = first_run or (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    return {"signature": signature, "product": "Firefox", "channel": "nightly",
            "build_day": build_day, "outcome": outcome, "number": number, "position": 5,
            "evaluable": True, "baseline": list(baseline),
            "bids": {picked: {"count": number, "installs": installs}}, "picked": picked,
            "run_date": first_run, "ever_selected": ever_selected, "first_run_date": first_run}


class TestConfig(unittest.TestCase):
    def test_shipped_knobs(self):
        cfg = config.get_agent_spike_escalation()
        self.assertTrue(cfg["enabled"])
        self.assertEqual((cfg["model"], cfg["effort"]), ("claude-opus-5-5", "medium"))
        self.assertEqual(cfg["comment_on_existing"], "comment")
        # The investigator can outlast one triage run. The triage JOB is now as long only
        # because it may hold two passes (a confirming one before publishing).
        self.assertGreaterEqual(cfg["job_timeout"], config.get_agent_job_timeout())

    def test_the_spend_switch_is_an_env_var(self):
        with mock.patch.dict(os.environ, {"SPIKE_ESCALATION_ENABLED": "0"}):
            self.assertFalse(config.get_agent_spike_escalation()["enabled"])

    def test_the_global_filing_switch_ignores_a_per_channel_hold(self):
        agent = dict(config.get_agent())
        autofile = dict(agent["autofile"])
        autofile["channels"] = {**autofile["channels"], "beta": {"enabled": False}}
        agent["autofile"] = autofile
        with mock.patch.dict(os.environ, {"AUTOFILE_BUGS": "1"}), \
                mock.patch.object(config, "get_agent", return_value=agent):
            self.assertTrue(config.autofile_globally_enabled())
            # ...while that channel's culprit filing is held.
            self.assertFalse(config.get_agent_autofile("beta")["enabled"])
        with mock.patch.dict(os.environ, {"AUTOFILE_BUGS": "0"}):
            self.assertFalse(config.autofile_globally_enabled(), "the kill switch still wins")

    def test_the_model_id_is_priced(self):
        from crashclouseau.agent import triage
        model = triage._model_id(config.get_agent_spike_escalation()["model"])
        self.assertEqual(model, "claude-opus-5-5")
        self.assertIn(model, config.get_llm()["pricing"])
        self.assertEqual(triage._model_id("opus-5"), "claude-opus-5")
        # The fallback's `opus` stays the previous generation.
        self.assertEqual(triage._model_id("opus"), "claude-opus-4-8")


class TestTheInvestigator(unittest.TestCase):
    _BRIEF = {"signature": "mozilla::Foo::Bar", "channel": "nightly", "product": "Firefox",
              "version": "157.0a1", "buildid": "20260903093145", "build_day": "2026-09-03",
              "uuid": "u-1", "pin_rev": "abc",
              "spike": {"kind": "build_day", "count": 32, "installs": 21, "baseline": [1, 0, 2],
                        "ratio": 16.0, "z": 7.3, "z_min": 3.62, "min_installs": 3},
              "spike_sentence": "32 reports from 21 distinct installations ...",
              "trend_sentence": "45 distinct installations in the last 7 days ...",
              "is_hang": True,
              "facts": ["Product: Firefox", "Report type: hang"],
              "stacks": [{"uuid": "u-1", "stack": "#0 Foo::Bar  foo.cpp:1", "share": "3 of 5"},
                         {"uuid": "u-2", "stack": "#0 Foo::Baz  foo.cpp:9", "share": "2 of 5",
                          "facts": ["OS: Windows 11"]}],
              "classic_runs": [{"uuid": "u-1", "status": "done", "verdict": "abstain",
                                "confidence": "low", "abstain_kind": "no_candidate_explains_it",
                                "abstain_reason": "nothing in the window", "candidate": None,
                                "mechanism": None, "second_opinion": None, "declined": None}],
              "candidates": {"onstack": [{"node": "1111111aaaa", "score": 7, "bug": 11,
                                          "desc": "Bug 11 - touch foo"}],
                             "window": [{"node": "2222222bbbb", "bug": 22, "desc": "Bug 22 - x",
                                         "pushdate": datetime(2026, 9, 3, tzinfo=timezone.utc),
                                         "pref_flip": True}],
                             "window_extent": "the 24 hours before this build"}}

    def test_options_are_opus_5_5_medium_with_the_builtin_toolset_off(self):
        opts = spike_agent.build_options(self._BRIEF, searchfox_client=object())
        self.assertEqual(opts.model, "claude-opus-5-5")
        self.assertEqual(opts.effort, "medium")
        # Opus 5.5 requires adaptive thinking.
        self.assertIsNone(opts.thinking)
        self.assertEqual(opts.tools, [], "request no built-in tools")
        allowed = set(opts.allowed_tools)
        for t in ("mcp__crashstats__facets", "mcp__crashstats__report",
                  "mcp__socorro__crash_stats", "mcp__searchfox__define", "mcp__patch__diff",
                  "mcp__history__blame", "mcp__source__raw_file", "mcp__bugzilla__bug"):
            self.assertIn(t, allowed)
        for banned in ("Bash", "Read", "Grep", "Glob", "Task", "Agent", "WebFetch", "Write"):
            self.assertNotIn(banned, allowed)
        self.assertEqual(set(opts.mcp_servers),
                         {"searchfox", "patch", "history", "source", "bugzilla", "socorro",
                          "crashstats"})
        self.assertEqual(opts.env.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"), "1")
        self.assertEqual(opts.fallback_model, "claude-opus-4-8")
        self.assertEqual(opts.max_budget_usd, 40.0)
        self.assertEqual(opts.permission_mode, "bypassPermissions")

    def test_the_system_prompt_names_every_handoff_field(self):
        for name in SpikeFindings.model_fields:
            self.assertIn('"{}"'.format(name), spike_agent._SYSTEM, name)
        for name in ("node", "bug", "confidence", "why"):
            self.assertIn('"{}"'.format(name), spike_agent._SYSTEM, name)
        for name in ("kind", "confidence", "source"):
            self.assertIn('"{}"'.format(name), spike_agent._SYSTEM, name)
        self.assertIn("Never invent", spike_agent._SYSTEM)

    def test_the_prompt_is_the_adapted_generic_one(self):
        """The prompt is ``prompts/spike.md``, the generic crash-analysis prompt adapted to this
        runtime: it speaks to the MCP tools (the only route that carries the tokens and the UA)
        and not to the shell routes the generic one assumed."""
        path = os.path.join(os.path.dirname(spike_agent.__file__), "prompts", "spike.md")
        with open(path) as handle:
            self.assertEqual(spike_agent._SYSTEM, handle.read())
        for server in ("crashstats", "socorro", "searchfox", "source", "history", "patch",
                       "bugzilla"):
            self.assertIn("mcp__{}__".format(server), spike_agent._SYSTEM, server)
        for tool in ("facets", "report", "crash_stats", "raw_file", "blame", "file_history",
                     "changeset", "diff", "signature_bugs", "calls_between", "field_layout"):
            self.assertIn("`{}`".format(tool) if tool in ("blame", "file_history", "changeset",
                                                          "diff", "signature_bugs")
                          else tool, spike_agent._SYSTEM, tool)
        for shell_route in ("searchfox-cli", "curl", "git show", "githubusercontent",
                            "Checkpoint sha256", "Cost ledger", "Treeherder"):
            self.assertNotIn(shell_route, spike_agent._SYSTEM, shell_route)
        for kept in ("Observed:", "Derived:", "Inferred:", "ruled out", "Rate regression",
                     "async_shutdown_timeout", "crash_report_keys", "memory_accesses",
                     "no shell, no file system"):
            self.assertIn(kept, spike_agent._SYSTEM, kept)

    def test_evidence_carries_its_kind_and_confidence_for_inferences_only(self):
        f = SpikeFindings(evidence=[
            {"claim": "i", "kind": "Inferred", "confidence": "Medium", "source": "s"},
            {"claim": "o", "kind": "observed", "confidence": "high", "source": "s"},
            {"claim": "d", "kind": "derived", "source": "s"},
            {"claim": "u", "kind": "guessed", "confidence": "certain", "source": "s"},
            "bare"])
        self.assertEqual([(e.kind, e.confidence) for e in f.evidence],
                         [("inferred", "medium"), ("observed", ""), ("derived", ""), ("", ""),
                          ("", "")])

    def test_code_in_prose_is_backticked_like_every_other_filing(self):
        """The ordinary agents are told to wrap code mentions in backticks (`roles._GROUND`)
        and the spike investigator was not: bug 2070033 named `MessageEventRunnable::WorkerRun
        (MessageEventRunnable.cpp:88)` bare. Same sentence, and it has to reach the JSON fields
        because that is what the bug is rendered from."""
        from crashclouseau.agent import roles
        rule = "wrap it in `backticks` so it renders as code"
        self.assertIn(rule, roles._GROUND)
        self.assertIn(rule, spike_agent._SYSTEM)
        for field in ("summary", "why", "trigger_path", "evidence", "ruled_out",
                      "open_questions"):
            self.assertIn(field, spike_agent._SYSTEM[spike_agent._SYSTEM.index(rule):])

    def test_the_brief_reaches_the_prompt(self):
        p = spike_agent._user_prompt(self._BRIEF)
        for text in ("32 reports from 21 distinct installations", "HANG / TIMEOUT",
                     "45 distinct installations in the last 7 days", "STACK 2", "u-2",
                     "OS: Windows 11", "no_candidate_explains_it", "1111111aaaa", "score=7",
                     "2222222bbbb", "[feature-flip]", "the 24 hours before this build",
                     "product::component"):
            self.assertIn(text, p)

    def test_a_pipeline_that_never_ran_is_said_so(self):
        p = spike_agent._user_prompt(dict(self._BRIEF, classic_runs=[]))
        self.assertIn("PRODUCED NO CONCLUSION", p)

    def test_parse_findings_is_lenient(self):
        text = ('reasoning...\n```json\n{"summary": "S", "assessment": "Regression", '
                '"product": "Core", "component": "DOM: Core & HTML", '
                '"culprit": {"node": "ABCDEF0123", "bug": "123", "confidence": "certain", '
                '"why": "w"}, "evidence": ["bare", {"claim": "c", "source": "s"}], '
                '"ruled_out": "one"}\n```')
        f = spike_agent.parse_findings(text)
        self.assertEqual(f.assessment, "regression")
        self.assertEqual((f.culprit.node, f.culprit.bug, f.culprit.confidence),
                         ("abcdef0123", 123, "low"))
        self.assertEqual(len(f.evidence), 2)
        self.assertEqual(f.ruled_out, ["one"])
        self.assertIsNone(spike_agent.parse_findings("no block at all"))
        self.assertIsNone(spike_agent.parse_findings(None))
        # A culprit without a node is no culprit.
        f = spike_agent.parse_findings('```json\n{"summary": "S", "culprit": {"bug": 1}}\n```')
        self.assertIsNone(f.culprit)

    def test_the_verdict_line_is_lifted_out_of_the_summary(self):
        """Comment 10 on bug 2068262 opened with `Result established; trigger suspected;
        population newly observed cohort; culprit identified.` -- the prompt's fixed-form verdict,
        meaningful to the operator's table and to nobody on the bug. It has its own field now,
        and a model that still writes it at the head of the summary has it moved."""
        status = ("Result established; trigger suspected; population newly observed cohort; "
                  "culprit identified.")
        f = SpikeFindings(summary=status + " The crash is a deliberate abort in `Foo::Bar`.")
        self.assertEqual(f.summary, "The crash is a deliberate abort in `Foo::Bar`.")
        self.assertEqual(f.status, status)
        # Written in its own field, the summary is left alone and the field is kept.
        f = SpikeFindings(summary="Plain prose.", status=status)
        self.assertEqual((f.summary, f.status), ("Plain prose.", status))
        # Both: the field's own value wins, the summary is still cleaned.
        f = SpikeFindings(summary=status + " Prose.", status="Result partial; trigger unknown; "
                          "population inconclusive; culprit unknown.")
        self.assertEqual(f.summary, "Prose.")
        self.assertTrue(f.status.startswith("Result partial"))
        # A summary that merely starts with the word is not a verdict line.
        f = SpikeFindings(summary="Result: the allocator OOMs.")
        self.assertEqual(f.summary, "Result: the allocator OOMs.")
        # The rendered analysis never carries it.
        f = SpikeFindings(summary=status + " Prose.")
        text = spike_report.analysis_section(f, {"channel": "nightly"})
        self.assertNotIn("Result established", text)
        self.assertIn("Prose.", text)
        # Through the JSON block too.
        f = spike_agent.parse_findings('```json\n{"summary": "%s S"}\n```' % status)
        self.assertEqual((f.summary, f.status), ("S", status))

    def test_the_summary_is_written_for_the_bugs_readers(self):
        prompt = " ".join(spike_agent._SYSTEM.split())  # the file wraps at 95 columns
        for rule in ('"status"', "it is NOT shown in the bug", "must not also open the summary",
                     "no status words", "never \"this bug\" as though it were new"):
            self.assertIn(rule, prompt, rule)

    def test_a_run_with_no_tool_call_grounded_nothing(self):
        run = spike_agent.SpikeRun()
        self.assertFalse(run.grounded)
        run.tool_calls = 1
        self.assertTrue(run.grounded)


class TestValidation(unittest.TestCase):
    def _brief(self):
        return {"channel": "nightly", "buildid": "20260903093145",
                "candidate_nodes": {"2222222bbbbcccc": {"node": "2222222bbbbcccc", "bug": 22}}}

    def test_a_culprit_from_the_window_is_kept_and_completed(self):
        f = SpikeFindings(summary="S", culprit={"node": "2222222bbbb", "confidence": "high"},
                          evidence=[{"claim": "c", "source": "s"}, {"claim": "no source"}])
        brief = self._brief()
        out, dropped = se.validate_findings(f, brief)
        self.assertEqual((out.culprit.node, out.culprit.bug), ("2222222bbbbcccc", 22))
        self.assertTrue(brief["culprit_in_window"])
        self.assertEqual([e.claim for e in out.evidence], ["c"])
        self.assertEqual(len(dropped), 1)
        self.assertIn("without a source", dropped[0])

    def test_an_unknown_hash_hg_cannot_resolve_is_dropped(self):
        f = SpikeFindings(summary="S", culprit={"node": "deadbeefcafe", "confidence": "high"})
        with mock.patch.object(se, "_pushdate", return_value=None):
            out, dropped = se.validate_findings(f, self._brief())
        self.assertIsNone(out.culprit)
        self.assertIn("not a changeset hg knows", dropped[0])

    def test_a_changeset_landed_after_the_build_is_dropped(self):
        f = SpikeFindings(summary="S", culprit={"node": "deadbeefcafe", "confidence": "high"})
        late = datetime(2026, 9, 4, tzinfo=timezone.utc)
        with mock.patch.object(se, "_pushdate", return_value=late):
            out, dropped = se.validate_findings(f, self._brief())
        self.assertIsNone(out.culprit)
        self.assertIn("landed after", dropped[0])

    def test_an_older_resolvable_changeset_is_kept_but_not_in_window(self):
        f = SpikeFindings(summary="S", culprit={"node": "deadbeefcafe", "confidence": "medium"})
        early = datetime(2026, 8, 20, tzinfo=timezone.utc)
        brief = self._brief()
        with mock.patch.object(se, "_pushdate", return_value=early):
            out, dropped = se.validate_findings(f, brief)
        self.assertIsNotNone(out.culprit)
        self.assertFalse(brief["culprit_in_window"])
        self.assertEqual(dropped, [])

    def test_hg_answers_in_epoch_pairs_and_the_comparison_still_works(self):
        """`sigage.pushdate_for_node` returns hg's `[epoch, tzoffset]`, not a datetime. The
        tests above mock `_pushdate` with a datetime, so the real shape never met the `>`
        against the build date -- and in prod it did: `TypeError: '>' not supported between
        instances of 'list' and 'datetime.datetime'`, after Fable had run, on the beta cookie
        WAL escalation of 2026-09-07 (both attempts). Mock the sigage call instead."""
        brief = self._brief()          # build 2026-09-03 09:31:45 UTC
        after = int(datetime(2026, 9, 4, tzinfo=timezone.utc).timestamp())
        before = int(datetime(2026, 8, 20, tzinfo=timezone.utc).timestamp())
        f = SpikeFindings(summary="S", culprit={"node": "deadbeefcafe", "confidence": "high"})
        with mock.patch.object(se.sigage, "pushdate_for_node", return_value=[after, 0]):
            out, dropped = se.validate_findings(f, dict(brief))
        self.assertIsNone(out.culprit)
        self.assertIn("landed after", dropped[0])
        f = SpikeFindings(summary="S", culprit={"node": "deadbeefcafe", "confidence": "high"})
        with mock.patch.object(se.sigage, "pushdate_for_node", return_value=[before, 0]):
            out, dropped = se.validate_findings(f, dict(brief))
        self.assertIsNotNone(out.culprit)
        self.assertEqual(dropped, [])
        # And a lookup that raises is "hg does not know it", not an exception out of the run.
        with mock.patch.object(se.sigage, "pushdate_for_node", side_effect=RuntimeError("x")):
            self.assertIsNone(se._pushdate("deadbeefcafe", "beta"))

    def test_a_non_hash_is_dropped(self):
        f = SpikeFindings(summary="S", culprit={"node": "bug 12345", "confidence": "high"})
        out, dropped = se.validate_findings(f, self._brief())
        self.assertIsNone(out.culprit)

    def test_nothing_to_validate(self):
        self.assertEqual(se.validate_findings(None, self._brief()), (None, []))


class TestComponent(unittest.TestCase):
    def test_the_investigators_pair_is_checked_against_bugzilla(self):
        f = SpikeFindings(summary="S", product="Core", component="dom: core & html")
        with mock.patch.object(se, "_components_of", return_value={"DOM: Core & HTML", "General"}):
            self.assertEqual(se.resolve_component(f, "sig", "Firefox"),
                             ("Core", "DOM: Core & HTML", "investigator"))

    def test_an_unknown_component_falls_back_to_the_signatures_bugs_then_general(self):
        f = SpikeFindings(summary="S", product="Core", component="Made Up")
        with mock.patch.object(se, "_components_of", return_value={"General"}), \
                mock.patch.object(se, "_component_from_signature_bugs",
                                  return_value=("Toolkit", "Storage")):
            self.assertEqual(se.resolve_component(f, "sig", "Firefox"),
                             ("Toolkit", "Storage", "the signature's existing bugs"))
        with mock.patch.object(se, "_components_of", return_value={"General"}), \
                mock.patch.object(se, "_component_from_signature_bugs",
                                  return_value=(None, None)):
            self.assertEqual(se.resolve_component(f, "sig", "Firefox"),
                             ("Core", "General", "the investigator's product"))
            self.assertEqual(se.resolve_component(None, "sig", "Firefox"),
                             ("Core", "General", "fallback"))

    def test_another_applications_product_is_never_used(self):
        f = SpikeFindings(summary="S", product="MailNews Core", component="Networking")
        with mock.patch.object(se, "_components_of", return_value={"Networking"}), \
                mock.patch.object(se, "_component_from_signature_bugs",
                                  return_value=(None, None)):
            self.assertEqual(se.resolve_component(f, "sig", "Firefox")[:2], ("Core", "General"))

    def _assert_product_components(self, active, expected):
        product = {"name": "Example Product", "is_active": active, "components": [
            {"name": "A", "is_active": True}, {"name": "B", "is_active": False}]}
        response = mock.Mock(**{"json.return_value": {"products": [product]}})
        with mock.patch.dict(se._PRODUCT_COMPONENTS, clear=True), \
                mock.patch.object(se.net, "get", return_value=response) as get:
            self.assertEqual(se._components_of("example PRODUCT"), expected)
            self.assertEqual(se._components_of(product["name"]), expected)
        get.assert_called_once()

    def test_an_active_product_exposes_only_active_components(self):
        self._assert_product_components(active=True, expected={"A"})

    def test_an_inactive_product_exposes_no_components(self):
        self._assert_product_components(active=False, expected=set())

    def test_a_graveyard_is_skipped_without_a_product_lookup(self):
        findings = SpikeFindings(summary="S", product="Example graveyard", component="A")
        with mock.patch.object(se.net, "get") as get, \
                mock.patch.object(se, "_component_from_signature_bugs", return_value=(None, None)):
            self.assertEqual(se.resolve_component(findings, "sig", "Firefox"),
                             ("Core", "General", "fallback"))
        get.assert_not_called()

    def test_a_closed_signature_bug_component_is_not_reused(self):
        def bug(product, component):
            return {"product": product, "component": component,
                    "resolution": "FIXED", "cf_crash_signature": "[@ sig]"}

        graveyard = bug("Firefox for Android Graveyard", "Audio/Video")
        open_components = {"Firefox for Android Graveyard": set(), "Core": {"Audio/Video"}}
        for bugs, want in (([graveyard], (None, None)),
                           ([graveyard, graveyard, bug("Core", "Audio/Video")], ("Core", "Audio/Video"))):
            resp = mock.Mock(**{"json.return_value": {"bugs": bugs}})
            with self.subTest(bugs=bugs), \
                    mock.patch.object(se.net, "get", return_value=resp), \
                    mock.patch.object(se, "_components_of", side_effect=open_components.get):
                self.assertEqual(se._component_from_signature_bugs("sig", "Fenix"), want)

    def test_bugzilla_unreachable_never_files_an_unchecked_name(self):
        # Bugzilla would refuse a misspelled component on every create retry.
        f = SpikeFindings(summary="S", product="Core", component="Graphics")
        with mock.patch.object(se, "_components_of", return_value=None) as components, \
                mock.patch.object(se, "_component_from_signature_bugs",
                                  return_value=(None, None)):
            self.assertEqual(se.resolve_component(f, "sig", "Firefox"),
                             ("Core", "General", "fallback"))
        components.assert_called_once_with("Core")

    def test_an_investigator_general_lets_the_signatures_bugs_answer(self):
        f = SpikeFindings(summary="S", product="Core", component="General")
        with mock.patch.object(se, "_components_of", return_value={"General", "Graphics"}), \
                mock.patch.object(se, "_component_from_signature_bugs") as signature:
            signature.return_value = ("Core", "Graphics")
            self.assertEqual(se.resolve_component(f, "sig", "Firefox"),
                             ("Core", "Graphics", "the signature's existing bugs"))
            signature.return_value = (None, None)
            self.assertEqual(se.resolve_component(f, "sig", "Firefox"),
                             ("Core", "General", "investigator"))

    _RULES = {
        "third_party/application-services/": ["Application Services", "General"],
        "toolkit/components/uniffi-bindgen-gecko-js/": ["Toolkit", "UniFFI Bindings"],
        "comm/": ["MailNews Core", "Database"],
        "image/": ["Core", "Graphics: ImageLib"],
    }
    _ACTIVE = {"Application Services": {"General", "Sync"}, "Toolkit": {"UniFFI Bindings"},
               "Core": {"General", "Graphics: ImageLib"}, "Firefox for Android": {"General"}}

    def _resolve(self, findings, crash_product="Fenix", frames=(), rules=None):
        stack = {"frames": [{"filename": f} for f in frames]}
        with mock.patch.object(se, "_components_of", side_effect=self._ACTIVE.get), \
                mock.patch.object(se, "_component_from_signature_bugs",
                                  return_value=(None, None)), \
                mock.patch.object(se.bugcomponents, "_load",
                                  return_value=self._RULES if rules is None else rules) as load:
            out = se.resolve_component(findings, "sig", crash_product, stack)
        self.assertLessEqual(load.call_count, 1)
        return out

    def _viaduct(self, sources=()):
        return SpikeFindings(summary="S", product="Application Services", component="Viaduct",
                             evidence=[{"claim": "c", "source": s} for s in sources])

    def test_the_cited_files_moz_build_names_the_component(self):
        f = self._viaduct([
            "third_party/application-services/components/viaduct/FetchBackend.kt@98fd4e220ec9:54",
            "facets install_time, nightly, 30d"])
        self.assertEqual(self._resolve(f, frames=["toolkit/components/uniffi-bindgen-gecko-js/"
                                                  "viaduct.kt"] * 4),
                         ("Application Services", "General", "moz.build of the cited files"))

    def test_the_investigators_product_outranks_another_products_stack(self):
        frames = ["toolkit/components/uniffi-bindgen-gecko-js/viaduct.kt"] * 4
        self.assertEqual(self._resolve(self._viaduct(), frames=frames),
                         ("Application Services", "General", "the investigator's product"))
        self.assertEqual(self._resolve(None, frames=frames),
                         ("Toolkit", "UniFFI Bindings", "moz.build of the stack"))

    def test_the_stack_names_the_component_without_findings(self):
        frames = ["mfbt/Assertions.h", "image/Image.cpp", "image/test/gtest/T.cpp"]
        self.assertEqual(self._resolve(None, "Firefox", frames),
                         ("Core", "Graphics: ImageLib", "moz.build of the stack"))

    def test_another_applications_code_component_is_never_used(self):
        frames = ["comm/mailnews/base/nsMsgDB.cpp"]
        self.assertEqual(self._resolve(None, "Firefox", frames), ("Core", "General", "fallback"))

    def test_an_inactive_code_component_is_never_used(self):
        self._ACTIVE = dict(self._ACTIVE, Core={"General"})
        self.assertEqual(self._resolve(None, "Firefox", ["image/Image.cpp"]),
                         ("Core", "General", "fallback"))

    def test_an_unavailable_component_map_is_loaded_once(self):
        frames = ["image/Image.cpp"] * 50
        with mock.patch.object(se.bugcomponents, "component_for") as lookup:
            self.assertEqual(self._resolve(None, "Firefox", frames, rules={}),
                             ("Core", "General", "fallback"))
        lookup.assert_not_called()

    def test_the_stack_window_counts_resolvable_frames(self):
        frames = ["unmapped.cpp", "image/Image.cpp", "toolkit/components/uniffi-bindgen-gecko-js/V.kt"]
        with mock.patch.object(se.bugcomponents, "STACK_WINDOW", 1), \
                mock.patch.object(se.bugcomponents, "component_for",
                                  wraps=se.bugcomponents.component_for) as lookup:
            self.assertEqual(self._resolve(None, "Firefox", frames),
                             ("Core", "Graphics: ImageLib", "moz.build of the stack"))
        self.assertEqual([call.args[0] for call in lookup.call_args_list], frames[:2])

    def test_the_file_history_refines_a_general_answer(self):
        # An unknown investigator component falls back to General before history refinement.
        frames = ["third_party/application-services/components/viaduct/FetchBackend.kt"]
        with mock.patch.object(se.bugcomponents, "history_component",
                               return_value="Sync") as history:
            self.assertEqual(self._resolve(self._viaduct(), frames=frames),
                             ("Application Services", "Sync", "the file history of the stack"))
        self.assertEqual(history.call_args[0][:2], ("Application Services", frames))
        self.assertEqual(history.call_args.kwargs["rules"], self._RULES)
        with mock.patch.object(se.bugcomponents, "history_component",
                               return_value=None):
            self.assertEqual(self._resolve(self._viaduct(), frames=frames),
                             ("Application Services", "General", "moz.build of the stack"))
        with mock.patch.object(se.bugcomponents, "history_component") as history:
            self.assertEqual(self._resolve(None, "Firefox", ["image/Image.cpp"]),
                             ("Core", "Graphics: ImageLib", "moz.build of the stack"))
            self.assertEqual(self._resolve(None, "Fenix"),
                             ("Firefox for Android", "General", "fallback"))
        history.assert_not_called()

    _FENIX = "mobile/android/fenix/app/src/main/java/org/mozilla/fenix/"
    _GV = "mobile/android/geckoview/src/main/java/org/mozilla/geckoview/"

    def _resolve_jvm(self, findings, raw_crash, signature_bugs=(None, None)):
        rules = dict(self._RULES, **{"mobile/": ["Firefox for Android", "General"],
                                     self._FENIX + "tabs/": ["Firefox for Android", "Tabs"],
                                     "mobile/android/geckoview/": ["GeckoView", "General"]})
        active = dict(self._ACTIVE, **{"Firefox for Android": {"General", "Tabs"},
                                       "GeckoView": {"General"}})
        # Stored frames contain only GeckoView; the cause below names Tabs.
        stored = [{"module": "org.mozilla.geckoview.GeckoResult", "function": "f",
                   "filename": self._GV + "GeckoResult.java", "internal": True}] * 3
        paths = {"org/mozilla/fenix/tabs/Tabs.kt": self._FENIX + "tabs/Tabs.kt",
                 "org/mozilla/geckoview/GeckoResult.java": self._GV + "GeckoResult.java"}
        with mock.patch.object(se, "_components_of", side_effect=active.get), \
                mock.patch.object(se, "_component_from_signature_bugs",
                                  return_value=signature_bugs), \
                mock.patch.object(se.bugcomponents, "_load", return_value=rules), \
                mock.patch.object(se.bugcomponents, "history_component",
                                  return_value=None) as history, \
                mock.patch("crashclouseau.models.File.get_full_path",
                           side_effect=lambda n: paths.get(n, n)):
            out = se.resolve_component(findings, "sig", "Fenix",
                                       {"frames": stored, "java": True}, raw_crash=raw_crash)
        return out, history

    _TABS_CAUSE = {"java_exception": {"exception": {"values": [
        {"stacktrace": {"frames": [{"module": "org.mozilla.fenix.tabs.TabsKt", "function": "g",
                                    "filename": "Tabs.kt"}]}},
        {"stacktrace": {"frames": [{"module": "org.mozilla.geckoview.GeckoResult",
                                    "function": "f", "filename": "GeckoResult.java"}] * 3}}]}}}

    def test_a_jvm_stack_names_the_significant_frames_component(self):
        out, history = self._resolve_jvm(None, self._TABS_CAUSE)
        self.assertEqual(out, ("Firefox for Android", "Tabs", "moz.build of the stack"))
        out, _ = self._resolve_jvm(None, None)
        self.assertEqual(out, ("GeckoView", "General", "moz.build of the stack"))

    def test_the_significant_frame_refines_a_general_answer_of_its_product(self):
        general = SpikeFindings(summary="S", product="Firefox for Android", component="General")
        out, history = self._resolve_jvm(general, self._TABS_CAUSE)
        self.assertEqual(out, ("Firefox for Android", "Tabs", "moz.build of the stack"))
        history.assert_not_called()
        geckoview = SpikeFindings(summary="S", product="GeckoView", component="General")
        out, history = self._resolve_jvm(geckoview, self._TABS_CAUSE)
        self.assertEqual(out, ("GeckoView", "General", "investigator"))
        history.assert_called_once()

    def test_a_general_signature_bug_does_not_hide_the_stacks_component(self):
        general = SpikeFindings(summary="S", product="Firefox for Android", component="General")
        out, _ = self._resolve_jvm(general, self._TABS_CAUSE, ("GeckoView", "General"))
        self.assertEqual(out, ("Firefox for Android", "Tabs", "moz.build of the stack"))

    def test_the_fallback_follows_the_crash_product(self):
        self.assertEqual(self._resolve(None, "Fenix"), ("Firefox for Android", "General", "fallback"))
        self.assertEqual(self._resolve(None, "Firefox"), ("Core", "General", "fallback"))

    def test_cited_paths(self):
        f = self._viaduct([
            "https://searchfox.org/mozilla-central/source/image/Image.cpp#120",
            "https://hg.mozilla.org/mozilla-central/file/abcdef012345/netwerk/base/nsIO.cpp",
            "hg 0123456789ab + `dom/base/Document.cpp`; image/Image.cpp@abc:3",
            "file_history FetchBackend.kt (nightly)", "facets version 157.0/157.0.1", "bug 1"])
        self.assertEqual(se._cited_paths(f),
                         ["image/Image.cpp", "netwerk/base/nsIO.cpp", "dom/base/Document.cpp"])
        self.assertEqual(se._cited_paths(None), [])

    def test_the_signature_bugs_vote(self):
        bugs = [
            {"id": 1, "product": "Core", "component": "Storage", "resolution": "FIXED",
             "cf_crash_signature": "[@ sig]"},
            {"id": 2, "product": "Core", "component": "Networking", "resolution": "",
             "cf_crash_signature": "[@ sig]"},
            {"id": 3, "product": "Thunderbird", "component": "General", "resolution": "",
             "cf_crash_signature": "[@ sig]"},
            {"id": 4, "product": "Core", "component": "Other", "resolution": "",
             "cf_crash_signature": "[@ sig | more]"},
        ]
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"bugs": bugs}
        resp.raise_for_status.return_value = None
        with mock.patch.object(se.net, "get", return_value=resp):
            self.assertEqual(se._component_from_signature_bugs("sig", "Firefox"),
                             ("Core", "Networking"), "open bugs outrank fixed, other apps are out")


class TestVenue(unittest.TestCase):
    def test_a_bug_filed_for_the_spike_wins_over_the_oldest(self):
        old = {"id": 1, "creation_time": "2024-01-01T00:00:00Z"}
        new = {"id": 9, "creation_time": "2026-09-03T08:00:00Z"}
        venue, for_spike = se._pick_venue([old, new], date(2026, 9, 3))
        self.assertEqual((venue["id"], for_spike), (9, True))
        venue, for_spike = se._pick_venue([old], date(2026, 9, 3))
        self.assertEqual((venue["id"], for_spike), (1, False))
        self.assertIsNone(se._pick_venue([], date(2026, 9, 3)))


def _esc(**over):
    base = dict(id=7, signature="mozilla::Foo::Bar", product="Firefox", channel="nightly",
                build_day=date(2026, 9, 3), buildid="20260903093145", uuid="u-1",
                payload={"spike": {"kind": "build_day"}}, status="pending", attempts=0)
    base.update(over)
    return SimpleNamespace(**base)


class TestTheFallbackSeedCarriesThePoisonCounts(unittest.TestCase):
    """Fallback seeds must pass population counts to the spike filer."""
    def test_build_spike_brief_passes_the_counts_to_the_filer(self):
        from crashclouseau import inspector, sigage, sigfamily
        from crashclouseau.agent import orchestrator
        population = {"reports": 73, "poison": 9, "names": 1, "days": 182}
        variant = "Foo::Bar | mozilla::Foo::Bar"
        family = {"predecessors": [], "siblings": [
            {"signature": variant, "relation": "frame-variant", "status": "older"}],
            "lookup": "ok"}
        with (
            mock.patch.object(orchestrator, "build_seed", return_value=None),
            mock.patch.object(models.CrashStack, "get_by_uuid", return_value=({}, {"node": ""})),
            mock.patch.object(inspector, "get_crash_data", return_value={"address": "0x0"}),
            mock.patch.object(orchestrator, "_signature_trend", return_value={}),
            mock.patch.object(orchestrator, "_version_rates", return_value={}),
            mock.patch.object(orchestrator, "_os_cohort", return_value={"cohort": None}),
            mock.patch.object(orchestrator, "_hardware_noise", return_value={}),
            mock.patch.object(sigage, "signature_history", return_value={}),
            mock.patch.object(sigage, "first_seen_ever", return_value={}),
            mock.patch.object(sigfamily, "lookup", return_value=family),
            mock.patch.object(sigfamily, "poison_reports", return_value=population) as query,
        ):
            brief = se.build_spike_brief(_esc(), light=True)
        query.assert_called_once_with("mozilla::Foo::Bar", [variant], "Firefox")
        self.assertEqual(brief["poison_population"], population)


class _FilerBase(unittest.TestCase):
    def setUp(self):
        self.created = []
        self.comments = []
        self.brief = {"signature": "mozilla::Foo::Bar", "channel": "nightly",
                      "product": "Firefox", "version": "157.0a1", "buildid": "20260903093145",
                      "build_day": "2026-09-03", "uuid": "u-1", "raw_crash": {},
                      "stack_frames": {"frames": [{"stackpos": 0, "function": "Foo::Bar",
                                                   "filename": "foo.cpp", "line": 1,
                                                   "module": "xul.dll"}]},
                      "spike": {"kind": "build_day", "count": 32, "installs": 21,
                                "baseline": [1, 0, 2], "ratio": 16.0, "z": 7.3, "z_min": 3.62},
                      "spike_sentence": "32 reports from 21 distinct installations on the nightly build",
                      "stacks": [{"uuid": "u-1"}], "candidate_nodes": {}}
        self.findings = SpikeFindings(
            summary="The buffer allocator rewrite made a fresh content process OOM.",
            product="Core", component="JavaScript: GC",
            culprit={"node": "2222222bbbbcccc", "bug": 22, "confidence": "high", "why": "w"},
            evidence=[{"claim": "c", "source": "s"}])
        patches = [
            mock.patch.object(config, "autofile_globally_enabled", return_value=True),
            mock.patch.object(config, "get_bugzilla_token", return_value="tok"),
            # Same-defect checks are covered in test_same_defect.py.
            mock.patch.object(config, "get_agent_same_defect",
                              return_value=dict(config.get_agent_same_defect(), enabled=False)),
            mock.patch.object(models.SpikeEscalation, "count_since", return_value=0),
            mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[]),
            mock.patch.object(bugzilla_apply, "_post_comment",
                              side_effect=lambda b, t, p, tok: self.comments.append((b, t)) or 1),
            mock.patch.object(bugzilla_apply, "_create_bug_keeping_the_bug",
                              side_effect=lambda p, tok: (self.created.append(p) or (2070000, set()))),
            mock.patch.object(bugzilla_apply, "_link_blockers", side_effect=lambda b, w, t: list(w)),
            mock.patch.object(bugzilla_apply, "_link_regressed_by",
                              side_effect=lambda b, r, t: list(r)),
            # Unless a test overrides this, train discovery fails and the preview's own-train
            # field remains.
            mock.patch("crashclouseau.sigage.affected_trains", return_value=None),
            mock.patch.object(bugzilla_apply, "_set_needinfo", return_value=None),
            mock.patch.object(bugzilla_apply, "_needinfo_hold", return_value=None),
            mock.patch.object(report_bug, "fetch_crash_reason",
                              return_value={"moz_crash_reason": "MOZ_CRASH(oops)"}),
            mock.patch.object(report_bug, "security_group", return_value="core-security"),
            mock.patch.object(se, "resolve_component",
                              return_value=("Core", "JavaScript: GC", "investigator")),
            # Nothing below the public open bugs unless a test says so: no earlier filing of
            # ours, no bug fixed after the build.
            mock.patch.object(models.Dossier, "already_filed_for_signature", return_value=None),
            mock.patch.object(models.SpikeEscalation, "prior_bug_for", return_value=None),
            mock.patch.object(models.Dossier, "filings_on", return_value=[]),
            mock.patch.object(models.SpikeEscalation, "filings_on", return_value=[]),
            # No prior filings unless overridden.
            mock.patch.object(models.SpikeEscalation, "filings_on_bug", return_value=[]),
            mock.patch.object(models.Dossier, "filings_on_bug_for_build", return_value=[]),
            mock.patch.object(bugzilla_apply, "_fixed_bugs_about", return_value=[]),
            mock.patch.object(se, "_bug_state", return_value=None),
            # Anonymous BMO sees none of our prior bugs unless a test says so: an open bug of
            # ours the public lookup did not return is then RESTRICTED (a venue), not a public
            # bucket bug that no longer carries the signature (not one).
            mock.patch.object(bugzilla_apply, "_bugs_by_id", return_value=[]),
            mock.patch.object(se, "_needinfo_person_for",
                              return_value={"nick": "dev", "account": "dev@moz.example",
                                            "name": "Dev", "email": "dev@moz.example"}),
            # Every bug the text names is public unless a test says otherwise.
            mock.patch("crashclouseau.disclosure.public_bugs",
                       side_effect=lambda ids: {int(i) for i in ids if i}),
            # Fixture landing: 2026-09-02 12:00 UTC. No later reopen or signature attachment.
            mock.patch("crashclouseau.sigage.pushdate_for_node", return_value=[1788350400, 0]),
            mock.patch.object(bugzilla_apply, "_last_reopened", return_value=None),
            mock.patch.object(bugzilla_apply, "_signature_attached", return_value=None),
            mock.patch("crashclouseau.agent.comment_novelty.check",
                       return_value={"new_information": True, "reason": "r", "cost_usd": 0.03}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class TestFiling(_FilerBase):
    def test_the_venue_search_receives_the_product_without_a_family(self):
        se.file_spike_bug(_esc(product="Fenix"), self.brief, self.findings)
        self.assertEqual(bugzilla_apply._open_bugs_for_signature.call_args.kwargs["product"], "Fenix")

    def test_the_fixed_lookup_receives_the_product(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=None) as search:
            se._fixed_before_spending("mozilla::Foo::Bar", None, "Fenix", "20261101085933")
        self.assertEqual(search.call_args.kwargs["product"], "Fenix")

    def test_a_new_bug_carries_the_volume_the_analysis_and_the_marks(self):
        self.brief["culprit_in_window"] = True
        res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertTrue(res["filed"])
        self.assertEqual((res["bug"], res["mode"]), (2070000, "spike_new_bug"))
        self.assertEqual((res["product"], res["component"]), ("Core", "JavaScript: GC"))
        self.assertEqual(res["regressed_by"], [22])
        self.assertEqual(res["needinfo"], "dev@moz.example")
        payload = self.created[0]
        self.assertEqual(payload["summary"], "Crash in [@ mozilla::Foo::Bar]")
        self.assertEqual(payload["product"], "Core")
        # Same body builder as the ordinary filer (`bugzilla_apply._create_payload`), so a
        # spike filing is created confirmed too.
        self.assertEqual(payload["status"], "NEW")
        self.assertEqual(payload["cf_crash_signature"], "[@ mozilla::Foo::Bar]")
        self.assertEqual(payload["version"], "Trunk")
        self.assertIn("regression", payload["keywords"])
        self.assertEqual(payload["flags"][0]["requestee"], "dev@moz.example")
        self.assertNotIn("groups", payload)
        body = payload["description"]
        self.assertIn("Filed because this signature's crash volume spiked", body)
        self.assertIn("32 reports from 21 distinct installations", body)
        self.assertIn("buffer allocator rewrite", body)
        self.assertIn("Suspected regressor (high confidence)", body)
        self.assertIn("2222222bbbbcccc", body)
        self.assertIn(":dev, can you have a look please?", body)
        self.assertIn("Top 1 frames", body)
        self.assertIn("MOZ_CRASH(oops)", body)

    def test_a_culprit_outside_the_window_is_a_starting_point_without_regressed_by(self):
        self.brief["culprit_in_window"] = False
        res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertTrue(res["filed"])
        self.assertNotIn("regressed_by", res)
        body = self.created[0]["description"]
        self.assertIn("NOT an established cause", body)

    def test_a_low_confidence_culprit_is_a_starting_point_and_keeps_the_needinfo(self):
        self.brief["culprit_in_window"] = True
        self.findings.culprit.confidence = "low"
        res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertTrue(res["filed"])
        self.assertNotIn("regressed_by", res)
        self.assertEqual(res["needinfo"], "dev@moz.example")
        payload = self.created[0]
        self.assertEqual(payload["keywords"], ["crash"])
        self.assertIn("NOT an established cause (low confidence)", payload["description"])
        self.assertNotIn("Suspected regressor", payload["description"])

    def test_no_findings_still_files_the_volume(self):
        res = se.file_spike_bug(_esc(), self.brief, None, grounded=False)
        self.assertTrue(res["filed"])
        body = self.created[0]["description"]
        self.assertIn("The volume above is the finding", body)
        self.assertNotIn("Suspected regressor", body)
        self.assertEqual(self.created[0]["keywords"], ["crash"])
        self.assertNotIn("flags", self.created[0], "no culprit, nobody to ask")

    def test_an_ungrounded_run_publishes_no_analysis(self):
        res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=False)
        self.assertTrue(res["filed"])
        body = self.created[0]["description"]
        self.assertIn("consulted no source", body)
        self.assertNotIn("buffer allocator rewrite", body)
        self.assertEqual(self.created[0]["keywords"], ["crash"])

    def test_an_open_bug_on_the_signature_gets_a_comment(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2026-08-20T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": [1]}]):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["mode"]), (True, 55, "spike_comment"))
        self.assertFalse(res["venue_for_spike"])
        self.assertEqual(self.created, [])
        self.assertIn("crash volume spiked", self.comments[0][1])
        # The footer must not ask readers to resolve the existing bug.
        self.assertIn("_Posted automatically by", self.comments[0][1])
        self.assertNotIn("resolve THIS bug", self.comments[0][1])

    def test_a_quiet_open_bug_gets_the_needinfo(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2026-08-20T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["needinfo"], "dev@moz.example")
        self.assertNotIn("needinfo_withheld", res)
        self.assertIn(":dev, can you have a look please?", self.comments[0][1])
        bugzilla_apply._needinfo_hold.assert_called_once_with(55, "tok", 15)
        bugzilla_apply._set_needinfo.assert_called_once_with(55, "dev@moz.example", "tok")

    def test_a_new_bug_does_not_read_the_activity(self):
        res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["mode"], "spike_new_bug")
        bugzilla_apply._needinfo_hold.assert_not_called()

    def test_without_a_culprit_the_oldest_open_bug_gets_the_comment(self):
        findings = self.findings.model_copy(update={"culprit": None})
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["mode"]), (True, 55, "spike_comment"))

    def test_a_low_confidence_culprit_keeps_the_oldest_open_bug(self):
        findings = self.findings.model_copy(update={"culprit": dict(
            self.findings.culprit.model_dump(), confidence="low")})
        findings = SpikeFindings.model_validate(findings.model_dump())
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, findings, grounded=True)
        self.assertEqual((res["bug"], res["mode"]), (55, "spike_comment"))

    def test_a_summary_only_bug_filed_for_the_spike_loses_to_the_signature_bug(self):
        findings = self.findings.model_copy(update={"culprit": None})
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []},
                {"id": 66, "creation_time": "2026-09-03T06:00:00Z", "product": "Firefox",
                 "keywords": [], "regressed_by": [], "summary_only": True}]):
            res = se.file_spike_bug(_esc(), self.brief, findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["mode"]), (True, 55, "spike_comment"))

    def test_a_different_defect_gets_a_new_bug_that_names_it(self):
        findings = self.findings.model_copy(update={"culprit": None})
        _judge(self, {55: "different"})
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, findings, grounded=True)
        self.assertEqual((res["filed"], res["mode"]), (True, "spike_new_bug"))
        self.assertEqual([d["bug"] for d in res["different_defect"]], [55])
        self.assertEqual(self.comments, [])
        self.assertIn("appears to track a different defect", self.created[0]["description"])
        self.assertIn("- Bug 55: reason 55", self.created[0]["description"])

    def test_the_next_open_bug_gets_the_spike_comment(self):
        findings = self.findings.model_copy(update={"culprit": None})
        _judge(self, {55: "different", 56: "same"})
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []},
                {"id": 56, "creation_time": "2024-02-01T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["mode"]), (True, 56, "spike_comment"))
        self.assertEqual([d["bug"] for d in res["different_defect"]], [55])

    def test_only_a_summary_only_bug_gets_nothing(self):
        findings = self.findings.model_copy(update={"culprit": None})
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 66, "creation_time": "2026-09-03T06:00:00Z", "product": "Firefox",
                 "keywords": [], "regressed_by": [], "summary_only": True}]):
            res = se.file_spike_bug(_esc(), self.brief, findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["summary_only"]), (False, 66, True))
        self.assertEqual((self.created, self.comments), ([], []))

    def test_an_open_bug_filed_before_the_culprit_landed_gets_a_new_bug(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["mode"], res["predating_bugs"]), ("spike_new_bug", [55]))
        self.assertNotIn("venue_landing_unresolved", res)
        self.assertEqual(self.comments, [])
        self.assertIn("Filed as a new bug rather than a comment on bug 55", self.created[0]["description"])
        self.assertIn("filed before the changeset above landed", self.created[0]["description"])

    def test_an_unknown_landing_date_files_a_new_bug_that_says_so(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2026-08-20T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]), \
                mock.patch("crashclouseau.sigage.pushdate_for_node", return_value=None):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["mode"], res["predating_bugs"]), ("spike_new_bug", [55]))
        self.assertTrue(res["venue_landing_unresolved"])
        self.assertIn("could not resolve when changeset 2222222bbbbcccc landed",
                      self.created[0]["description"])

    def test_a_bug_filed_for_this_spike_that_names_its_regressor_gets_nothing(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 66, "creation_time": "2026-09-03T06:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": [22]}]):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertFalse(res["filed"])
        self.assertIn("already names its regressor", res["skipped"])
        self.assertEqual((self.created, self.comments), ([], []))

    def test_a_thunderbird_bug_or_a_meta_is_not_a_venue(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 1, "creation_time": "2024-01-01T00:00:00Z", "product": "Thunderbird",
                 "keywords": [], "regressed_by": []},
                {"id": 2, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                 "keywords": ["meta"], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["mode"], "spike_new_bug")
        body = self.created[0]["description"]
        self.assertIn("bug 1", body)
        self.assertIn("bug 2", body)

    def test_skip_and_file_new_modes(self):
        existing = [{"id": 55, "creation_time": "2024-01-01T00:00:00Z", "product": "Core",
                     "keywords": [], "regressed_by": []}]
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=existing), \
                mock.patch.object(config, "get_agent_spike_escalation",
                                  return_value=dict(config.get_agent_spike_escalation(),
                                                    comment_on_existing="skip")):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["skipped"], "open bug 55 exists")
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=existing), \
                mock.patch.object(config, "get_agent_spike_escalation",
                                  return_value=dict(config.get_agent_spike_escalation(),
                                                    comment_on_existing="file_new")):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["mode"], res["related_bugs"]), ("spike_new_bug", [55]))
        self.assertIn("filed as a new bug", self.created[0]["description"])

    def test_a_per_channel_culprit_hold_does_not_hold_a_spike(self):
        # A channel whose ordinary filing is held (`channels.<ch>.enabled: false`, as beta was
        # until 2026-09-07) still files a real spike: the hold is about culprit filings.
        agent = dict(config.get_agent())
        autofile = dict(agent["autofile"])
        autofile["channels"] = {**autofile["channels"], "beta": {"enabled": False}}
        agent["autofile"] = autofile
        with mock.patch.dict(os.environ, {"AUTOFILE_BUGS": "1"}), \
                mock.patch.object(config, "get_agent", return_value=agent):
            self.assertFalse(config.get_agent_autofile("beta")["enabled"])
            res = se.file_spike_bug(_esc(channel="beta"), dict(self.brief, channel="beta"),
                                    self.findings, grounded=True)
        self.assertTrue(res["filed"])
        self.assertEqual(self.created[0]["version"], "unspecified")

    def test_the_global_kill_switch_wins(self):
        with mock.patch.object(config, "autofile_globally_enabled", return_value=False):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["skipped"], "autofile disabled")
        self.assertEqual(self.created, [])

    def test_there_is_no_filing_cap_and_a_failed_lookup_is_retried_later(self):
        for _ in range(5):
            self.assertTrue(se.file_spike_bug(_esc(), self.brief, self.findings,
                                              grounded=True)["filed"])
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=None):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertTrue(res["retry"])

    def test_a_memory_safety_crash_is_restricted_or_not_filed(self):
        self.brief["raw_crash"] = {"json_dump": {"crash_info": {"address": "0xe5e5e5e5e5e5e5e5"}}}
        res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertTrue(res["filed"])
        self.assertEqual(self.created[0]["groups"], ["core-security"])
        self.assertEqual(res["security_groups"], ["core-security"])
        with mock.patch.object(report_bug, "security_group", return_value=None):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertFalse(res["filed"])
        self.assertIn("no security group", res["skipped"])

    def test_a_memory_safety_crash_declines_a_public_venue(self):
        self.brief["raw_crash"] = {"json_dump": {"crash_info": {"address": "0xe5e5e5e5e5e5e5e5"}}}
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 55, "creation_time": "2026-08-20T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["mode"], res["public_venue_declined"]), ("spike_new_bug", 55))
        self.assertEqual(self.comments, [])
        self.assertTrue(self.created[0]["description"].startswith("Bug 55 tracks this crash."))
        self.assertTrue(self.created[0]["summary"].startswith("Restricted analysis of bug 55: "))

    def test_an_unsymbolicated_signature_is_not_filed(self):
        res = se.file_spike_bug(_esc(signature="@0xdeadbeef"), dict(self.brief, signature="@0xdeadbeef"),
                                self.findings, grounded=True)
        self.assertIn("unsymbolicated", res["skipped"])

    def test_a_bugzilla_rejection_is_recorded_not_raised(self):
        with mock.patch.object(bugzilla_apply, "_create_bug_keeping_the_bug",
                               side_effect=RuntimeError("boom")):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertFalse(res["filed"])
        self.assertIn("bugzilla write failed", res["skipped"])
        self.assertNotIn("retry", res, "the write may have landed; never re-post blindly")

    def test_release_nominates_tracking_and_marks_an_appearance(self):
        brief = dict(self.brief, channel="release", version="155.0.1")
        res = se.file_spike_bug(_esc(channel="release"), brief, self.findings, grounded=True)
        self.assertEqual(res["tracking_nominated"], "cf_tracking_firefox155")
        self.assertEqual(self.created[0]["summary"], "Crash in [@ mozilla::Foo::Bar]",
                         "an old signature that got loud (baseline 1, 0, 2) is not new in release")
        # ...0, 0, 0 -> 50 with no earlier report on release IS new in release.
        brief["spike"] = dict(brief["spike"], count=50, installs=50, baseline=[0, 0, 0], ratio=None)
        brief["first_seen_channel"] = "20260903093145"
        res = se.file_spike_bug(_esc(channel="release"), brief, self.findings, grounded=True)
        self.assertTrue(res["filed"])
        self.assertEqual(self.created[1]["summary"], "[new in release] Crash in [@ mozilla::Foo::Bar]")


class TestTheVenueBelowThePublicBugs(_FilerBase):
    """Clouseau filed a bug on nightly for this signature; later it really spikes on beta."""

    _RESOLVED_AFTER = "2026-09-05T10:00:00Z"      # the spiking build is 20260903093145
    _RESOLVED_BEFORE = "2026-09-01T10:00:00Z"

    def _beta(self):
        return _esc(channel="beta"), dict(self.brief, channel="beta", siblings=["mozilla::Foo::Bar"])

    def _esc_nightly(self):
        return _esc(), dict(self.brief, siblings=["mozilla::Foo::Bar"])

    def test_our_open_nightly_bug_is_the_venue_for_the_beta_spike(self):
        esc, brief = self._beta()
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                {"id": 70, "creation_time": "2026-08-30T00:00:00Z", "product": "Core",
                 "keywords": [], "regressed_by": []}]):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertEqual((res["mode"], res["bug"], res["venue_kind"]), ("spike_comment", 70, "open"))
        self.assertEqual(self.created, [])

    def test_our_restricted_open_bug_still_gets_the_spike(self):
        # Public lookup sees nothing (a human restricted our bug); the database remembers it.
        esc, brief = self._beta()
        with mock.patch.object(models.Dossier, "already_filed_for_signature",
                               return_value={"uuid": "u-0", "bug": 71}), \
                mock.patch.object(se, "_bug_state", return_value={
                    "id": 71, "status": "NEW", "resolution": "", "resolved": None,
                    "assigned_to": "nobody@mozilla.org"}):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertEqual((res["mode"], res["bug"], res["venue_kind"]),
                         ("spike_comment", 71, "own_restricted"))
        self.assertEqual(self.created, [])

    def test_our_fixed_bug_declines_the_spike_when_the_fix_postdates_the_build(self):
        """Comment 10 on bug 2068262 (2026-09-11): the spike was the pre-fix population of a bug
        already fixed, and the comment told the bug's fixer that his bug was fixed, with a
        needinfo. Nothing is written, on any bug, and the record says which bug and why."""
        esc, brief = self._beta()
        with mock.patch.object(models.Dossier, "already_filed_for_signature",
                               return_value={"uuid": "u-0", "bug": 72}), \
                mock.patch.object(se, "_bug_state", return_value={
                    "id": 72, "status": "RESOLVED", "resolution": "FIXED",
                    "resolved": datetime(2026, 9, 5, 10, tzinfo=timezone.utc),
                    "assigned_to": "fixer@moz.example"}):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertFalse(res["filed"])
        self.assertEqual((res["bug"], res["venue_kind"]), (72, "fixed"))
        self.assertIn("bug 72 was fixed on 2026-09-05, after build 20260903093145", res["skipped"])
        self.assertIn("nothing to add", res["skipped"])
        self.assertNotIn("retry", res, "a fixed bug does not clear; never retried")
        self.assertEqual((self.comments, self.created), ([], []))

    def _file_rise_with_old_report(self, window_start):
        esc, brief = self._beta()
        spike = dict(brief["spike"], kind="ping_rise", window_start=window_start,
                     report={"recent": False})
        esc.payload = dict(esc.payload, spike=spike)
        with mock.patch.object(models.Dossier, "already_filed_for_signature",
                               return_value={"uuid": "u-0", "bug": 74}), \
                mock.patch.object(se, "_bug_state", return_value={
                    "id": 74, "status": "RESOLVED", "resolution": "FIXED",
                    "resolved": datetime(2026, 9, 5, 10, tzinfo=timezone.utc),
                    "assigned_to": "fixer@moz.example"}):
            return se.file_spike_bug(esc, dict(brief, spike=spike), self.findings, grounded=True)

    def test_a_fix_before_the_rise_allows_filing_with_an_older_report(self):
        self.assertEqual(self._file_rise_with_old_report("2026-09-10")["mode"], "spike_new_bug")

    def test_a_fix_after_the_rise_declines_filing_with_an_older_report(self):
        res = self._file_rise_with_old_report("2026-09-04")
        self.assertEqual((res["bug"], res["venue_kind"]), (74, "fixed"))
        self.assertIn("bug 74 was fixed on 2026-09-05, after the rise began on 2026-09-04",
                      res["skipped"])

    def test_a_fix_already_in_the_build_means_a_new_bug(self):
        esc, brief = self._beta()
        with mock.patch.object(models.Dossier, "already_filed_for_signature",
                               return_value={"uuid": "u-0", "bug": 73}), \
                mock.patch.object(se, "_bug_state", return_value={
                    "id": 73, "status": "RESOLVED", "resolution": "FIXED",
                    "resolved": datetime(2026, 9, 1, 10, tzinfo=timezone.utc),
                    "assigned_to": "fixer@moz.example"}):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertEqual(res["mode"], "spike_new_bug")
        self.assertEqual(self.comments, [])

    def test_our_bug_closed_wontfix_or_invalid_gets_the_spike(self):
        esc, brief = self._esc_nightly()
        for resolution in ("WONTFIX", "INVALID"):
            self.comments.clear()
            with mock.patch.object(models.Dossier, "already_filed_for_signature",
                                   return_value={"uuid": "u-0", "bug": 76}), \
                    mock.patch.object(se, "_bug_state", return_value={
                        "id": 76, "status": "RESOLVED", "resolution": resolution,
                        "resolved": datetime(2026, 9, 5, tzinfo=timezone.utc),
                        "assigned_to": ""}), \
                    mock.patch.object(bugzilla_apply, "_bugs_by_id", return_value=[{"id": 76}]):
                res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
            self.assertEqual((res["mode"], res["bug"], res["venue_kind"]),
                             ("spike_comment", 76, "own_dismissed"), resolution)
        self.assertEqual(self.created, [])

    def test_a_restricted_analysis_is_not_posted_to_our_public_closed_bug(self):
        esc, brief = self._esc_nightly()
        brief["raw_crash"] = {"json_dump": {"crash_info": {"address": "0xe5e5e5e5e5e5e5e5"}}}
        with mock.patch.object(models.Dossier, "already_filed_for_signature",
                               return_value={"uuid": "u-0", "bug": 76}), \
                mock.patch.object(se, "_bug_state", return_value={
                    "id": 76, "status": "RESOLVED", "resolution": "WONTFIX",
                    "resolved": datetime(2026, 9, 5, tzinfo=timezone.utc), "assigned_to": ""}), \
                mock.patch.object(bugzilla_apply, "_bugs_by_id", return_value=[{"id": 76}]):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertEqual((res["mode"], res["public_venue_declined"]), ("spike_new_bug", 76))
        self.assertEqual(self.comments, [])
        self.assertTrue(self.created[0]["summary"].startswith("Restricted analysis of bug 76: "))

    def test_a_bug_closed_duplicate_or_worksforme_is_not_a_venue(self):
        esc, brief = self._beta()
        for resolution in ("DUPLICATE", "WORKSFORME"):
            self.created.clear()
            with mock.patch.object(models.Dossier, "already_filed_for_signature",
                                   return_value={"uuid": "u-0", "bug": 74}), \
                    mock.patch.object(se, "_bug_state", return_value={
                        "id": 74, "status": "RESOLVED", "resolution": resolution,
                        "resolved": datetime(2026, 9, 5, tzinfo=timezone.utc), "assigned_to": ""}):
                res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
            self.assertEqual(res["mode"], "spike_new_bug", resolution)

    def test_anybodys_bug_fixed_after_the_build_declines_the_spike(self):
        esc, brief = self._beta()
        row = {"id": 88, "assigned_to": "owner@moz.example", "product": "Core"}
        with mock.patch.object(bugzilla_apply, "_fixed_bugs_about", return_value=[
                (row, datetime(2026, 9, 5, tzinfo=timezone.utc))]):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertFalse(res["filed"])
        self.assertEqual((res["bug"], res["venue_kind"]), (88, "fixed"))
        self.assertEqual((self.comments, self.created), ([], []))
        # The spike filer must opt into following duplicates to FIXED targets.
        with mock.patch.object(bugzilla_apply, "_fixed_bugs_about", return_value=[]) as fixed:
            se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertTrue(fixed.call_args.kwargs.get("follow_duplicates"))
        # Our own prior filing, still open, outranks anybody's fixed bug: the volume is news there.
        with mock.patch.object(bugzilla_apply, "_fixed_bugs_about", return_value=[
                (row, datetime(2026, 9, 5, tzinfo=timezone.utc))]), \
                mock.patch.object(models.SpikeEscalation, "prior_bug_for", return_value=75), \
                mock.patch.object(se, "_bug_state", return_value={
                    "id": 75, "status": "REOPENED", "resolution": "", "resolved": None,
                    "assigned_to": ""}):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["venue_kind"]), (True, 75, "own_restricted"))

    def test_a_memory_safety_crash_on_a_fixed_bugs_pre_fix_builds_is_declined_too(self):
        """Before 2026-09-11 this filed a NEW restricted bug saying "probably a duplicate of bug
        88": a security-grouped duplicate of a fixed bug, about crashes the fix already covers."""
        esc, brief = self._beta()
        brief["raw_crash"] = {"json_dump": {"crash_info": {"address": "0xe5e5e5e5e5e5e5e5"}}}
        with mock.patch.object(bugzilla_apply, "_fixed_bugs_about", return_value=[
                ({"id": 88, "assigned_to": ""}, datetime(2026, 9, 5, tzinfo=timezone.utc))]):
            res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["venue_kind"]), (False, 88, "fixed"))
        self.assertEqual((self.comments, self.created), ([], []))

    def test_skip_mode_still_declines_a_fixed_bug_and_skips_our_restricted_one(self):
        """`skip` means "write on no existing bug", not "pretend none exists": a bug fixed after
        the build is a decline in every mode, our restricted open bug is skipped like a public
        open one, and only a fix already IN the build (a new defect) files a new bug."""
        esc, brief = self._beta()
        skip = dict(config.get_agent_spike_escalation(), comment_on_existing="skip")
        fixed_after = ({"id": 88, "assigned_to": ""}, datetime(2026, 9, 5, tzinfo=timezone.utc))
        fixed_before = ({"id": 89, "assigned_to": ""}, datetime(2026, 9, 1, tzinfo=timezone.utc))
        with mock.patch.object(config, "get_agent_spike_escalation", return_value=skip):
            with mock.patch.object(bugzilla_apply, "_fixed_bugs_about", return_value=[fixed_after]):
                res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
            self.assertEqual((res["filed"], res["bug"], res["venue_kind"]), (False, 88, "fixed"))
            with mock.patch.object(bugzilla_apply, "_fixed_bugs_about", return_value=[fixed_before]):
                res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
            self.assertEqual(res["mode"], "spike_new_bug")
            with mock.patch.object(models.Dossier, "already_filed_for_signature",
                                   return_value={"uuid": "u-0", "bug": 71}), \
                    mock.patch.object(se, "_bug_state", return_value={
                        "id": 71, "status": "NEW", "resolution": "", "resolved": None,
                        "assigned_to": ""}):
                res = se.file_spike_bug(esc, brief, self.findings, grounded=True)
            self.assertEqual((res["filed"], res["bug"], res["skipped"]),
                             (False, 71, "open bug 71 exists"))
        self.assertEqual(self.comments, [])


class TestOurRestrictedDuplicate(_FilerBase):
    _SIBLING = "mozilla::Foo::Bar | Baz"

    def setUp(self):
        super().setUp()
        self.target = {"id": 80, "creation_time": "2025-03-03T15:41:09Z", "product": "Core",
                       "resolution": ""}
        self.duplicate = {"resolution": "DUPLICATE", "dupe_of": 80,
                          "resolved": datetime(2026, 9, 3, 8, tzinfo=timezone.utc)}
        self.brief["culprit_in_window"] = True
        models.Dossier.filings_on.return_value = [self._filing(71)]
        se._bug_state.return_value = self.duplicate
        bugzilla_apply._bugs_by_id.return_value = [self.target]
        bugzilla_apply._open_bugs_for_signature.return_value = [self.target]

    def _filing(self, bug, signature=None, bucket="", bucket_title=""):
        return {"bug": bug, "signature": signature or self.brief["signature"],
                "bucket": bucket, "bucket_title": bucket_title}

    def _file(self):
        return se.file_spike_bug(_esc(), self.brief, self.findings)

    def _record_sibling_filing(self):
        self.brief["siblings"] = [self.brief["signature"], self._SIBLING]
        models.Dossier.filings_on.return_value = [self._filing(71, self._SIBLING)]

    def test_a_recent_duplicate_dates_an_old_venue(self):
        result = self._file()
        self.assertEqual((result["mode"], result["bug"]), ("spike_comment", 80))

    def test_an_old_duplicate_does_not_make_its_target_current(self):
        self.duplicate["resolved"] = datetime(2025, 6, 1, tzinfo=timezone.utc)
        result = self._file()
        self.assertEqual(result["mode"], "spike_new_bug")
        self.assertEqual(result["predating_bugs"], [80])

    def test_an_anonymously_unreadable_target_is_not_a_venue(self):
        bugzilla_apply._open_bugs_for_signature.return_value = []
        bugzilla_apply._bugs_by_id.return_value = []
        self.assertEqual(self._file()["mode"], "spike_new_bug")
        self.assertEqual(self.comments, [])

    def test_older_spike_filings_are_also_checked(self):
        models.Dossier.filings_on.return_value = []
        models.SpikeEscalation.filings_on.return_value = [self._filing(71), self._filing(90)]
        states = {71: self.duplicate, 90: {"resolution": ""}}
        se._bug_state.side_effect = lambda bug, token: states[bug]
        result = self._file()
        self.assertEqual((result["mode"], result["bug"]), ("spike_comment", 80))

    def test_duplicates_of_one_target_are_followed_together(self):
        models.Dossier.filings_on.return_value = [self._filing(71), self._filing(72)]
        later = dict(self.duplicate, resolved=datetime(2026, 9, 4, tzinfo=timezone.utc))
        se._bug_state.side_effect = lambda bug, token: {71: self.duplicate, 72: later}[bug]
        signature = self.brief["signature"]
        targets = se._own_duplicate_targets(signature, {}, [signature], "tok")
        self.assertEqual([(t["id"], t["via_duplicates"], t["venue_since"]) for t in targets],
                         [(80, [71, 72], "2026-09-04T00:00:00+00:00")])
        bugzilla_apply._bugs_by_id.assert_called_once()

    def test_bucket_metadata_survives_a_bucketless_comment(self):
        models.SpikeEscalation.filings_on.return_value = [
            self._filing(71, bucket="stack-key", bucket_title="Cause")]
        signature = self.brief["signature"]
        for current, expected in (("stack-key", [80]), ("other-key", []), ("", [])):
            with self.subTest(bucket=current):
                targets = se._own_duplicate_targets(
                    signature, {}, [signature], "tok", bucket=current)
                self.assertEqual([target["id"] for target in targets], expected)

    def test_an_exact_filing_takes_precedence_over_a_sibling_comment(self):
        self._record_sibling_filing()
        models.SpikeEscalation.filings_on.return_value = [self._filing(71)]
        stale = dict(self.target, id=95)
        bugzilla_apply._open_bugs_for_signature.return_value = [stale]

        result = self._file()
        self.assertEqual((result["mode"], result["bug"]), ("spike_comment", 80))
        se._bug_state.assert_called_once_with(71, "tok")

    def test_a_sibling_target_yields_to_exact_signature_venues_and_trackers(self):
        self._record_sibling_filing()
        exact = dict(self.target, id=95, creation_time="2026-09-02T00:00:00Z")
        bugzilla_apply._open_bugs_for_signature.return_value = [exact]
        result = self._file()
        self.assertEqual((result["mode"], result["bug"]), ("spike_comment", 95))

        exact["keywords"] = ["meta"]
        result = self._file()
        self.assertEqual(result["mode"], "spike_new_bug")
        self.assertEqual(result["meta_bugs"], [95])


class TestTheNoveltyCheck(_FilerBase):
    _OPEN = [{"id": 55, "creation_time": "2026-08-20T00:00:00Z", "product": "Core",
              "keywords": [], "regressed_by": []}]
    _KEEP = object()

    def _file(self, answer=_KEEP, below=None):
        from crashclouseau.agent import comment_novelty

        if answer is not self._KEEP:
            comment_novelty.check.return_value = answer
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature",
                               return_value=[] if below else self._OPEN), \
                mock.patch.object(se, "resolve_venue_below_public", return_value=below):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        return res, comment_novelty.check

    def test_a_comment_with_something_new_is_posted_and_the_answer_kept(self):
        res, check = self._file()
        self.assertEqual((res["filed"], res["bug"], res["mode"]), (True, 55, "spike_comment"))
        self.assertTrue(res["novelty"]["new_information"])
        draft = self.comments[0][1].replace("\n\n:dev, can you have a look please?", "", 1)
        check.assert_called_once_with(55, draft, spike=True)

    def test_activity_during_the_novelty_check_withholds_the_needinfo(self):
        reason = "bug 55 has a patch (attachment 9)"

        def patch_arrives(*args, **kwargs):
            bugzilla_apply._needinfo_hold.return_value = reason
            return {"new_information": True, "reason": "new crash evidence"}

        with mock.patch("crashclouseau.agent.comment_novelty.check", side_effect=patch_arrives):
            res, _ = self._file()
        self.assertEqual(res["needinfo_withheld"], reason)
        self.assertIsNone(res["needinfo"])
        [(bug_id, text)] = self.comments
        self.assertEqual(bug_id, 55)
        self.assertIn("by :dev", text)
        self.assertNotIn("can you have a look please?", text)
        bugzilla_apply._set_needinfo.assert_not_called()

    def test_a_comment_with_nothing_new_is_not_posted(self):
        res, _ = self._file({"new_information": False, "cost_usd": 0.03,
                             "reason": "Comment 75 already names bug 2074047 as the cause."})
        self.assertFalse(res["filed"])
        self.assertEqual(res["skipped"], "the comment adds nothing to bug 55: Comment 75 already "
                                         "names bug 2074047 as the cause")
        self.assertNotIn("retry", res)
        self.assertEqual(self.comments, [])
        bugzilla_apply._needinfo_hold.assert_not_called()
        bugzilla_apply._set_needinfo.assert_not_called()

    def test_an_unanswered_check_is_retried_later(self):
        res, _ = self._file(None)
        self.assertEqual((res["filed"], res["retry"]), (False, True))
        self.assertEqual(res["skipped"], "could not check whether the comment adds to bug 55")
        self.assertEqual(self.comments, [])
        bugzilla_apply._needinfo_hold.assert_not_called()

    def test_a_restricted_venue_is_posted_unchecked(self):
        res, check = self._file(below={"id": 91, "kind": "own_restricted", "assigned_to": ""})
        self.assertEqual((res["filed"], res["bug"], res["venue_kind"]),
                         (True, 91, "own_restricted"))
        check.assert_not_called()


class TestTheOneHostCheck(_FilerBase):
    _OPEN = [{"id": 55, "creation_time": "2026-08-20T00:00:00Z", "product": "Core",
              "keywords": [], "regressed_by": []}]
    _ONE = {"crashes": 38, "faceted_crashes": 38, "top_crashes": 36, "installs": 3,
            "top_share": 36 / 38, "concentrated": True}

    def _file(self, assessment, pop=None, open_bugs=True, grounded=True):
        findings = self.findings.model_copy(update={"assessment": assessment})
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature",
                               return_value=self._OPEN if open_bugs else []), \
                mock.patch.object(se, "_spike_population", return_value=pop) as read:
            res = se.file_spike_bug(_esc(), self.brief, findings, grounded=grounded)
        return res, read

    def test_one_host_and_an_external_cause_is_not_posted(self):
        for assessment in ("external", "environment"):
            res, read = self._file(assessment, dict(self._ONE))
            self.assertFalse(res["filed"])
            self.assertEqual(res["skipped"], "one installation supplied 95% of the spike's 38 "
                                             "reports and the analysis finds an {} cause"
                             .format(assessment))
            self.assertEqual(res["population"], {"crashes": 38, "installs": 3, "top_share": 0.947})
            read.assert_called_once_with(mock.ANY, "mozilla::Foo::Bar")
        self.assertEqual(self.comments, [])

    def test_what_still_posts(self):
        spread = dict(self._ONE, top_crashes=8, top_share=8 / 38, concentrated=False)
        # Truncation inflates the facet share to 56%; the full-population share is 25%.
        capped = {"crashes": 1000, "faceted_crashes": 450, "top_crashes": 250, "installs": 200,
                  "top_share": 250 / 450, "concentrated": True, "truncated": True}
        few = dict(self._ONE, crashes=4, faceted_crashes=4, top_crashes=4, top_share=1.0)
        for name, assessment, pop in (("our cause", "regression", dict(self._ONE)),
                                      ("many hosts", "external", spread),
                                      ("capped facets", "external", capped),
                                      ("too few reports", "external", few),
                                      ("unreadable", "external", None)):
            with self.subTest(name):
                res, _ = self._file(assessment, pop)
                self.assertTrue(res["filed"])
                self.assertEqual(res["mode"], "spike_comment")

    def test_ungrounded_findings_are_not_used(self):
        res, read = self._file("external", dict(self._ONE), grounded=False)
        self.assertTrue(res["filed"])
        read.assert_not_called()

    def test_a_new_bug_is_not_checked(self):
        res, read = self._file("external", dict(self._ONE), open_bugs=False)
        self.assertTrue(res["filed"])
        self.assertEqual(res["mode"], "spike_new_bug")
        read.assert_not_called()


class TestTheSpikePopulation(unittest.TestCase):
    def _read(self, esc, found):
        with mock.patch.object(spikes, "_search", return_value=found) as search:
            return se._spike_population(esc, "Foo::Bar"), search

    def test_a_build_day_reads_that_days_builds(self):
        esc = _esc(created=datetime(2026, 9, 5, tzinfo=timezone.utc))
        facets = [{"term": "1700000000", "count": 36}, {"term": "1700000500", "count": 2}]
        pop, search = self._read(esc, {"total": 38, "facets": {"install_time": facets}})
        params = search.call_args.args[0]
        self.assertEqual(params["signature"], ["=Foo::Bar"])
        self.assertEqual(params["build_id"], [">=20260903000000", "<20260904000000"])
        self.assertEqual(params["date"], [">=2026-09-03", "<2026-09-05T00:00:00+00:00"])
        self.assertEqual(params["release_channel"], "nightly")
        self.assertTrue(pop["concentrated"])
        self.assertEqual((pop["crashes"], pop["installs"]), (38, 2))

    def test_a_rate_spike_reads_its_recorded_window_and_siblings(self):
        spike = {"kind": "rate", "window_days": 5, "window_start": "2026-09-02",
                 "window_end": "2026-09-08"}
        esc = _esc(created=datetime(2026, 9, 10, tzinfo=timezone.utc),
                   payload={"spike": spike, "siblings": ["Foo::Bar", "Foo::Bar::{lambda}"]})
        _, search = self._read(esc, {"total": 0, "facets": {"install_time": []}})
        params = search.call_args.args[0]
        self.assertNotIn("build_id", params)
        self.assertEqual(params["signature"], ["=Foo::Bar", "=Foo::Bar::{lambda}"])
        self.assertEqual(params["date"], [">=2026-09-02", "<2026-09-09"])

    def test_a_version_step_reads_only_its_major(self):
        spike = {"kind": "version_step", "major": 157, "window_start": "2026-09-29",
                 "window_end": "2026-10-05"}
        esc = _esc(channel="release", created=datetime(2026, 10, 6, tzinfo=timezone.utc),
                   payload={"spike": spike, "siblings": ["Foo::Bar"]})
        _, search = self._read(esc, {"total": 0, "facets": {"install_time": []}})
        params = search.call_args.args[0]
        self.assertEqual((params["major_version"], params["date"]),
                         ("157", [">=2026-09-29", "<2026-10-06"]))
        self.assertNotIn("build_id", params)
        rate = _esc(payload={"spike": {"kind": "rate", "window_start": "2026-09-02",
                                       "window_end": "2026-09-08"}})
        self.assertNotIn("major_version", self._read(rate, {"total": 0, "facets": {
            "install_time": []}})[1].call_args.args[0])

    def test_an_older_rate_spike_reads_the_nominal_window(self):
        esc = _esc(created=datetime(2026, 9, 10, 15, tzinfo=timezone.utc),
                   payload={"spike": {"kind": "rate", "window_days": 5}})
        _, search = self._read(esc, {"total": 0, "facets": {"install_time": []}})
        self.assertEqual(search.call_args.args[0]["date"], [">=2026-09-04", "<2026-09-11"])

    def test_an_unreadable_search_is_none(self):
        with mock.patch.object(spikes, "_search", side_effect=RuntimeError("503")):
            self.assertIsNone(se._spike_population(_esc(), "Foo::Bar"))
        self.assertIsNone(self._read(_esc(), {"errors": ["x"]})[0])


class TestRepeatComments(_FilerBase):
    """Repeat comments require new analysis or a new culprit, depending on prior filings."""

    _OPEN = [{"id": 55, "creation_time": "2026-08-20T00:00:00Z", "product": "Core",
              "keywords": [], "regressed_by": []}]

    def _file(self, findings, prior, grounded=True, open_bugs=None, esc=None):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature",
                               return_value=open_bugs or self._OPEN), \
                mock.patch.object(models.SpikeEscalation, "filings_on_bug",
                                  return_value=prior) as lookup:
            res = se.file_spike_bug(esc or _esc(), self.brief, findings, grounded=grounded)
        return res, lookup

    @staticmethod
    def _prior(analysis=True, node="", bug=None, culprit_bug=None, findings=None):
        if findings is None and analysis:
            findings = {"summary": "s", "culprit": {"node": node, "bug": bug} if node else None}
        return [{"id": 3, "at": "2026-09-09", "grounded": True, "findings": findings,
                 "culprit_bug": culprit_bug}]

    def _no_culprit(self):
        return self.findings.model_copy(update={"culprit": None})

    def test_an_earlier_analysis_and_no_culprit_writes_nothing(self):
        res, lookup = self._file(self._no_culprit(), self._prior())
        lookup.assert_called_once_with(55, exclude_id=7)
        self.assertFalse(res["filed"])
        self.assertEqual((res["bug"], res["venue_kind"], res["earlier_filings"]), (55, "open", [3]))
        self.assertEqual(res["skipped"], "bug 55 already has 1 spike filing(s) of ours, the latest "
                                         "on 2026-09-09 (escalation 3); this one adds no new culprit")
        self.assertNotIn("retry", res)
        self.assertEqual((self.comments, self.created), ([], []))

    def test_a_new_culprit_is_posted_and_its_bug_recorded(self):
        res, _ = self._file(self.findings, self._prior(node="1111111aaaa", bug=11))
        self.assertEqual((res["filed"], res["bug"], res["mode"]), (True, 55, "spike_comment"))
        self.assertEqual(res["culprit_bug"], 22)

    def test_a_culprit_already_named_there_writes_nothing(self):
        for node, bug in (("2222222bbbb", None), ("", 22)):
            prior = self._prior(findings={"summary": "s", "culprit": {"node": node or "3" * 12,
                                                                      "bug": bug}})
            res, _ = self._file(self.findings, prior)
            self.assertFalse(res["filed"], (node, bug))
        open_bugs = [dict(self._OPEN[0], regressed_by=[22])]
        res, _ = self._file(self.findings, self._prior(), open_bugs=open_bugs)
        self.assertFalse(res["filed"])
        self.assertEqual(self.comments, [])

    def test_another_changeset_of_a_bug_already_named_writes_nothing(self):
        """Match the current bug resolved from hg and a prior bug stored by the filer."""
        no_bug = SpikeFindings.model_validate(dict(
            self.findings.model_dump(), culprit=dict(self.findings.culprit.model_dump(), bug=None)))
        with mock.patch("crashclouseau.sigage.json_rev", return_value={"desc": "Bug 22 - part 2"}):
            res, _ = self._file(no_bug, self._prior(node="1111111aaaa", bug=22))
        self.assertFalse(res["filed"])
        res, _ = self._file(self.findings, self._prior(node="1111111aaaa", culprit_bug=22))
        self.assertFalse(res["filed"])
        self.assertEqual(self.comments, [])

    def test_a_low_confidence_or_ungrounded_culprit_is_not_news(self):
        low = SpikeFindings.model_validate(dict(
            self.findings.model_dump(), culprit=dict(self.findings.culprit.model_dump(),
                                                     confidence="low")))
        res, _ = self._file(low, self._prior())
        self.assertFalse(res["filed"])
        res, _ = self._file(self.findings, self._prior(), grounded=False)
        self.assertFalse(res["filed"])
        self.assertEqual(self.comments, [])

    def test_after_volume_only_filings_the_first_analysis_is_posted(self):
        res, _ = self._file(self._no_culprit(), self._prior(analysis=False))
        self.assertEqual((res["filed"], res["mode"]), (True, "spike_comment"))
        res, _ = self._file(None, self._prior(analysis=False), grounded=False)
        self.assertFalse(res["filed"])
        self.assertTrue(res["skipped"].endswith("this one adds no analysis"))

    def _file_after_analysis(self, findings, own):
        with mock.patch.object(models.Dossier, "filings_on_bug_for_build",
                               return_value=own) as lookup:
            res, _ = self._file(findings, [])
        return res, lookup

    def _analysis(self, node=None, bug=None):
        return {"uuid": "earlier-crash", "at": "2026-12-10",
                "node": node or self.findings.culprit.node, "bug": bug}

    def test_our_analysis_from_this_build_naming_the_culprit_writes_nothing(self):
        own = [self._analysis()]
        res, lookup = self._file_after_analysis(self.findings, own)
        esc = _esc()
        lookup.assert_called_once_with(55, esc.signature, esc.buildid, esc.channel, esc.product)
        self.assertFalse(res["filed"])
        self.assertEqual((res["earlier_filings"], res["earlier_analyses"]), ([], [own[0]["uuid"]]))
        self.assertTrue(res["skipped"].endswith("this spike adds no new culprit"))
        res, _ = self._file_after_analysis(self._no_culprit(), own)
        self.assertFalse(res["filed"])
        self.assertEqual(self.comments, [])

    def test_a_culprit_our_analysis_did_not_name_is_posted(self):
        own = [self._analysis(node="1111111aaaa", bug=11)]
        res, _ = self._file_after_analysis(self.findings, own)
        self.assertEqual((res["filed"], res["mode"]), (True, "spike_comment"))

    def test_without_a_buildid_only_spike_filings_count(self):
        with mock.patch.object(models.Dossier, "filings_on_bug_for_build") as lookup:
            res, _ = self._file(self.findings, [], esc=_esc(buildid=None))
        lookup.assert_not_called()
        self.assertTrue(res["filed"])

    def test_an_unreadable_analysis_history_retries(self):
        res, _ = self._file_after_analysis(self.findings, None)
        self.assertFalse(res["filed"])
        self.assertTrue(res["retry"])

    def test_an_analysis_without_a_summary_is_still_an_analysis(self):
        unsummarised = self.findings.model_copy(update={"summary": ""})
        res, _ = self._file(unsummarised, self._prior(analysis=False))
        self.assertTrue(res["filed"])
        prior = self._prior(findings={"summary": "", "evidence": [{"claim": "c", "source": "s"}]})
        res, _ = self._file(self._no_culprit(), prior)
        self.assertFalse(res["filed"])
        self.assertTrue(res["skipped"].endswith("this one adds no new culprit"))

    def test_a_signature_only_filing_is_not_an_earlier_analysis(self):
        same_defect = [dict(self._prior()[0], id=4, mode="same_defect")]
        res, _ = self._file(self._no_culprit(), same_defect)
        self.assertEqual((res["filed"], res["mode"]), (True, "spike_comment"))
        res, _ = self._file(self._no_culprit(), self._prior() + same_defect)
        self.assertFalse(res["filed"])
        self.assertEqual(res["earlier_filings"], [3])

    def test_an_unreadable_history_is_retried(self):
        res, _ = self._file(self._no_culprit(), None)
        self.assertFalse(res["filed"])
        self.assertTrue(res["retry"])
        self.assertEqual(self.comments, [])

    def test_a_meta_tracker_is_gated_too(self):
        meta = [dict(self._OPEN[0], id=60, keywords=["meta"])]
        res, lookup = self._file(None, self._prior(), grounded=False, open_bugs=meta)
        lookup.assert_called_once_with(60, exclude_id=7)
        self.assertEqual((res["filed"], res["venue_kind"]), (False, "meta"))
        self.assertEqual(self.comments, [])


class _FakeEscalation:
    def __init__(self, **kw):
        self.payload = {}
        self.uuid = None
        self.__dict__.update(kw)
        self.statuses = []

    def set_status(self, status, error=None, commit=True):
        self.status = status
        self.statuses.append(status)

    def merge_payload(self, values, commit=True):
        self.payload = dict(self.payload or {}, **(values or {}))

    awaiting_report = models.SpikeEscalation.awaiting_report


class TestEscalationRows(unittest.TestCase):
    PAIR = ("s", "Firefox", "release", date(2026, 9, 1))

    def test_waiting_row_is_recorded_and_promoted_in_place(self):
        escalation = models.SpikeEscalation
        with mock.patch.object(escalation, "for_pair", return_value=None) as find, \
                mock.patch.object(models.db.session, "add") as add, \
                mock.patch.object(models.db.session, "commit"):
            row = escalation.create(*self.PAIR, kind="version_step",
                                    payload={"awaiting_report": True})
            self.assertEqual(row.status, "done")
            self.assertTrue(row.awaiting_report)
            find.return_value = row
            self.assertIs(escalation.create(*self.PAIR), row)
            promoted = escalation.create(*self.PAIR, buildid="20260901000000", uuid="u",
                                         payload={"spike": {"kind": "build_day"}})
        self.assertIs(promoted, row)
        self.assertEqual((row.status, row.kind, row.uuid), ("pending", "build_day", "u"))
        self.assertFalse(row.awaiting_report)
        add.assert_called_once_with(row)

    def test_the_cooldown_excludes_waiting_rows_in_sql(self):
        query = mock.Mock()
        with mock.patch.object(models.db.session, "query", return_value=query):
            models.SpikeEscalation.latest_for_signature(["s"], "Firefox", "release",
                                                        datetime(2026, 9, 1))
        predicate = query.filter.call_args.args[-1].compile(dialect=models.pg.dialect())
        self.assertIn("NOT", str(predicate))
        self.assertIn("@>", str(predicate))
        self.assertIn({"awaiting_report": True}, predicate.params.values())
        query.filter.return_value.order_by.return_value.first.assert_called_once_with()

    def test_waiting_rows_are_found_by_kind_in_sql(self):
        query = mock.Mock()
        with mock.patch.object(models.db.session, "query", return_value=query):
            models.SpikeEscalation.waiting_for(["s"], "Firefox", "beta", "ping_rise",
                                               datetime(2026, 9, 1))
        args = query.filter.call_args.args
        compiled = [a.compile(dialect=models.pg.dialect()) for a in args]
        self.assertIn("ping_rise", compiled[2].params.values())
        self.assertNotIn("NOT", str(compiled[-1]))
        self.assertIn("@>", str(compiled[-1]))
        self.assertIn({"awaiting_report": True}, compiled[-1].params.values())
        self.assertIsNone(models.SpikeEscalation.waiting_for([], "Firefox", "beta", "ping_rise",
                                                             datetime(2026, 9, 1)))


_ATTACHMENT = "https://bug1.bmoattachments.org/attachment.cgi?id=2"


class TestTheRepresentative(unittest.TestCase):
    def setUp(self):
        from tests import REAL_REPLAYS_TEST_CASE

        self.enterContext(mock.patch.object(se, "replays_test_case", REAL_REPLAYS_TEST_CASE))
        self.reports = self.enterContext(mock.patch.object(se, "reports_for", return_value=[]))
        self.enterContext(mock.patch.object(se, "_has_frames", return_value=True))
        self.pages = {"u-test": _ATTACHMENT, "u-real": "https://example.com/"}
        self.read = self.enterContext(mock.patch(
            "crashclouseau.inspector.get_crash_data", side_effect=self._read_report))

    def _read_report(self, uuid, download=True):
        return {"url": self.pages[uuid]}

    def _choose(self, fallback=None):
        runs = [{"uuid": "u-test", "status": "done"}]
        return se.representative_uuid(["s"], "b", "nightly", "Firefox", runs, fallback)

    def test_prefers_an_ingested_report_without_a_replay(self):
        self.reports.return_value = [("u-real", None), ("u-test", None)]
        self.assertEqual(self._choose(fallback="u-sample"), "u-real")
        self.assertEqual(self.read.call_args_list, [
            mock.call("u-test", download=False), mock.call("u-real", download=False),
        ])

    def test_uses_a_socorro_sample_when_no_stored_report_qualifies(self):
        self.assertEqual(self._choose(fallback="u-real"), "u-real")

    def test_does_not_read_a_replay_twice_when_it_is_also_the_fallback(self):
        self.reports.return_value = [("u-test", None)]
        self.assertIsNone(self._choose(fallback="u-test"))
        self.read.assert_called_once_with("u-test", download=False)

    def test_an_unreadable_report_is_still_eligible(self):
        self.read.side_effect = RuntimeError
        self.assertEqual(self._choose(fallback="u-real"), "u-real")


class TestReplayDecline(unittest.TestCase):
    def setUp(self):
        self.row = _FakeEscalation(id=5, uuid="u-test", signature="S", status="pending", attempts=0)
        self.enterContext(mock.patch.object(models.SpikeEscalation, "get", return_value=self.row))
        self.brief = self.enterContext(mock.patch.object(
            se, "build_spike_brief", return_value={"raw_crash": {"url": _ATTACHMENT}}))
        self.read = self.enterContext(mock.patch.object(se, "replays_test_case", return_value=False))
        self.agent = self.enterContext(mock.patch("crashclouseau.agent.spike_agent.run_spike_agent"))
        self.file = self.enterContext(mock.patch.object(se, "file_spike_bug"))

    def assert_declined(self):
        self.assertEqual(self.row.status, "done")
        self.assertEqual(self.row.payload["filing"], {"filed": False, "skipped": se._TEST_CASE_SKIP})
        self.agent.assert_not_called()
        self.file.assert_not_called()

    def test_worker_uses_the_brief_without_reading_the_report_again(self):
        se.run_spike_escalation(self.row.id)
        self.assert_declined()
        self.read.assert_not_called()

    def test_worker_retries_a_missing_report(self):
        self.brief.return_value = {"raw_crash": None}
        self.read.return_value = True
        se.run_spike_escalation(self.row.id)
        self.assert_declined()
        self.read.assert_called_once_with(self.row.uuid)

    def test_a_decline_keeps_a_filed_bug(self):
        filed = {"filed": True, "bug": 2100001, "mode": "new_bug"}
        self.row.status = "error"
        self.row.payload["filing"] = dict(filed)
        se.run_spike_escalation(self.row.id)
        self.assertEqual(self.row.status, "done")
        self.assertEqual(self.row.payload["filing"], filed)
        self.file.assert_not_called()

    def test_a_filing_retry_with_a_replayed_report_is_dropped(self):
        self.row.status = "done"
        self.row.payload["filing"] = {"filed": False, "retry": True}
        query = mock.Mock()
        query.filter.return_value.all.return_value = [self.row]
        with mock.patch.object(se.db.session, "query", return_value=query), \
                mock.patch.object(se, "_filing_retry_due", return_value=True), \
                mock.patch.object(se.bugzilla_apply, "filing_lock",
                                  return_value=contextlib.nullcontext(True)):
            self.assertEqual(se._retry_filings({"lookback_days": 3}), 0)
        self.assert_declined()
        self.read.assert_not_called()


class TestTheSweep(unittest.TestCase):
    def setUp(self):
        self.cfg = config.get_agent_spike_escalation()
        self.created = []
        self.enqueued = []

        def create(signature, product, channel, build_day, buildid=None, uuid=None,
                   kind="build_day", payload=None, commit=True):
            row = _FakeEscalation(id=len(self.created) + 1, signature=signature, product=product,
                                  channel=channel, build_day=build_day, buildid=buildid,
                                  uuid=uuid, kind=kind, payload=payload or {}, status="pending",
                                  attempts=0, created=datetime(2026, 9, 26, tzinfo=timezone.utc))
            self.created.append(row)
            return row

        patches = [
            mock.patch.object(models.SpikeEscalation, "for_pair", return_value=None),
            mock.patch.object(models.SpikeEscalation, "latest_for_signature", return_value=None),
            mock.patch.object(models.SpikeEscalation, "count_since", return_value=0),
            mock.patch.object(models.SpikeEscalation, "deferred", return_value=[]),
            mock.patch.object(models.SpikeEscalation, "retryable", return_value=[]),
            mock.patch.object(models.SpikeEscalation, "create", side_effect=create),
            mock.patch.object(se, "_enqueue", side_effect=lambda i, c: self.enqueued.append(i)),
            mock.patch.object(se, "classic_runs", return_value=[
                {"uuid": "u-1", "status": "done", "verdict": "abstain", "filed_bug": None}]),
            mock.patch.object(se, "representative_uuid", return_value="u-1"),
            # The family lookup (Socorro + a processed-crash fetch): no other name unless a
            # test says so.
            mock.patch.object(se, "_handoff_for_spike", return_value=None),
            mock.patch.object(se, "_trend", return_value={}),
            # The signature's own build history (Socorro): quiet unless a test says otherwise.
            mock.patch.object(spikes, "build_history", return_value=[]),
            # Bugzilla, asked before spending: no open bug, nothing fixed after the build.
            mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[]),
            mock.patch.object(se, "resolve_venue_below_public", return_value=None),
            # No hardware decline unless overridden.
            mock.patch.object(se, "_raptor_lake_before_spending", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _sweep(self, rows, room=2):
        with mock.patch.object(models.Selection, "escalation_candidates", return_value=rows):
            return se._sweep_channel("Firefox", "nightly", self.cfg, room)

    def test_a_rate_spike_records_its_window(self):
        rate = {"kind": "rate", "installs": 20, "expected_installs": 2.0, "window_days": 5}
        with mock.patch.object(spikes, "judge_selection", return_value=dict(rate)):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 1)
        spike = self.created[0].payload["spike"]
        today = date.today()
        self.assertEqual((spike["window_start"], spike["window_end"], spike["window_days"]),
                         ((today - timedelta(days=6)).isoformat(), today.isoformat(), 5))

    def test_a_rate_spike_carries_the_exposure_used_by_the_detector(self):
        exposure = {"window_start": "2026-09-01", "window_end": "2026-09-07",
                    "baseline_start": "2026-08-01", "window_installs": 4000,
                    "baseline_installs": 1000}
        trend = {"signature_trend_installs": 200, "signature_trend_expected_installs": 20,
                 "signature_trend_ratio": 10, "signature_trend_baseline_days": 31,
                 "signature_trend_window_days": 7, "rate_exposure": exposure}
        with mock.patch.object(se, "_trend", return_value=trend):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21, outcome=utils.RISING_RATE)]), 1)
        row = self.created[0]
        spike = row.payload["spike"]
        self.assertEqual(spike["rate_exposure"], exposure)
        row.created = datetime(2026, 9, 7, 12, tzinfo=timezone.utc)
        (_label, during), (_baseline, before), _end = se._spike_scopes(row, row.signature)
        self.assertEqual(during["date"], [">=2026-09-01", "<2026-09-07T12:00:00+00:00"])
        self.assertEqual(before["date"], [">=2026-08-01", "<2026-09-01"])

    def test_a_real_spike_the_pipeline_did_not_file_is_escalated(self):
        n = self._sweep([_row(32, [1, 0, 2], 21)])
        self.assertEqual(n, 1)
        self.assertEqual(self.enqueued, [1])
        row = self.created[0]
        self.assertEqual((row.signature, row.buildid, row.uuid, row.kind),
                         ("mozilla::Foo::Bar", "20260903093145", "u-1", "build_day"))
        self.assertEqual(row.payload["spike"]["count"], 32)
        self.assertIn("32 reports from 21", row.payload["spike_sentence"])
        self.assertEqual(row.payload["classic_runs"], 1)

    def test_a_spike_replaces_a_waiting_ping_step_on_its_pair(self):
        waiting = _FakeEscalation(id=9, payload={"awaiting_report": True})
        with mock.patch.object(models.SpikeEscalation, "for_pair", return_value=waiting):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 1)
        self.assertEqual(self.enqueued, [1])
        done = _FakeEscalation(id=9, payload={})
        with mock.patch.object(models.SpikeEscalation, "for_pair", return_value=done):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)

    def test_a_signature_loud_on_its_earlier_builds_is_not_a_spike(self):
        """Bug 2070317's shape: the selector's baseline is one quiet build-day, the signature's
        own builds of the weeks before carried far more. Not escalated, nothing recorded."""
        loud = [{"buildid": "20260826090609", "count": 221}, {"buildid": "20260902090331", "count": 90}]
        with mock.patch.object(spikes, "build_history", return_value=loud):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.created, [])

    def test_an_unreadable_history_escalates_nothing(self):
        with mock.patch.object(spikes, "build_history", return_value=None):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.created, [])

    def test_an_ignored_signature_is_never_escalated(self):
        """`config.ignored_signatures`: CrashChannel::OpenContentStream has `selected` rows
        inside the lookback (2026-09-08) and is a deliberate test crash, not a spike."""
        rows = [_row(32, [1, 0, 2], 21, signature="CrashChannel::OpenContentStream")]
        self.assertEqual(self._sweep(rows), 0)
        self.assertEqual(self.created, [])

    def test_zero_to_one_is_never_escalated(self):
        self.assertEqual(self._sweep([_row(1, [0, 0, 0], 1), _row(4, [0, 0, 0], 4)]), 0)
        self.assertEqual(self.created, [])

    def test_the_grace_period_lets_the_ordinary_runs_settle(self):
        fresh = datetime.now(timezone.utc).isoformat()
        self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21, first_run=fresh)]), 0)

    def test_a_pending_ordinary_run_defers(self):
        with mock.patch.object(se, "classic_runs", return_value=[
                {"uuid": "u-1", "status": "running", "filed_bug": None}]):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.created, [])

    def test_a_spike_the_ordinary_path_filed_is_recorded_and_left_alone(self):
        with mock.patch.object(se, "classic_runs", return_value=[
                {"uuid": "u-1", "status": "done", "filed_bug": {"filed": True, "bug": 2069800}}]):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.enqueued, [])
        row = self.created[0]
        self.assertEqual(row.status, "done")
        self.assertIn("2069800", row.payload["skipped"])

    def test_a_spike_on_a_fixed_bugs_pre_fix_builds_is_recorded_and_never_investigated(self):
        """Bug 2068262 again, one stage earlier: the $1 investigator ran, found the fixed bug
        itself and recommended "treat this as a duplicate of bug 2068262" -- posted on 2068262.
        The sweep asks Bugzilla first and records the decline in the filing's own shape, so the
        tasks page reads "not filed (bug 2068262)" and nothing is retried."""
        fixed = {"id": 2068262, "kind": "fixed", "assigned_to": "nika@example",
                 "resolved": datetime(2026, 9, 10, 4, 46, tzinfo=timezone.utc)}
        with mock.patch.object(se, "resolve_venue_below_public", return_value=fixed):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.enqueued, [])
        row = self.created[0]
        self.assertEqual(row.status, "done")
        filing = row.payload["filing"]
        self.assertEqual((filing["filed"], filing["bug"], filing["venue_kind"]),
                         (False, 2068262, "fixed"))
        self.assertIn("bug 2068262 was fixed on 2026-09-10, after build 20260903093145",
                      filing["skipped"])
        self.assertNotIn("retry", filing)
        self.assertNotIn("skipped", row.payload, "not a 'recorded, never run' row: the reason "
                         "is about a bug, and lives where the tasks page links it")
        # An OPEN bug outranks the fixed one, as it does in the filer: the run goes ahead and
        # the volume is commented there.
        self.created.clear()
        with mock.patch.object(se, "resolve_venue_below_public", return_value=fixed), \
                mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[
                    {"id": 90, "product": "Core", "component": "DOM: Core & HTML",
                     "summary": "Crash in [@ mozilla::Foo::Bar]",
                     "cf_crash_signature": "[@ mozilla::Foo::Bar]",
                     "creation_time": "2026-08-30T00:00:00Z", "keywords": []}]):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 1)
        # A Bugzilla that could not be read is not a fixed bug: the run goes ahead and the
        # filer asks again.
        self.created.clear()
        self.enqueued.clear()
        with mock.patch.object(se, "resolve_venue_below_public", return_value=fixed), \
                mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=None):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 1)
        # Our own restricted OPEN bug is a venue, not a decline: the run goes ahead.
        self.created.clear()
        self.enqueued.clear()
        with mock.patch.object(se, "resolve_venue_below_public", return_value={
                "id": 91, "kind": "own_restricted", "assigned_to": ""}):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 1)

    def test_a_raptor_lake_signature_is_recorded_and_never_investigated(self):
        """Record the hardware counts and reason without enqueueing an investigation."""
        noise = {"reports": 118, "broken_cpu_reports": 114, "broken_cpu_rate": 114 / 118}
        with mock.patch.object(se, "_raptor_lake_before_spending", return_value=noise) as rl:
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        rl.assert_called_once_with("mozilla::Foo::Bar", "Firefox", "nightly")
        self.assertEqual(self.enqueued, [])
        row = self.created[0]
        self.assertEqual((row.status, row.payload["hardware_noise"]), ("done", noise))
        self.assertEqual(row.payload["skipped"],
                         "114 of the signature's 118 reports on this channel in the last 364 days "
                         "use Intel Raptor Lake CPUs (family 6 model 183 "
                         "stepping 1, meta bug 1975808)")
        self.assertNotIn("filing", row.payload)

    def test_one_escalation_per_episode(self):
        with mock.patch.object(models.SpikeEscalation, "latest_for_signature",
                               return_value=_FakeEscalation(id=3)):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        with mock.patch.object(models.SpikeEscalation, "for_pair",
                               return_value=_FakeEscalation(id=3, status="done", attempts=1)):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)

    def test_a_failed_escalation_is_retried_outside_the_selection_lookback(self):
        failed = _FakeEscalation(id=3, signature="S", build_day=date(2026, 8, 20),
                                 status="error", attempts=1, payload={})
        with mock.patch.object(models.SpikeEscalation, "retryable",
                               return_value=[failed]) as retryable:
            self.assertEqual(self._sweep([]), 1)
        retryable.assert_called_once_with("Firefox", "nightly", 2)
        self.assertEqual((self.enqueued, failed.status), ([3], "pending"))
        # Selection candidates do not enqueue an existing pair again.
        with mock.patch.object(models.SpikeEscalation, "for_pair",
                               return_value=_FakeEscalation(id=3, status="error", attempts=2)):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.created, [])

    def test_declines_before_the_investigator_leave_the_daily_budget_alone(self):
        """Four hardware declines leave room for four investigations across later sweeps."""
        self.cfg = dict(self.cfg, breaker_runs_per_day=4)

        def spent(product, channel, since):
            return sum(1 for r in self.created if "queued_at" in r.payload)

        hardware = {"reports": 118, "broken_cpu_reports": 114, "broken_cpu_rate": 114 / 118}
        with mock.patch.object(models.SpikeEscalation, "count_since", side_effect=spent), \
                mock.patch.object(se, "_raptor_lake_before_spending",
                                  side_effect=lambda s, p, c: hardware if s < "E" else None):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21, signature=s)
                                          for s in ("A::a", "B::b", "C::c", "D::d")]), 0)
            self.assertEqual([r.status for r in self.created], ["done"] * 4)
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21, signature=s)
                                          for s in ("E::e", "F::f")]), 2)
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21, signature=s)
                                          for s in ("G::g", "H::h")]), 2)
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21, signature="I::i")]), 0,
                             "four investigations reach the breaker")
        self.assertEqual(self.enqueued, [5, 6, 7, 8])
        self.assertEqual(self.created[-1].status, "deferred")

    def test_the_spend_budget_counts_only_rows_sent_to_the_investigator(self):
        from sqlalchemy.dialects import postgresql

        def where(query):
            return str(query.statement.compile(dialect=postgresql.dialect())).split("WHERE")[1]

        spend = where(models.SpikeEscalation._count_query("Firefox", "nightly",
                                                          datetime(2026, 9, 27)))
        self.assertRegex(spend, r"CAST\(\(spike_escalations\.payload ->> %\(payload_1\)s\S*\) "
                                r"AS TIMESTAMP WITH TIME ZONE\) >= ")
        self.assertNotIn("updated", spend)
        retry = where(models.SpikeEscalation._retryable_query("Firefox", "nightly", 2))
        self.assertRegex(retry, r"spike_escalations\.status = %\(status_1\)s\S* AND "
                                r"spike_escalations\.attempts < %\(attempts_1\)s")

    def test_past_the_breaker_a_spike_is_deferred_and_resumed_on_a_later_day(self):
        with mock.patch.object(models.SpikeEscalation, "count_since",
                               return_value=self.cfg["breaker_runs_per_day"]):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.enqueued, [])
        row = self.created[0]
        self.assertEqual((row.status, row.uuid, row.payload["classic_runs"]), ("deferred", "u-1", 1))
        # Simulate two available budget slots with no selection candidates.
        later = [_FakeEscalation(id=n, signature="S", build_day=date(2026, 9, 3),
                                 status="deferred", attempts=0, payload={}) for n in (2, 3)]
        with mock.patch.object(models.SpikeEscalation, "deferred", return_value=[row] + later), \
                mock.patch.object(models.SpikeEscalation, "count_since",
                                  return_value=self.cfg["breaker_runs_per_day"] - 2):
            self.assertEqual(self._sweep([]), 2)
        self.assertEqual(self.enqueued, [1, 2])
        self.assertEqual([r.status for r in [row] + later], ["pending", "pending", "deferred"])

    def test_a_failed_enqueue_is_deferred_not_stranded(self):
        self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21, signature="Q::q")]), 1)
        self.assertIn("queued_at", self.created[0].payload, "the budget's clock")
        self.created.clear()
        rows = [_row(32, [1, 0, 2], 21, signature="A::a"), _row(40, [0, 0, 0], 30, signature="B::b")]
        with mock.patch.object(se, "_enqueue", side_effect=ConnectionError("redis")):
            self.assertEqual(self._sweep(rows), 0)
        self.assertEqual([r.status for r in self.created], ["deferred", "deferred"])
        self.assertFalse(any("queued_at" in r.payload for r in self.created))
        # Enqueue failure stops the restart loop and leaves rows deferred.
        again = [_FakeEscalation(id=n, signature="S", build_day=date(2026, 9, 3),
                                 status="deferred", attempts=0, payload={}) for n in (7, 8)]
        with mock.patch.object(models.SpikeEscalation, "deferred", return_value=again), \
                mock.patch.object(se, "_enqueue", side_effect=ConnectionError("redis")) as enq:
            self.assertEqual(self._sweep([]), 0)
        self.assertEqual(enq.call_count, 1)
        self.assertEqual([r.status for r in again], ["deferred", "deferred"])
        # A failed retry enqueue preserves the previous budget timestamp.
        ran = "2026-09-27T08:00:00+00:00"
        failed = _FakeEscalation(id=9, signature="S", build_day=date(2026, 9, 3), status="error",
                                 attempts=1, payload={"queued_at": ran})
        with mock.patch.object(models.SpikeEscalation, "retryable", return_value=[failed]), \
                mock.patch.object(se, "_enqueue", side_effect=ConnectionError("redis")):
            self.assertEqual(self._sweep([]), 0)
        self.assertEqual((failed.status, failed.payload["queued_at"]), ("deferred", ran))

    def test_the_reaper_defers_rows_whose_job_never_started(self):
        """The reaper defers stale pending rows for a later enqueue attempt."""
        lost = _FakeEscalation(id=1156, signature="S", status="pending", attempts=0, payload={})
        with mock.patch.object(models.SpikeEscalation, "stale_running", return_value=[]), \
                mock.patch.object(models.SpikeEscalation, "stale_pending",
                                  return_value=[lost]) as stale:
            se._reap_stale(self.cfg)
        stale.assert_called_once_with(self.cfg["job_timeout"] + se._STALE_BUFFER_S)
        self.assertEqual(lost.status, "deferred")

    def test_the_tick_room_binds(self):
        rows = [_row(32, [1, 0, 2], 21, signature="A::a"), _row(40, [0, 0, 0], 30, signature="B::b")]
        self.assertEqual(self._sweep(rows, room=1), 1)

    def test_a_lambdas_two_demanglings_are_one_spike(self):
        rows = [_row(9, [1, 0, 0], 6, signature="Q::Shutdown::<T>::operator()"),
                _row(8, [0, 1, 0], 5, signature="Q::Shutdown::$::operator()")]
        # Split, neither half clears the excess test (9 vs bar 9 on baseline 1 passes the ratio
        # but 8 does not); merged: 17 over [1, 1, 0], 11 installs.
        self.assertEqual(self._sweep(rows), 1)
        row = self.created[0]
        self.assertEqual(row.payload["spike"]["count"], 17)
        self.assertEqual(set(row.payload["siblings"]),
                         {"Q::Shutdown::<T>::operator()", "Q::Shutdown::$::operator()"})

    def test_no_stack_bearing_report_is_recorded_not_enqueued(self):
        with mock.patch.object(se, "representative_uuid", return_value=None):
            self.assertEqual(self._sweep([_row(32, [1, 0, 2], 21)]), 0)
        self.assertEqual(self.created[0].status, "done")
        self.assertIn("no ingested report", self.created[0].payload["skipped"])

    def test_the_sweep_is_off_with_the_switch(self):
        with mock.patch.object(config, "get_agent_spike_escalation",
                               return_value=dict(self.cfg, enabled=False)), \
                mock.patch.object(models.Selection, "escalation_candidates") as cands:
            self.assertEqual(se.sweep_real_spikes(), 0)
        cands.assert_not_called()


class TestRaptorLakeBeforeSpending(unittest.TestCase):
    def _check(self, **noise):
        from crashclouseau.agent import orchestrator

        with mock.patch.object(orchestrator, "_hardware_noise", return_value=noise) as hn:
            got = se._raptor_lake_before_spending("S", "Firefox", "beta")
        hn.assert_called_once_with({"signature": "S", "product": "Firefox"}, "beta")
        return got

    def test_the_ordinary_gates_cpu_arm_decides(self):
        hit = {"reports": 118, "broken_cpu_reports": 114, "broken_cpu_rate": 114 / 118,
               "bit_flip_rate": 0.43}
        self.assertEqual(self._check(**hit), hit)
        self.assertIsNone(self._check(reports=7, broken_cpu_rate=3 / 7, bit_flip_rate=0.0))
        self.assertIsNone(self._check(reports=4, broken_cpu_rate=1.0), "below the sample floor")

    def test_the_bit_flip_arm_is_not_applied(self):
        """Even a 100% bit-flip rate alone must not suppress a spike."""
        self.assertIsNone(self._check(reports=684, broken_cpu_rate=0.0, bit_flip_rate=1.0))

    def test_an_unknown_share_is_not_a_hit(self):
        self.assertIsNone(self._check(reports=None, broken_cpu_rate=None, bit_flip_rate=None))
        self.assertIsNone(self._check(reports=40, broken_cpu_rate=None, bit_flip_rate=None))


class TestSummarizeRun(unittest.TestCase):
    def test_the_ordinary_runs_conclusions_are_compacted(self):
        payload = {"dossier": {"verdict": {"decision": "abstain", "confidence": "low",
                                           "abstain_kind": "pre_existing",
                                           "abstain_reason": "old " * 400,
                                           "mechanism": {"statement": "m"}},
                               "candidate": {"node": "abc", "bug": 1},
                               "second_opinion": {"corroborates": False, "refutation": "r"}},
                   "filing_declined": {"skipped": "confidence 25 below 70"},
                   "filed_bug": {"filed": False, "skipped": "x"}}
        run = se.summarize_run("u-1", "done", payload)
        self.assertEqual((run["verdict"], run["abstain_kind"]), ("abstain", "pre_existing"))
        self.assertTrue(run["abstain_reason"].endswith("..."))
        self.assertEqual(run["candidate"], {"node": "abc", "bug": 1})
        self.assertEqual(run["second_opinion"]["corroborates"], False)
        self.assertIsNone(run["filed_bug"], "a recorded skip is not a filing")
        self.assertEqual(run["declined"], "confidence 25 below 70")
        lines = spike_agent._classic_run_lines(run)
        self.assertTrue(any("REFUTED" in line for line in lines))


class TestTheBugText(unittest.TestCase):
    _BRIEF = {"signature": "Foo::Bar", "channel": "nightly", "product": "Firefox",
              "version": "157.0a1", "buildid": "20260903093145", "build_day": "2026-09-03",
              "uuid": "u-1", "first_seen_ever": "20250101000000",
              "spike": {"kind": "build_day", "count": 32, "installs": 21, "baseline": [1, 0, 2],
                        "ratio": 16.0, "z": 7.3, "z_min": 3.62},
              "trend_sentence": "45 distinct installations in the last 7 days (67 reports), ...",
              "version_step": {"version": "155.0.1", "from_version": "155.0", "ratio": 5.5},
              "stacks": [{"uuid": "u-1"}, {"uuid": "u-2"}, {"uuid": "u-1"}]}

    def test_the_spike_paragraph(self):
        text = spike_report.spike_paragraph(self._BRIEF)
        self.assertTrue(text.startswith("**Filed because this signature's crash volume spiked.**"))
        for piece in ("32 reports from 21 distinct installations", "16.0x", "z = 7.3",
                      "45 distinct installations in the last 7 days", "155.0.1 runs at 5.5x",
                      "not new", "2025-01-01"):
            self.assertIn(piece, text)

    def test_a_new_signature_says_so(self):
        text = spike_report.signature_age_sentence(dict(self._BRIEF, first_seen_ever="20260903093145"))
        self.assertIn("is new", text)
        # New on the channel, old elsewhere: both facts, in that order.
        text = spike_report.signature_age_sentence(
            dict(self._BRIEF, channel="release", first_seen_channel="20260903093145"))
        self.assertIn("new on release", text)
        self.assertIn("first report anywhere is in build 20250101000000", text)
        # Old on the channel too.
        text = spike_report.signature_age_sentence(
            dict(self._BRIEF, channel="release", first_seen_channel="20260101000000"))
        self.assertIn("not new", text)
        self.assertNotIn("new on release", text)

    def test_an_appearance_earns_the_channel_prefix_and_a_rise_does_not(self):
        appearance = dict(self._BRIEF, channel="release",
                          spike={"kind": "build_day", "count": 50, "installs": 50,
                                 "baseline": [0, 0, 0, 0]},
                          first_seen_channel="20260903093145")
        self.assertTrue(spike_report.is_new_signature(appearance))
        p = spike_report.build_spike_preview(appearance, None, product="Core", component="General")
        self.assertEqual(p["title"], "[new in release] Crash in [@ Foo::Bar]")
        # The same shape with an earlier report on release: an old signature come back.
        self.assertFalse(spike_report.is_new_signature(
            dict(appearance, first_seen_channel="20260801000000")))
        # A rise over a non-zero baseline is never an appearance, whatever the clock says.
        self.assertFalse(spike_report.is_new_signature(dict(self._BRIEF, channel="release")))
        # Nor is a rate-path spike.
        self.assertFalse(spike_report.is_new_signature(
            dict(appearance, spike={"kind": "rate", "installs": 45})))
        # A failed channel lookup cannot make an appearance look old: new until a clock says so.
        self.assertTrue(spike_report.is_new_signature(dict(appearance, first_seen_channel=None)))
        # Nightly and beta have no prefix policy, so an appearance there stays bare.
        p = spike_report.build_spike_preview(dict(appearance, channel="nightly"), None,
                                             product="Core", component="General")
        self.assertEqual(p["title"], "Crash in [@ Foo::Bar]")

    def test_regression_and_regressed_by_follow_the_confidence(self):
        low = SpikeFindings(summary="S", culprit={"node": "abcdef0", "bug": 5, "confidence": "low"})
        p = spike_report.build_spike_preview(self._BRIEF, low, product="Core", component="General",
                                             link_regressor=True)
        self.assertEqual((p["keywords"], p["regressed_by"]), (["crash"], []))
        medium = SpikeFindings(summary="S", culprit={"node": "abcdef0", "bug": 5, "confidence": "medium"})
        p = spike_report.build_spike_preview(self._BRIEF, medium, product="Core",
                                             component="General", link_regressor=True)
        self.assertEqual((p["keywords"], p["regressed_by"]), (["crash", "regression"], [5]))
        p = spike_report.build_spike_preview(self._BRIEF, medium, product="Core",
                                             component="General", link_regressor=False)
        self.assertEqual((p["keywords"], p["regressed_by"]), (["crash", "regression"], []))
        high = SpikeFindings(summary="S", culprit={"node": "abcdef0", "bug": 5, "confidence": "high"})
        p = spike_report.build_spike_preview(self._BRIEF, high, product="Core",
                                             component="General", link_regressor=True)
        self.assertEqual(p["regressed_by"], [5])
        p = spike_report.build_spike_preview(self._BRIEF, high, product="Core",
                                             component="General", link_regressor=False)
        self.assertEqual((p["keywords"], p["regressed_by"]), (["crash", "regression"], []))

    def test_other_reports_are_linked_once_each(self):
        line = spike_report.other_reports_line(self._BRIEF)
        self.assertEqual(line.count("u-2"), 1)
        self.assertNotIn("u-1", line)

    def test_labelled_trigger_path_sections_start_paragraphs(self):
        tp = ("Mechanism (Observed): A at `f.cpp:1`. Path (observed in the pinned source): B "
              "calls C. Trigger of the population change (inferred, low): D. Derived: E.")
        text = spike_report.analysis_section(SpikeFindings(summary="S", trigger_path=tp),
                                             self._BRIEF)
        self.assertIn("Possible path to the crash:\n\nMechanism (Observed): A at `f.cpp:1`.\n\n"
                      "Path (observed in the pinned source): B calls C.\n\n"
                      "Trigger of the population change (inferred, low): D.\n\nDerived: E.", text)

    def test_unlabelled_trigger_path_stays_one_paragraph(self):
        for tp in ("A, then B.", "We saw the Path (observed): mid-sentence.",
                   "A. The callers differ: B and C."):
            text = spike_report.analysis_section(SpikeFindings(summary="S", trigger_path=tp),
                                                 self._BRIEF)
            self.assertIn("Possible path to the crash: " + tp, text)

    def test_laid_out_trigger_path_is_kept_verbatim(self):
        tp = ("Mechanism (suspected): `A` fails.\n\nPath (observed):\n1. `B` calls `C`.\n"
              "2. `C` asserts. Derived: the size is 0.\n\nTrigger (unknown): no testcase.")
        text = spike_report.analysis_section(SpikeFindings(summary="S", trigger_path=tp),
                                             self._BRIEF)
        self.assertTrue(text.endswith("Possible path to the crash:\n\n" + tp), text)

    def test_the_analysis_lists_are_bounded(self):
        f = SpikeFindings(summary="S", evidence=[{"claim": str(i), "source": "s"} for i in range(20)],
                          ruled_out=[str(i) for i in range(20)])
        text = spike_report.analysis_section(f, self._BRIEF)
        bullets = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(bullets), spike_report._MAX_EVIDENCE + spike_report._MAX_LIST)

    def test_the_bug_text_shows_the_evidence_kind_and_weighs_alternatives(self):
        """An inferred claim is marked as such with its confidence, a derived one as derived, an
        observed one reads as before; and the alternatives list is not headed "Ruled out", since
        the prompt reserves that word for a direct contradiction."""
        f = SpikeFindings(summary="S",
                          evidence=[{"claim": "i", "kind": "inferred", "confidence": "medium",
                                     "source": "s1"},
                                    {"claim": "d", "kind": "derived", "source": "s2"},
                                    {"claim": "o", "kind": "observed", "source": "s3"},
                                    {"claim": "n", "source": "s4"}],
                          ruled_out=["X: disfavored -- because"])
        text = spike_report.analysis_section(f, self._BRIEF)
        self.assertIn("- i [inferred, medium confidence] (s1)", text)
        self.assertIn("- d [derived] (s2)", text)
        self.assertIn("- o (s3)", text)
        self.assertIn("- n (s4)", text)
        self.assertIn("Alternatives considered:\n- X: disfavored -- because", text)
        self.assertNotIn("Ruled out", text)


class TestCrashStatsTools(unittest.TestCase):
    def test_the_annotation_keys_are_facetable(self):
        self.assertIn("crash_report_keys", crashstats.TERM_FIELDS)
        self.assertIn("crash_report_keys", crashstats._REPORT_KEYS)

    def test_the_ipc_fatal_error_message_is_facetable_and_printed(self):
        self.assertIn("ipc_fatal_error_msg", crashstats.TERM_FIELDS)
        self.assertIn("ipc_fatal_error_msg", crashstats._REPORT_KEYS)

    def test_facets_refuses_an_unknown_field(self):
        out = asyncio.run(crashstats.facets(crashstats.CrashStatsCtx(), "sig", "user_comments"))
        self.assertIn("not a field this tool will facet", out)
        self.assertIn("platform_pretty_version", out)

    def test_facets_splits_at_the_spike_build(self):
        calls = []

        def search(params):
            calls.append(params)
            return {"total": 10, "facets": {"process_type": [{"term": "content", "count": 8},
                                                             {"term": "parent", "count": 2}]}}
        with mock.patch.object(crashstats, "_search", side_effect=search):
            out = asyncio.run(crashstats.facets(
                crashstats.CrashStatsCtx(channel="beta"), "sig", "process_type",
                split_at_build="20260903093145"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["build_id"], ["<20260903093145"])
        self.assertEqual(calls[1]["build_id"], [">=20260903093145"])
        self.assertEqual(calls[0]["release_channel"], ["beta", "aurora"])
        self.assertIn("BEFORE build 20260903093145", out)
        self.assertIn("FROM build 20260903093145 on", out)
        self.assertIn("content: 8 (80%)", out)
        out = asyncio.run(crashstats.facets(crashstats.CrashStatsCtx(), "sig", "process_type",
                                            split_at_build="2026"))
        self.assertIn("must be a 14-digit buildid", out)

    def test_a_numeric_field_is_bucketed(self):
        calls = []

        def search(params):
            calls.append(params)
            return {"total": 3, "facets": {"histogram_uptime": [{"term": 0, "count": 2},
                                                                {"term": 60, "count": 1}]}}
        with mock.patch.object(crashstats, "_search", side_effect=search):
            out = asyncio.run(crashstats.facets(crashstats.CrashStatsCtx(), "sig", "uptime",
                                                interval="60"))
        self.assertEqual(calls[0]["_histogram_interval.uptime"], "60")
        self.assertIn("0: 2 (67%)", out)

    def test_report_prints_the_threads_and_one_stack(self):
        raw = {"product": "Firefox", "version": "157.0a1", "report_type": "hang",
               "shutdown_progress": "profile-before-change", "uptime": 80,
               "crash_report_keys": ["ShutdownProgress", "QuotaManagerShutdownTimeout"],
               "json_dump": {"crash_info": {"crashing_thread": 1, "type": "SIGABRT",
                                            "address": "0x0",
                                            "memory_accesses": [{"address": "0x18", "size": 8}]},
                             "threads": [
                                 {"thread_name": "MainThread", "frames": [
                                     {"function": "Wait", "file": "hg:hg.mozilla.org/mozilla-central:xpcom/threads/x.cpp:abc", "line": 5, "module": "xul.dll",
                                      "trust": "cfi", "inlines": [{"function": "Inner", "line": 9}]}]},
                                 {"thread_name": "Shutdown Hang Terminator", "frames": [
                                     {"function": "RunWatchdog", "module": "xul.dll"}]}]},
               "crashing_thread": 0}
        with mock.patch.object(crashstats.inspector, "get_crash_data", return_value=raw):
            out = asyncio.run(crashstats.report(crashstats.CrashStatsCtx(), "u-1"))
            other = asyncio.run(crashstats.report(crashstats.CrashStatsCtx(), "u-1", thread=1))
        self.assertIn("shutdown_progress: profile-before-change", out)
        self.assertIn("threads (2)", out)
        self.assertIn("thread 0 (MainThread) stack", out, "the hung thread, not the watchdog")
        self.assertIn("xpcom/threads/x.cpp:5", out)
        self.assertIn("crash_report_keys: ['ShutdownProgress', 'QuotaManagerShutdownTimeout']", out)
        self.assertIn("crash_info.address: 0x0", out)
        self.assertIn("crash_info.memory_accesses: [{'address': '0x18', 'size': 8}]", out)
        self.assertIn("  cfi  [xul.dll]  [inlined: Inner]", out)
        self.assertIn("thread 1 (Shutdown Hang Terminator) stack", other)
        self.assertIn("RunWatchdog", other)
        self.assertNotIn("system DLLs", out)

    def test_report_prints_system_dlls_that_contradict_the_os(self):
        raw = {"os_name": "Windows NT", "os_version": "10.0.19045",
               "json_dump": {"modules": [
                   {"filename": "ntdll.dll", "version": "6.1.7601.23539", "debug_id": "6B74B4B2"},
                   {"filename": "KexDll.dll", "version": "1.1.2.1439"}]}}
        with mock.patch.object(crashstats.inspector, "get_crash_data", return_value=raw):
            out = asyncio.run(crashstats.report(crashstats.CrashStatsCtx(), "u-1"))
        self.assertIn("system DLLs: ntdll.dll 6.1.7601.23539; KexDll.dll is loaded", out)


class TestTheHistoryInTheBugText(unittest.TestCase):
    _BRIEF = {"signature": "mozilla::Foo::Bar", "channel": "beta", "product": "Firefox",
              "buildid": "20260907090530", "build_day": "2026-09-07",
              "first_seen_channel": "20260907090530"}

    def test_an_earlier_build_with_a_report_makes_it_a_rise_not_an_appearance(self):
        spike = {"kind": "build_day", "count": 10, "installs": 6, "baseline": [0],
                 "history": [], "history_max": 0, "history_days": 21}
        self.assertTrue(spike_report.is_new_signature(dict(self._BRIEF, spike=spike)))
        old = dict(spike, history=[{"buildid": "20260902090331", "count": 1}], history_max=1)
        self.assertFalse(spike_report.is_new_signature(dict(self._BRIEF, spike=old)))

    def test_the_paragraph_names_the_horizon(self):
        spike = {"kind": "build_day", "count": 32, "installs": 21, "baseline": [1, 0, 2],
                 "history": [{"buildid": "a", "count": 4}], "history_max": 4, "history_days": 21,
                 "baseline_max": 4, "ratio": 8.0, "z": 7.0, "z_min": 3.62}
        text = spike_report.spike_paragraph(dict(self._BRIEF, spike=spike))
        self.assertIn("8.0x the loudest of the preceding build-days and of this signature's "
                      "builds over the 21 days before", text)


if __name__ == "__main__":
    unittest.main()


class TestAnExcludedCulprit(_FilerBase):
    def test_a_spike_naming_an_excluded_regressor_is_not_filed(self):
        with mock.patch.object(config, "autofile_skip_regressor_bugs",
                               return_value=frozenset({22})):
            out = se.file_spike_bug(_esc(), self.brief, self.findings)
            self.assertFalse(out["filed"])
            self.assertEqual(out["skipped"], "regressor bug 22 is excluded from filing "
                                             "(agent.autofile.skip_regressor_bugs)")
        self.assertEqual((self.created, self.comments), ([], []))
        with mock.patch.object(config, "autofile_skip_regressor_bugs", return_value=frozenset()):
            self.assertTrue(se.file_spike_bug(_esc(), self.brief, self.findings)["filed"])


class TestABackedOutCulprit(_FilerBase):
    BACKOUT = "72f8ce062f6096c1bfac61dfc7f7f87a0eeb21fa"
    # The fixture build is 2026-09-03 09:31:45 UTC.
    AFTER, BEFORE = 1788447600, 1788422400

    def setUp(self):
        super().setUp()
        from tests import REAL_CULPRIT_BACKOUT

        self.enterContext(mock.patch.object(se, "_culprit_backout", REAL_CULPRIT_BACKOUT))
        self.lookup = self.enterContext(mock.patch(
            "crashclouseau.sigage.backedout_by_for_node", return_value=self.BACKOUT))
        self.revision = self.enterContext(mock.patch(
            "crashclouseau.sigage.json_rev", return_value={"pushdate": [self.AFTER, 0]}))

    def _file(self, channel="nightly"):
        return se.file_spike_bug(_esc(channel=channel), self.brief, self.findings)

    def test_a_backout_after_the_build_declines_even_with_an_open_bug(self):
        self.brief["culprit_in_window"] = True
        bug = {"id": 2075860, "creation_time": "2026-01-01T00:00:00Z", "assigned_to": "",
               "regressed_by": []}
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[bug]):
            out = self._file()
        self.assertFalse(out["filed"])
        self.assertEqual(out["culprit_backedout_by"], self.BACKOUT)
        self.assertEqual(out["skipped"], (
            "the suspected regressor 2222222bbbbc (bug 22) was backed out by 72f8ce062f60 on "
            "2026-09-03, after build 20260903093145"))
        self.assertEqual((self.created, self.comments), ([], []))

    def test_a_backout_before_the_build_files(self):
        self.revision.return_value = {"pushdate": [self.BEFORE, 0]}
        out = self._file()
        self.assertTrue(out["filed"])
        self.assertNotIn("culprit_backedout_by", out)

    def test_no_backout_or_a_failed_lookup_files(self):
        for backout in ("", None):
            with self.subTest(backout=backout):
                self.lookup.return_value = backout
                self.assertTrue(self._file()["filed"])
        self.revision.assert_not_called()

    def test_an_unknown_backout_landing_files(self):
        self.revision.return_value = {}
        self.assertTrue(self._file()["filed"])

    def test_the_backout_and_its_landing_use_the_spike_branch(self):
        self.assertFalse(self._file(channel="beta")["filed"])
        self.lookup.assert_called_once_with(self.findings.culprit.node, "beta")
        self.revision.assert_called_once_with(self.BACKOUT, "beta")

    def test_low_confidence_and_ungrounded_culprits_are_not_checked(self):
        low = self.findings.model_copy(deep=True)
        low.culprit.confidence = "low"
        for findings, grounded in ((low, True), (self.findings, False), (None, True)):
            with self.subTest(findings=findings, grounded=grounded):
                self.assertIsNone(se._culprit_backout(
                    findings, grounded, "nightly", self.brief["buildid"]))
        self.lookup.assert_not_called()


class TestTheNeedinfoHold(unittest.TestCase):
    def setUp(self):
        self.get = self.enterContext(mock.patch.object(bugzilla_apply.net, "get"))

    def _hold(self, bug, days=15):
        self.get.return_value.json.return_value = {"bugs": [{"id": 55, **bug}]}
        return bugzilla_apply._needinfo_hold(55, "tok", days)

    def _ago(self, days):
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_non_obsolete_patches_hold(self):
        for is_patch, content_type in (
            (1, "text/plain"),
            (0, "text/x-github-pull-request"),
            (0, "text/x-phabricator-request"),
            (0, "text/x-review-board-request"),
        ):
            with self.subTest(content_type=content_type):
                attachment = {"id": 9, "is_patch": is_patch, "is_obsolete": 0,
                              "content_type": content_type}
                self.assertEqual(self._hold({"attachments": [attachment]}),
                                 "bug 55 has a patch (attachment 9)")

    def test_obsolete_patches_and_other_attachments_do_not_hold(self):
        self.assertIsNone(self._hold({"attachments": [
            {"id": 9, "is_patch": 0, "is_obsolete": 1, "content_type": "text/x-phabricator-request"},
            {"id": 10, "is_patch": 0, "is_obsolete": 0, "content_type": "text/plain"}]}))

    def test_a_recent_human_comment_holds(self):
        out = self._hold({"comments": [{"creator": "dev@moz.example", "creation_time": self._ago(3)}]})
        self.assertTrue(out.startswith("bug 55 has human activity from "))

    def test_a_recent_human_field_change_holds(self):
        out = self._hold({"history": [{"who": "dev@moz.example", "when": self._ago(3)}]})
        self.assertTrue(out.startswith("bug 55 has human activity from "))

    def test_automation_and_old_activity_do_not_hold(self):
        self.assertIsNone(self._hold({
            "comments": [{"creator": "clouseau-bot@mozilla.tld", "creation_time": self._ago(1)},
                         {"creator": "dev@moz.example", "creation_time": self._ago(40)}],
            "history": [{"who": "release-mgmt-account-bot@mozilla.tld", "when": self._ago(1)},
                        {"who": "dev@moz.example", "when": self._ago(16)}]}))

    def test_mozilla_bugs_automation_does_not_hold(self):
        self.assertIsNone(self._hold({
            "comments": [{"creator": "wptsync@mozilla.bugs", "creation_time": self._ago(1)}]}))

    def test_the_request_limits_fields_and_includes_collapsed_comments(self):
        self._hold({})
        request = self.get.call_args.kwargs
        self.assertEqual(request["headers"], {"X-Bugzilla-API-Key": "tok"})
        self.assertEqual(set(request["params"]["include_fields"].split(",")), {
            "id", "attachments.id", "attachments.is_obsolete", "attachments.is_patch",
            "attachments.content_type", "comments.creator", "comments.creation_time",
            "history.who", "history.when", "_collapsed_comments"})

    def test_the_window_is_the_configured_days(self):
        bug = {"comments": [{"creator": "dev@moz.example", "creation_time": self._ago(20)}]}
        self.assertIsNone(self._hold(bug, days=15))
        self.assertIsNotNone(self._hold(bug, days=30))

    def test_a_failed_request_holds(self):
        self.get.side_effect = RuntimeError("503")
        self.assertEqual(bugzilla_apply._needinfo_hold(55, "tok", 15), "could not read bug 55")

    def test_a_missing_bug_holds(self):
        self.get.return_value.json.return_value = {"bugs": []}
        self.assertEqual(bugzilla_apply._needinfo_hold(55, "tok", 15), "could not read bug 55")
