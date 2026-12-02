# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

# A Java stack retraced from its build's R8 mapping has source lines: trusted per stack, whatever
# `java.trust_line_numbers` says (bug 2095548).
#   DATABASE_URL=sqlite:// uv run python -m unittest tests.test_r8_lines
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import unittest  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from unittest import mock  # noqa: E402

import rs_retrace  # noqa: E402

from crashclouseau import app, config, db, java, models, r8  # noqa: E402
from crashclouseau.agent import orchestrator, roles, spike_escalation, triage  # noqa: E402
from tests.r8 import MAPPING, exception_value, frame, java_exception  # noqa: E402

EXC = java_exception(exception_value(
    "java.lang.X", frame("mozilla.components.A", "f", "A.kt", 188),
    frame("android.os.Handler", "dispatchMessage", "Handler.java", 99),
), r8_retraced=True)
TEXT = "java.lang.X\n\tat mozilla.components.A.f(A.kt:188)"


def _no_path(*args, **kwargs):
    return None


class TestFrames(unittest.TestCase):
    def test_retraced_lines_are_trusted(self):
        with mock.patch.object(java, "_locate_methods") as locate:
            frames, _ = java.inspect_java_stacktrace(TEXT, "abc", java_exception=EXC,
                                                     get_full_path=_no_path, retraced=True)
        self.assertTrue(all(f["line_trusted"] is True for f in frames))
        self.assertEqual(frames[0]["line"], 188)
        # Trusted lines are scored by proximity: no method lookup in the source.
        locate.assert_not_called()

    def test_not_retraced_follows_the_pref(self):
        frames, _ = java.inspect_java_stacktrace(TEXT, "abc", java_exception=EXC,
                                                 get_full_path=_no_path, locate_methods=False)
        self.assertTrue(all(f["line_trusted"] is False for f in frames))

    def test_exception_chain(self):
        chain = java.exception_chain(EXC, get_full_path=_no_path)
        self.assertTrue(all(f["line_trusted"] for f in chain[0]))
        plain = dict(EXC, r8_retraced=False)
        self.assertFalse(any(f["line_trusted"] for f in java.exception_chain(
            plain, get_full_path=_no_path)[0]))

    def test_spike_frames(self):
        raw = {"java_exception": EXC, "r8_mapping_task": "T"}
        self.assertTrue(all(f["line_trusted"] for f in
                            spike_escalation._frames_from_java_exception(raw)))
        raw = {"java_exception": EXC}
        self.assertFalse(any(f["line_trusted"] for f in
                             spike_escalation._frames_from_java_exception(raw)))


class TestAmbiguous(unittest.TestCase):
    def setUp(self):
        self.retracer = rs_retrace.Retracer(MAPPING)

    def test_structured(self):
        exc = java_exception(exception_value(
            "java.lang.IllegalStateException", frame("a.b", "f", "SourceFile", 13),
            frame("a.b", "c", "SourceFile", 2),
        ))
        exc = r8.retrace_exception(self.retracer, exc)
        frames = exc["exception"]["values"][0]["stacktrace"]["frames"]
        self.assertEqual([(f["function"], f["lineno"], f.get("ambiguous", False)) for f in frames],
                         [("three", 50, True), ("init", 180, False)])
        with mock.patch.object(java, "_locate_methods") as locate:
            jframes, _ = java.inspect_java_stacktrace(None, "abc", java_exception=exc,
                                                      get_full_path=_no_path, retraced=True)
        self.assertEqual([f["line_trusted"] for f in jframes], [False, True])
        # Its method is located in the source like an untrusted frame's.
        self.assertEqual([f["function"] for f in locate.call_args.args[0]], ["three"])
        self.assertFalse(java.exception_chain(exc, get_full_path=_no_path)[0][0][
            "line_trusted"])
        spike = spike_escalation._frames_from_java_exception(
            {"java_exception": exc, "r8_mapping_task": "T"})
        self.assertEqual([f["line_trusted"] for f in spike], [False, True])

    def test_text(self):
        text = self.retracer.retrace("java.lang.IllegalStateException\n\tat a.b.f(SourceFile:13)"
                                     "\n\tat a.b.c(SourceFile:2)")
        jframes, _ = java.inspect_java_stacktrace(text, "abc", get_full_path=_no_path,
                                                  locate_methods=False, retraced=True)
        self.assertEqual([(f["function"], f["line"], f["line_trusted"]) for f in jframes],
                         [("three", 50, False), ("init", 180, True)])

    def test_prompt(self):
        frames = [{"stackpos": 0, "function": "three", "filename": "GeckoEngine.kt", "line": 50,
                   "line_trusted": False},
                  {"stackpos": 1, "function": "init", "filename": "GeckoEngine.kt", "line": 180}]
        text = orchestrator._stack_text(frames, line_numbers_trusted=True, java=True)
        self.assertIn("(reported line 50: ambiguous in the R8 mapping, unreliable)", text)
        self.assertIn("GeckoEngine.kt:180", text)


