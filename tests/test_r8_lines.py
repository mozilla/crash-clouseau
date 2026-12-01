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
                mock.patch.object(models.R8Stack, "has", return_value=retraced), \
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
