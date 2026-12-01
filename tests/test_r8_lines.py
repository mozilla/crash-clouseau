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

from crashclouseau import app, config, db, java, models, r8  # noqa: E402
from crashclouseau.agent import roles, spike_escalation, triage  # noqa: E402

EXC = {"exception": {"values": [{"stacktrace": {"module": "java.lang", "type": "X", "frames": [
    {"module": "mozilla.components.A", "function": "f", "lineno": 188, "filename": "A.kt",
     "retraced": True},
    {"module": "android.os.Handler", "function": "dispatchMessage", "lineno": 99,
     "filename": "Handler.java"},
]}}]}, "r8_retraced": True}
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
        plain = dict(EXC)
        plain.pop("r8_retraced")
        self.assertFalse(any(f["line_trusted"] for f in java.exception_chain(
            plain, get_full_path=_no_path)[0]))

    def test_spike_frames(self):
        raw = {"java_exception": EXC, "r8_mapping_task": "T"}
        self.assertTrue(all(f["line_trusted"] for f in
                            spike_escalation._frames_from_java_exception(raw)))
        raw = {"java_exception": EXC}
        self.assertFalse(any(f["line_trusted"] for f in
                             spike_escalation._frames_from_java_exception(raw)))
        self.assertTrue(r8.retraced({"r8_mapping_task": "T"}))
        self.assertFalse(r8.retraced(None))


class TestAmbiguous(unittest.TestCase):
    """`tests/r8/mapping.txt`: `a.b.f:13` is a span mismatch, R8 prints 50 `<OR>` 51 `<OR>` 52."""

    def setUp(self):
        import rs_retrace
        from pathlib import Path

        self.retracer = rs_retrace.Retracer(Path(__file__).parent / "r8" / "mapping.txt")
        self.exc = {"exception": {"values": [{"stacktrace": {
            "module": "java.lang", "type": "IllegalStateException", "frames": [
                {"module": "a.b", "function": "f", "lineno": 13, "filename": "SourceFile"},
                {"module": "a.b", "function": "c", "lineno": 2, "filename": "SourceFile"}]}}]}}
        self.text = "java.lang.IllegalStateException\n\tat a.b.f(SourceFile:13)\n" \
                    "\tat a.b.c(SourceFile:2)"

    def test_structured(self):
        exc = r8.retrace_exception(self.retracer, self.exc)
        frames = exc["exception"]["values"][0]["stacktrace"]["frames"]
        self.assertEqual([(f["function"], f["lineno"], f.get("ambiguous", False)) for f in frames],
                         [("three", 50, True), ("init", 180, False)])
        with mock.patch.object(java, "_locate_methods") as locate:
            jframes, _ = java.inspect_java_stacktrace(None, "abc", java_exception=exc,
                                                      get_full_path=_no_path, retraced=True)
        self.assertEqual([f["line_trusted"] for f in jframes], [False, True])
        # Its method is located in the source like an untrusted frame's.
        self.assertEqual([f["function"] for f in locate.call_args.args[0]], ["three"])
        self.assertFalse(java.exception_chain(dict(exc), get_full_path=_no_path)[0][0][
            "line_trusted"])
        spike = spike_escalation._frames_from_java_exception(
            {"java_exception": exc, "r8_mapping_task": "T"})
        self.assertEqual([(f["line_trusted"], f["line_ambiguous"]) for f in spike],
                         [(False, True), (True, False)])

    def test_text(self):
        text = r8.retrace_text(self.retracer, self.text)
        self.assertIn("<OR>", text)
        jframes, _ = java.inspect_java_stacktrace(text, "abc", get_full_path=_no_path,
                                                  locate_methods=False, retraced=True)
        self.assertEqual([(f["function"], f["line"], f["line_trusted"]) for f in jframes],
                         [("three", 50, False), ("init", 180, True)])

    def test_prompt(self):
        from crashclouseau.agent import orchestrator

        frames = [{"stackpos": 0, "function": "three", "filename": "GeckoEngine.kt", "line": 50,
                   "line_ambiguous": True},
                  {"stackpos": 1, "function": "init", "filename": "GeckoEngine.kt", "line": 180}]
        text = orchestrator._stack_text(frames, line_numbers_trusted=True, java=True)
        self.assertIn("(reported line 50: ambiguous in the R8 mapping, unreliable)", text)
        self.assertIn("GeckoEngine.kt:180", text)


def _is_sqlite():
    try:
        return db.engine.dialect.name == "sqlite"
    except Exception:
        return False


# Builds (and drops) its own few tables: a private sqlite database only. On Postgres the same
# round trip runs against the full schema in `test_r8_cluster`.
@unittest.skipUnless(_is_sqlite(), "creates and drops its own tables")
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
        self.assertTrue(models.R8Stack.has(self.uuidid))
        # Stored again without a mapping (kill switch, no artifact): no longer retraced.
        models.CrashStack.put_frames("u1", self._stack(None), True)
        db.session.commit()
        self.assertFalse(models.R8Stack.has(self.uuidid))

    def test_a_native_stack_does_not_touch_it(self):
        models.CrashStack.put_frames("u1", self._stack("T"), True)
        native = self._stack(None)
        models.CrashStack.put_frames("u1", native, False)
        self.assertTrue(models.R8Stack.has(self.uuidid))


class TestReadBack(unittest.TestCase):
    def _get(self, retraced):
        info = {"id": 1, "channel": "nightly", "java": "jhash"}
        with mock.patch.object(models.UUID, "get_bid_chan_by_uuid", return_value=dict(info)), \
                mock.patch.object(models.R8Stack, "get",
                                  return_value=set() if retraced else None), \
                mock.patch.object(models.db.session, "query"):
            return models.CrashStack.get_by_uuid("u1")[1]

    def test_uuid_info_says_retraced(self):
        self.assertTrue(self._get(True)["r8_retraced"])
        self.assertFalse(self._get(False)["r8_retraced"])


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