# Builds (and drops) its own few tables: a private sqlite database only. On Postgres the same
# round trip runs against the full schema in `test_r8_cluster`.
@unittest.skipUnless(db.engine.dialect.name == "sqlite", "creates and drops its own tables")
class TestStored(unittest.TestCase):
    def setUp(self):
        self.enterContext(app.app_context())
        t = db.Model.metadata.tables
        self.tables = [t[n] for n in ("builds", "uuids", "r8_stacks", "crashstack")]
        db.Model.metadata.create_all(bind=db.engine, tables=self.tables)
        self.addCleanup(db.Model.metadata.drop_all, bind=db.engine, tables=self.tables)
        build = models.Build(datetime(2026, 11, 19, 21, 19, 19, tzinfo=timezone.utc), "Fenix",
                             "nightly", "163.0a1", None)
        db.session.add(build)
        db.session.commit()
        db.session.add(models.UUID("u1", None, "u1", build.id))
        db.session.commit()
        self.uuidid = models.UUID.get_id("u1")
        self.addCleanup(db.session.rollback)

    def _stack(self, task):
        frame = dict(stackpos=0, original="at mozilla.components.A.f(A.kt:188)",
                     module="mozilla.components.A", filename="", function="f", line=188,
                     node="", internal=True, changesets={}, line_trusted=bool(task))
        return {"frames": [frame], "hash": "h", "r8_task": task}

    def test_put_frames_records_and_clears(self):
        models.CrashStack.put_frames("u1", self._stack("T"), True)
        self.assertEqual(models.R8Stack.get(self.uuidid), set())
        # Stored again without a mapping (kill switch, no artifact): no longer retraced.
        models.CrashStack.put_frames("u1", self._stack(None), True)
        self.assertIsNone(models.R8Stack.get(self.uuidid))

    def test_a_native_stack_does_not_touch_it(self):
        models.CrashStack.put_frames("u1", self._stack("T"), True)
        models.CrashStack.put_frames("u1", self._stack(None), False)
        self.assertEqual(models.R8Stack.get(self.uuidid), set())


class TestPrompts(unittest.TestCase):
    def test_system_prompt(self):
        r8_lines = triage._system_prompt(None, True, False)
        retraced = triage._system_prompt(None, True, True)
        self.assertIn(triage._JAVA_SYSTEM_SECTION, r8_lines)
        self.assertNotIn(triage._JAVA_SYSTEM_SECTION, retraced)
        self.assertIn(triage._JAVA_RETRACED_SYSTEM_SECTION, retraced)
        self.assertEqual(triage._system_prompt(None, False, True), triage._system_prompt(None))

    def test_roles(self):
        r8_lines = roles.build_roles(None, java=True)["skeptic"].prompt
        retraced = roles.build_roles(None, java=True, lines_trusted=True)["skeptic"].prompt
        self.assertIn(roles._JAVA_ROLE_NOTE, r8_lines)
        self.assertNotIn(roles._JAVA_ROLE_NOTE, retraced)
        self.assertIn(roles._JAVA_RETRACED_ROLE_NOTE, retraced)

    def test_the_line_warning_is_dropped(self):
        crash = {"java": True, "line_numbers_trusted": True}
        self.assertEqual(triage._java_lines(crash), [])
        self.assertTrue(triage._java_lines({"java": True, "line_numbers_trusted": False}))
        self.assertFalse(config.java_trust_line_numbers())


if __name__ == "__main__":
    unittest.main()
