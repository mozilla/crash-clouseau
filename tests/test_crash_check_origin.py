# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.
"""Source attribution and filing for a newly introduced crash check."""

import os
import unittest
from difflib import unified_diff
from unittest import mock

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

from crashclouseau.agent import orchestrator as orch, patch_extract  # noqa: E402
from crashclouseau.agent.schema import Confidence, Decision  # noqa: E402
from tests.test_actionable_verdict import (  # noqa: E402
    _FORBIDDEN, _actionable, _build_preview, _preview_dossier)
from tests.test_signature_age_gate import _FIRST_SEEN, _lead, _seed  # noqa: E402

_PATH = "netwerk/protocol/http/nsHttpTransaction.cpp"
_CALLER = "netwerk/protocol/http/nsHttpConnection.cpp"
_NODE = "abc123def456"
_PARENT = "111111111111"
_BUILD = "1614b00ed898"
_MESSAGE = "WriteSegments on a transaction without a connection"
_REASON = f"MOZ_DIAGNOSTIC_ASSERT(false) ({_MESSAGE})"
_CALL = f'MOZ_DIAGNOSTIC_ASSERT(false, "{_MESSAGE}");'
_EMPTY_FUNCTION = "void f() {\n}\n"
_WITH_CHECK = f"void f() {{\n  {_CALL}\n}}\n"


def _diff(before, after):
    paths = dict.fromkeys([*before, *after])
    hunks = []
    for path in paths:
        body = "".join(unified_diff(
            before.get(path, "").splitlines(keepends=True),
            after.get(path, "").splitlines(keepends=True),
            fromfile=f"a/{path}" if path in before else "/dev/null",
            tofile=f"b/{path}" if path in after else "/dev/null"))
        if body:
            mode = ""
            if path not in before:
                mode = "new file mode 100644\n"
            elif path not in after:
                mode = "deleted file mode 100644\n"
            hunks.append(f"diff --git a/{path} b/{path}\n{mode}{body}")
    return "".join(hunks)


def _uri(path, rev=_BUILD):
    return f"hg:hg.mozilla.org/releases/mozilla-beta:{path}:{rev}"


