# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

# Fenix Java stacks deobfuscated from the build's R8 mapping (bug 2095548).
#   DATABASE_URL=sqlite:// uv run python -m unittest tests.test_r8
# `tests/r8/mapping.txt` is a hand-written R8 2.2 mapping; every expected stack below is what
# R8's own `retrace` (r8 9.5.29) prints for it.
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import copy  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

import rs_retrace  # noqa: E402

from crashclouseau import config, inspector, r8  # noqa: E402

MAPPING = Path(__file__).parent / "r8" / "mapping.txt"
SIGNATURE = "java.lang.RuntimeException: at og4.onShutdown(R8$$SyntheticClass:5)"
DEOBFUSCATED = ("java.lang.RuntimeException: at mozilla.components.browser.engine.gecko."
                "GeckoEngine._init_$lambda$1(GeckoEngine.kt:188)")
TEXT = "\n".join([
    "java.lang.RuntimeException",
    "\tat og4.onShutdown(R8$$SyntheticClass:5)",
    "\tat org.mozilla.geckoview.GeckoRuntime$1.handleMessage(GeckoRuntime.java:31)",
    "\tat a.b.d(SourceFile:6)",
    "\tat java.lang.reflect.Method.invoke(Native Method)",
])
NATIVE = {"module": "java.lang.reflect.Method", "function": "invoke", "in_app": False,
          "lineno": -2, "filename": "Method.java"}


def _crash(**kw):
    """A Fenix processed crash: the cause (`pb4`) first, the thrown exception last."""
    data = {
        "uuid": "a4599744-b142-4fea-82d5-739d10261120", "product": "Fenix",
        "release_channel": "nightly", "build": "20261119211919",
        "application_build_id": "2016197311", "signature": SIGNATURE,
        "java_stack_trace": TEXT,
        "java_exception": {"exception": {"values": [
            {"stacktrace": {"module": "", "type": "pb4", "frames": [
                {"module": "pb4", "function": "<init>", "lineno": 2, "filename": "SourceFile"}]}},
            {"stacktrace": {"module": "java.lang", "type": "RuntimeException", "frames": [
                {"module": "og4", "function": "onShutdown", "lineno": 5,
                 "filename": "R8$$SyntheticClass", "in_app": True},
                {"module": "org.mozilla.geckoview.GeckoRuntime$1", "function": "handleMessage",
                 "lineno": 31, "filename": "GeckoRuntime.java", "in_app": True},
                {"module": "a.b", "function": "d", "lineno": 6, "filename": "SourceFile"},
                dict(NATIVE),
            ]}},
        ]}},
    }
    data.update(kw)
    return data


class _WithMapping(unittest.TestCase):
    def setUp(self):
        self.retracer = rs_retrace.Retracer(MAPPING)
        self.lookup = self.enterContext(mock.patch.object(
            r8, "retracer_for", return_value=("AhEev77iQBWW5ZPK0uszeA", self.retracer)))


class TestDeobfuscate(_WithMapping):
    def test_text_and_signature(self):
        out = r8.deobfuscate(_crash())
        self.assertEqual(out["java_stack_trace"].splitlines()[1],
                         "\tat mozilla.components.browser.engine.gecko.GeckoEngine."
                         "_init_$lambda$1(GeckoEngine.kt:188)")
        self.assertEqual(out["deobfuscated_signature"], DEOBFUSCATED)
        self.assertEqual(out["signature"], SIGNATURE)
        self.assertEqual(out["java_stack_trace_obfuscated"], TEXT)
        self.assertEqual(out["r8_mapping_task"], "AhEev77iQBWW5ZPK0uszeA")

    def test_structured_frames(self):
        values = r8.deobfuscate(_crash())["java_exception"]["exception"]["values"]
        thrown = values[1]["stacktrace"]["frames"]
        got = [(f["module"], f["function"], f.get("lineno")) for f in thrown]
        self.assertEqual(got, [
            ("mozilla.components.browser.engine.gecko.GeckoEngine", "_init_$lambda$1", 188),
            ("org.mozilla.geckoview.GeckoRuntime$1", "handleMessage", 347),
            # One obfuscated frame, two source frames: `helper` inlined into `init`.
            ("mozilla.components.browser.engine.gecko.GeckoEngine", "helper", 12),
            ("mozilla.components.browser.engine.gecko.GeckoEngine", "init", 182),
            ("java.lang.reflect.Method", "invoke", -2),
        ])
        self.assertEqual(thrown[0]["filename"], "GeckoEngine.kt")
        # A frame the mapping leaves alone is Socorro's dict, untouched.
        self.assertEqual(thrown[-1], NATIVE)
        cause = values[0]["stacktrace"]
        self.assertEqual((cause["module"], cause["type"]),
                         ("kotlinx.coroutines", "CoroutinesInternalError"))
        self.assertEqual(cause["frames"][0]["lineno"], 23)

    def test_originals_untouched(self):
        data = _crash()
        before = copy.deepcopy(data)
        out = r8.deobfuscate(data)
        self.assertEqual(data, before)
        self.assertEqual(out["java_exception_obfuscated"], before["java_exception"])

    def test_signature_rule_must_reproduce_socorro(self):
        # A signature Socorro post-processed (here: not the rule's output) gets no title.
        out = r8.deobfuscate(_crash(signature="OOM | small"))
        self.assertNotIn("deobfuscated_signature", out)
        self.assertIn("r8_mapping_task", out)

    def test_not_applicable(self):
        for data in (_crash(product="Firefox"), _crash(java_stack_trace=None, java_exception=None)):
            self.assertIs(r8.deobfuscate(data), data)
        with mock.patch.object(config, "java_retrace", return_value=False):
            data = _crash()
            self.assertIs(r8.deobfuscate(data), data)

    def test_no_mapping(self):
        self.lookup.return_value = (None, None)
        data = _crash()
        self.assertIs(r8.deobfuscate(data), data)

    def test_failure_returns_the_crash(self):
        with mock.patch.object(r8, "retrace_exception", side_effect=ValueError("boom")):
            data = _crash()
            self.assertIs(r8.deobfuscate(data), data)

    def test_empty_function_frames(self):
        # `CrashReporterUnableToRestoreException`: `cls.meth` in `module`, no `function`.
        exc = {"exception": {"values": [{"stacktrace": {"module": "", "type": "X", "frames": [
            {"module": "a.b.d", "function": "", "lineno": 6, "filename": "SourceFile"}]}}]}}
        frames = r8.retrace_exception(self.retracer, exc)["exception"]["values"][0][
            "stacktrace"]["frames"]
        self.assertEqual([f["function"] for f in frames], ["helper", "init"])

    def test_get_crash_data(self):
        with mock.patch.object(inspector.socorro.ProcessedCrash, "get_processed",
                               return_value={"u": _crash()}):
            self.assertEqual(inspector.get_crash_data("u")["deobfuscated_signature"],
                             DEOBFUSCATED)


class TestSocorroSignature(unittest.TestCase):
    def test_java_signature(self):
        self.assertEqual(r8.java_signature(TEXT), SIGNATURE)
        self.assertEqual(r8.java_signature(
            "java.lang.OutOfMemoryError\n\tat java.util.Arrays.copyOf(Arrays.java:4275)"),
            "java.lang.OutOfMemoryError: at java.util.Arrays.copyOf(Arrays.java)")
        self.assertEqual(r8.java_signature(
            "java.lang.IllegalStateException: boom\n\tat a.B.c(B.kt:3)"),
            "java.lang.IllegalStateException: boom at a.B.c(B.kt:3)")
        self.assertEqual(r8.java_signature("x.Y: at @0123abcd\n\tat a.B.c(B.java:1)"),
                         "x.Y: at @<addr>: at a.B.c(B.java)")

    def test_java_exception_signature(self):
        self.assertEqual(r8.java_exception_signature(_crash()["java_exception"]),
                         "pb4: at pb4.<init>(SourceFile)")