class TestCrashCheckOrigin(unittest.TestCase):
    def _find(self, before, after, *, line=2, reason=_REASON, other_sites=None,
              build=None, blamed=None, parents=(_PARENT,), unreadable=()):
        """Use real diff parsing with fixture source revisions and line blame."""
        before = {_PATH: before} if isinstance(before, str) else before
        after = {_PATH: after} if isinstance(after, str) else after
        build = after if build is None else build
        sites = {_PATH: [(line, _uri(_PATH))], **(other_sites or {})}

        def annotate(path, rev, channel, ignore_whitespace):
            rows = []
            for number, text in enumerate(build[path].splitlines(), 1):
                owner, target = (_NODE, number) if blamed is None else blamed.get(
                    number, (_PARENT, number))
                rows.append(dict(line=text + "\n", node=owner, targetline=target))
            return rows

        def read(path, rev, channel):
            if (path, rev) not in unreadable:
                return (before if rev == _PARENT else after).get(path)

        with mock.patch.object(patch_extract, "fetch_raw_diff",
                               return_value=_diff(before, after)), \
                mock.patch("crashclouseau.sigage.json_rev", return_value={"parents": parents}), \
                mock.patch("crashclouseau.hgedge.raw_file", side_effect=read), \
                mock.patch("crashclouseau.hgedge.annotate", side_effect=annotate):
            return patch_extract.crash_check_origin(_NODE, "beta", reason, sites)

    def test_records_the_candidate_line_even_after_the_source_shifts(self):
        later = "// Added after the candidate.\n" + _WITH_CHECK
        self.assertEqual(self._find(
            _EMPTY_FUNCTION, _WITH_CHECK, build={_PATH: later}, line=3,
            blamed={3: (_NODE, 2)}), {"file": _PATH, "line": 2})

    def test_verifies_the_added_multiline_check(self):
        source = ('void f() {\n  MOZ_DIAGNOSTIC_ASSERT(\n'
                  '      false /* unreachable */, "WriteSegments on a "\n'
                  '      "transaction without a connection");\n}\n')
        self.assertEqual(self._find(_EMPTY_FUNCTION, source, line=4), {"file": _PATH, "line": 2})

    def test_checks_with_nested_conditions_and_without_messages(self):
        for invocation, reason in (
                ('MOZ_RELEASE_ASSERT(Get(a, ")") < mLength);',
                 'MOZ_RELEASE_ASSERT(Get(a, ")") < mLength)'),
                ('MOZ_CRASH("Unexpected restart state");', 'MOZ_CRASH(Unexpected restart state)')):
            with self.subTest(reason=reason):
                source = f"void f() {{\n  {invocation}\n}}\n"
                self.assertEqual(self._find(_EMPTY_FUNCTION, source, reason=reason),
                                 {"file": _PATH, "line": 2})

    def test_requires_the_same_macro_and_arguments(self):
        for invocation, reason in (
                (f'LOG(("{_MESSAGE}"));', _REASON),
                (_CALL.replace("DIAGNOSTIC_ASSERT", "ASSERT"), _REASON),
                (_CALL.replace("false", "true"), _REASON),
                ("MOZ_RELEASE_ASSERT(index < lengthLimit);",
                 "MOZ_RELEASE_ASSERT(index < length)"),
                ('MOZ_RELEASE_ASSERT(index < length, "unexpected index");',
                 "MOZ_RELEASE_ASSERT(index < length)")):
            with self.subTest(invocation=invocation):
                self.assertIsNone(self._find("", invocation + "\n", line=1, reason=reason))

    def test_ignores_checks_in_comments_and_literals(self):
        for template, line in (("// {}", 1), ("/*\n{}\n*/", 2), ('u8R"tag(\n{}\n)tag";', 2)):
            with self.subTest(template=template):
                source = template.format(_CALL) + "\n"
                self.assertIsNone(self._find("", source, line=line))

    def test_ignores_checks_inside_an_existing_multiline_comment(self):
        old = "/*\n" + " * comment\n" * 8 + " */\n"
        new = old.replace(" * comment\n", f" * comment\n{_CALL}\n", 1)
        self.assertIsNone(self._find(old, new, line=3))

    def test_localizes_the_addition_among_identical_checks(self):
        old = f'void f() {{\n  MOZ_DIAGNOSTIC_ASSERT( /* old\n   */\n    false, "{_MESSAGE}");\n}}\n'
        edited = old.replace("/* old", "/* new").replace(");", ");  // clarify")
        new = edited + f"\nvoid g() {{\n  {_CALL}\n}}\n"
        self.assertIsNone(self._find(old, new))
        self.assertEqual(self._find(old, new, line=8), {"file": _PATH, "line": 8})

    def test_editing_an_existing_check_does_not_add_it(self):
        edited = _WITH_CHECK.replace(_CALL, _CALL + "  // explanation")
        self.assertIsNone(self._find(_WITH_CHECK, edited))

    def test_moving_a_check_within_a_file_does_not_add_it(self):
        padding = "int x;\n" * 8
        self.assertIsNone(self._find(_WITH_CHECK + padding, padding + _WITH_CHECK, line=10))

    def test_moving_a_check_between_files_does_not_add_it(self):
        caller = f'void h() {{\n  MOZ_DIAGNOSTIC_ASSERT(false,\n      "{_MESSAGE}");\n  f();\n}}\n'
        before = {_PATH: _EMPTY_FUNCTION, _CALLER: caller}
        after = {_PATH: _WITH_CHECK, _CALLER: caller.replace("MOZ_DIAGNOSTIC_ASSERT(false,", "log(")}
        self.assertIsNone(self._find(before, after, other_sites={_CALLER: [(4, _uri(_CALLER))]}))

    def test_another_new_file_on_the_stack_has_no_parent(self):
        before = {_PATH: _EMPTY_FUNCTION}
        after = {_PATH: _WITH_CHECK, _CALLER: "void h() { f(); }\n"}
        self.assertEqual(self._find(
            before, after, other_sites={_CALLER: [(1, _uri(_CALLER))]}),
            {"file": _PATH, "line": 2})

    def test_check_in_a_new_file(self):
        self.assertEqual(self._find({}, {_PATH: _WITH_CHECK}), {"file": _PATH, "line": 2})

    def test_requires_a_single_parent(self):
        for parents in ((), (_PARENT, "222222222222")):
            with self.subTest(parents=parents):
                self.assertIsNone(self._find(_EMPTY_FUNCTION, _WITH_CHECK, parents=parents))

    def test_abstains_when_another_changed_stack_file_cannot_be_read(self):
        before = {_PATH: _EMPTY_FUNCTION, _CALLER: "void h() { f(); }\n"}
        after = {_PATH: _WITH_CHECK, _CALLER: "void h() { f(); /* note */ }\n"}
        self.assertIsNone(self._find(
            before, after, other_sites={_CALLER: [(1, _uri(_CALLER))]},
            unreadable={(_CALLER, _PARENT)}))


class TestResolver(unittest.TestCase):
    @staticmethod
    def _raw(reason=_REASON):
        frame = {"file": _uri(_PATH), "line": 2, "function": "f"}
        return {"moz_crash_reason": reason, "json_dump": {
            "crash_info": {"crashing_thread": 0}, "threads": [{"frames": [frame]}]}}

    def test_records_only_verified_origin(self):
        seed = {"raw_crash": self._raw(), "channel": "beta"}
        origin = {"file": _PATH, "line": 6}
        with mock.patch.object(patch_extract, "crash_check_origin", return_value=origin) as find:
            orch._resolve_crash_check_origin(_actionable(), seed)
        find.assert_called_once_with(_NODE, "beta", _REASON, {_PATH: [(2, _uri(_PATH))]})
        self.assertEqual(seed["candidate_adds_crash_reason"], dict(origin, node=_NODE))

    def test_uses_the_inline_source_location(self):
        raw = self._raw()
        frame = raw["json_dump"]["threads"][0]["frames"][0]
        frame["inlines"] = [{"file": _uri(_CALLER), "line": 4}]
        seed = {"raw_crash": raw}
        with mock.patch.object(patch_extract, "crash_check_origin", return_value=None) as find:
            orch._resolve_crash_check_origin(_actionable(), seed)
        find.assert_called_once_with(_NODE, "nightly", _REASON, {
            _CALLER: [(4, _uri(_CALLER))], _PATH: [(2, _uri(_PATH))]})
        self.assertNotIn("candidate_adds_crash_reason", seed)

    def test_abstains_and_unrelated_reasons_skip_the_diff_lookup(self):
        abstain = _actionable()
        abstain.verdict = abstain.verdict.model_copy(update={"decision": Decision.abstain})
        with mock.patch.object(patch_extract, "fetch_raw_diff") as fetch:
            orch._resolve_crash_check_origin(abstain, {"raw_crash": self._raw()})
            orch._resolve_crash_check_origin(_actionable(), {"raw_crash": self._raw("out of bounds")})
        fetch.assert_not_called()