class TestBuildTask(unittest.TestCase):
    SIGNING = {"payload": {"upstreamArtifacts": [{"taskId": "B", "taskType": "build"}]}}
    BUILD = {"metadata": {"name": "build-apk-fenix-nightly"}}
    STATUS = {"status": {"runs": [{"resolved": "2026-11-19T23:13:00.000Z"}]}}
    BID = "20261119211919"
    GOOD, OTHER = "2016197311", "2016198631"  # 11-19 23:00 / 11-26 20:00

    def setUp(self):
        self.enterContext(mock.patch.dict(r8._BUILDS, clear=True))
        self.enterContext(mock.patch.dict(r8._MISSES, clear=True))
        self.enterContext(mock.patch.dict(r8._LOADED, clear=True))
        self.load = self.enterContext(mock.patch.object(r8, "_load", return_value="R"))

    def _json(self, url):
        if url.endswith("/status"):
            return self.STATUS
        return self.BUILD if url.endswith("/task/B") else self.SIGNING

    def _resolving(self):
        return (mock.patch.object(r8.tcindex, "_leaf", return_value="S"),
                mock.patch.object(r8, "_get_json", side_effect=self._json))

    def test_resolve_build(self):
        leaf, get = self._resolving()
        with leaf as leaf, get:
            build = r8._resolve_build("nightly", self.BID)
        self.assertEqual((build.task, str(build.end)), ("B", "2026-11-19 23:13:00+00:00"))
        self.assertEqual(leaf.call_args[0][3], "fenix-nightly")
        self.assertTrue(r8._version_code_fits(build, self.GOOD))
        self.assertFalse(r8._version_code_fits(build, self.OTHER))
        self.assertTrue(r8._version_code_fits(build, None))

    def test_a_report_cannot_warm_or_poison_the_build(self):
        leaf, get = self._resolving()
        with leaf, get:
            # No versionCode first (the clustering path), then a mismatching report: refused.
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID), ("B", "R"))
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, self.OTHER),
                             (None, None))
            # ...and the mismatch cost nothing to the next valid report.
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, self.GOOD),
                             ("B", "R"))
        r8._BUILDS.clear()
        with leaf, get:
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, self.OTHER),
                             (None, None))
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, self.GOOD),
                             ("B", "R"))

    def test_an_unknown_build_end_is_not_no_bound(self):
        build = r8._Build("B", datetime(2026, 11, 19, 21, 19, 19, tzinfo=timezone.utc), None,
                          asked=0)
        r8._BUILDS[("nightly", self.BID)] = build
        early = "2016197231"  # 2026-11-19 13:00, before the push: refused outright
        with mock.patch.object(r8, "_build_end", return_value=None) as end:
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, early), (None, None))
            # The end is asked again (throttled), and until known a coded report is refused...
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, self.OTHER),
                             (None, None))
            # ...while a report with no code (the clustering walk) still gets the mapping.
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID), ("B", "R"))
        self.assertEqual(end.call_count, 1)
        build.asked = 0
        with mock.patch.object(r8, "_build_end", return_value=datetime(
                2026, 11, 19, 23, 13, tzinfo=timezone.utc)):
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, self.GOOD),
                             ("B", "R"))
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, self.OTHER),
                             (None, None))

    def test_misses_are_remembered(self):
        with mock.patch.object(r8, "_resolve_build", return_value=None) as resolve:
            for _ in range(2):
                self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID), (None, None))
        self.assertEqual(resolve.call_count, 1)

    def test_a_failure_never_escapes(self):
        with mock.patch.object(r8, "_resolve_build", side_effect=RuntimeError("index down")):
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID), (None, None))
        self.load.side_effect = RuntimeError("disk full")
        r8._MISSES.clear()
        r8._BUILDS[("nightly", self.BID)] = r8._Build("B", None, None)
        self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID), (None, None))

    def test_no_download_makes_no_network_call(self):
        with mock.patch.object(r8, "_resolve_build") as resolve:
            self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, download=False),
                             (None, None))
        resolve.assert_not_called()
        r8._BUILDS[("nightly", self.BID)] = r8._Build("B", None, None)
        self.assertEqual(r8.retracer_for("Fenix", "nightly", self.BID, download=False),
                         ("B", "R"))
        self.load.assert_called_with("B", False)

    def test_version_code_hour(self):
        self.assertEqual(str(r8.version_code_hour(self.GOOD)), "2026-11-19 23:00:00+00:00")
        self.assertIsNone(r8.version_code_hour("1"))
        self.assertIsNone(r8.version_code_hour(None))


class TestDownload(unittest.TestCase):
    def test_an_interrupted_stream_is_a_miss(self):
        import tempfile

        from urllib3.exceptions import ProtocolError

        class Response:
            status_code = 200
            headers = {"Content-Encoding": "gzip"}

            class raw:
                @staticmethod
                def stream(*args, **kwargs):
                    yield b"\x1f\x8b"
                    raise ProtocolError("Connection broken")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(r8.net, "get", return_value=Response()):
            path = os.path.join(d, "B.mapping.gz")
            self.assertFalse(r8._download("B", path))
            self.assertEqual(os.listdir(d), [])

    def test_a_stalled_download_is_cut(self):
        # The read timeout is per chunk: a trickle would never trip it, the deadline does.
        with mock.patch.object(r8.time, "monotonic", side_effect=[1, 10 ** 6]), \
                open(os.devnull, "wb") as sink:
            with self.assertRaises(ValueError):
                r8._copy([b"a", b"b"], sink, 5)


if __name__ == "__main__":
    unittest.main()