def _added(node="abc123def456"):
    return {"candidate_adds_crash_reason": {"node": node, "file": _PATH, "line": 1074}}


class TestAgeGate(unittest.TestCase):
    def test_an_old_signature_does_not_date_the_added_check(self):
        # Bug 2104120: the signature dates from 2014, the check landed 6.5 days before the build.
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(-6.5), **_added(), "buildid": _FIRST_SEEN,
                                           "signature_first_seen_ever": "20140428193813"})
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertEqual(d.corroborations["actionable_origin_age"],
                         {"landed": "2025-12-25", "days_before_build": 6.5,
                          "predates_signature": True, "adds_crash_reason": True,
                          "signature_older": True})
        self.assertEqual(d.corroborations["candidate_adds_crash_reason"]["line"], 1074)

    def test_the_actionable_flip_and_the_lead_clamp_are_skipped(self):
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(178.0), **_added(), "buildid": "20260701000000"})
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertNotIn("actionable_origin_postdates_signature", d.corroborations)
        d = _lead(Confidence.probable)
        orch._apply_signature_age_gate(d, {**_seed(178.0), **_added()})
        self.assertEqual(d.verdict.confidence, Confidence.probable)
        self.assertNotIn("stale_signature", d.corroborations)

    def test_another_candidates_check_changes_nothing(self):
        d = _actionable()
        orch._apply_signature_age_gate(d, {**_seed(178.0), **_added("fedcba987654")})
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertNotIn("candidate_adds_crash_reason", d.corroborations)


class TestTheBug(unittest.TestCase):
    _AGE = {"landed": "2026-12-02", "days_before_build": 6.7, "predates_signature": True,
            "adds_crash_reason": True, "signature_older": True}

    def test_the_bug_names_the_check_and_links_the_regressor(self):
        p = _build_preview(_preview_dossier(
            actionable_origin_age=self._AGE, **_added("507a4c21a8eb")))
        c = p["comment"]
        self.assertIn("- The check that fails was added in [507a4c21a8eb](", c)
        self.assertIn("(bug 2010557) by :bobowen, which landed on 2026-12-02; older reports "
                      "under this signature are other crashes.", c)
        self.assertNotIn("also reported on builds made before", c)
        self.assertEqual(p["regressed_by"], [2010557])
        self.assertEqual(p["keywords"], ["crash", "regression"])
        self.assertEqual(p["needinfo_email"], "bob@x.com")
        for phrase in _FORBIDDEN:
            self.assertNotIn(phrase, c, phrase)

    def test_a_young_signature_gets_no_older_reports_clause(self):
        age = dict(self._AGE, signature_older=False)
        c = _build_preview(_preview_dossier(
            actionable_origin_age=age, **_added("507a4c21a8eb")))["comment"]
        self.assertIn("which landed on 2026-12-02.", c)
        self.assertNotIn("other crashes", c)

    def test_an_out_of_window_lead_calls_it_a_regressor_everywhere(self):
        # Review of d1e2c38: the fields said regression while the text disclaimed the cause.
        d = _preview_dossier(candidate_in_pushlog_window=False, **_added("507a4c21a8eb"))
        d["verdict"]["decision"] = "lead"
        p = _build_preview(d)
        self.assertEqual(p["regressed_by"], [2010557])
        self.assertEqual(p["keywords"], ["crash", "regression"])
        self.assertIn("Suspected regressor:", p["comment"])
        self.assertNotIn("NOT a suspected cause", p["comment"])
        d = _preview_dossier(candidate_in_pushlog_window=False)
        d["verdict"]["decision"] = "lead"
        p = _build_preview(d)
        self.assertEqual((p["regressed_by"], p["keywords"]), ([], ["crash"]))
        self.assertNotIn("Suspected regressor:", p["comment"])

    def test_another_candidates_check_links_nothing(self):
        p = _build_preview(_preview_dossier(**_added("fedcba987654")))
        self.assertEqual(p["regressed_by"], [])
        self.assertEqual(p["keywords"], ["crash"])


if __name__ == "__main__":
    unittest.main()
