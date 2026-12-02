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
from contextlib import nullcontext  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
import gzip  # noqa: E402
from io import BytesIO  # noqa: E402
from pathlib import Path  # noqa: E402
from tempfile import TemporaryDirectory  # noqa: E402
from types import SimpleNamespace  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402

import rs_retrace  # noqa: E402
from urllib3.exceptions import ProtocolError  # noqa: E402

from crashclouseau import config, inspector, r8  # noqa: E402
from tests.r8 import DEOBFUSCATED, MAPPING, SIGNATURE, exception_value, frame, java_exception  # noqa: E402

TEXT = "\n".join([
    "java.lang.RuntimeException",
    "\tat og4.onShutdown(R8$$SyntheticClass:5)",
    "\tat org.mozilla.geckoview.GeckoRuntime$1.handleMessage(GeckoRuntime.java:31)",
    "\tat a.b.d(SourceFile:6)",
    "\tat java.lang.reflect.Method.invoke(Native Method)",
])
NATIVE = frame("java.lang.reflect.Method", "invoke", "Method.java", -2, in_app=False)


def _crash(**kw):
    """A Fenix processed crash: the cause (`pb4`) first, the thrown exception last."""
    data = {
        "uuid": "a4599744-b142-4fea-82d5-739d10261120", "product": "Fenix",
        "release_channel": "nightly", "build": "20261119211919",
        "application_build_id": "2016197311", "signature": SIGNATURE,
        "java_stack_trace": TEXT,
        "java_exception": java_exception(
            exception_value("pb4", frame("pb4", "<init>", "SourceFile", 2)),
            exception_value(
                "java.lang.RuntimeException",
                frame("og4", "onShutdown", "R8$$SyntheticClass", 5, in_app=True),
                frame("org.mozilla.geckoview.GeckoRuntime$1", "handleMessage", "GeckoRuntime.java",
                      31, in_app=True),
                frame("a.b", "d", "SourceFile", 6),
                dict(NATIVE),
            ),
        ),
    }
    data.update(kw)
    return data


class TestDeobfuscate(unittest.TestCase):
    def setUp(self):
        self.retracer = rs_retrace.Retracer(MAPPING)
        self.lookup = self.enterContext(mock.patch.object(
            r8, "retracer_for", return_value=("AhEev77iQBWW5ZPK0uszeA", self.retracer)))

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
        exc = java_exception(exception_value("X", frame("a.b.d", "", "SourceFile", 6)))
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
    PUSHED = datetime(2026, 11, 19, 21, 19, 19, tzinfo=timezone.utc)
    END = datetime(2026, 11, 19, 23, 13, tzinfo=timezone.utc)
    GOOD, OTHER = "2016197311", "2016198631"  # 11-19 23:00 / 11-26 20:00

    def setUp(self):
        self.enterContext(mock.patch.multiple(r8, _BUILDS={}, _MISSES={}))
        self.load = self.enterContext(mock.patch.object(r8, "_load", return_value="R"))

    def _lookup(self, version=None, *, download=True):
        return r8.retracer_for("Fenix", "nightly", self.BID, version, download=download)

    def _json(self, url):
        if url.endswith("/status"):
            return self.STATUS
        return self.BUILD if url.endswith("/task/B") else self.SIGNING

    def _resolving(self):
        return (mock.patch.object(r8.tcindex, "_leaf", return_value="S"),
                mock.patch.object(r8, "_get_json", side_effect=self._json))

    def test_resolve_build(self):
        leaf, get = self._resolving()
        with leaf as index, get:
            build = r8._resolve_build("nightly", self.BID)
        self.assertEqual((build.task, build.pushed, build.end), ("B", self.PUSHED, self.END))
        self.assertEqual(index.call_args.args[3], "fenix-nightly")

    def test_a_cached_mapping_still_requires_version_validation(self):
        leaf, get = self._resolving()
        with leaf, get:
            self.assertEqual(self._lookup(), ("B", "R"))
            self.assertEqual(self._lookup(self.OTHER), (None, None))

    def test_a_mismatch_does_not_cache_a_miss(self):
        leaf, get = self._resolving()
        with leaf, get:
            self.assertEqual(self._lookup(self.OTHER), (None, None))
            self.assertEqual(self._lookup(self.GOOD), ("B", "R"))

    def test_an_unknown_build_end_is_not_no_bound(self):
        r8._BUILDS[("nightly", self.BID)] = r8._Build("B", self.PUSHED)
        early = "2016197231"  # 2026-11-19 13:00, before the push: refused outright
        with mock.patch.object(r8.time, "monotonic", return_value=0) as clock, \
                mock.patch.object(r8, "_build_end", side_effect=[None, self.END]) as end:
            self.assertEqual(self._lookup(early), (None, None))
            end.assert_not_called()
            self.assertEqual(self._lookup(self.GOOD), (None, None))
            self.assertEqual(self._lookup(self.OTHER), (None, None))
            self.assertEqual(self._lookup(), ("B", "R"))
            end.assert_called_once_with("B")
            clock.return_value += r8.END_RETRY
            self.assertEqual(self._lookup(self.GOOD), ("B", "R"))
            self.assertEqual(self._lookup(self.OTHER), (None, None))

    def test_misses_are_remembered(self):
        with mock.patch.object(r8, "_resolve_build", return_value=None) as resolve:
            self.assertEqual(self._lookup(), (None, None))
            self.assertEqual(self._lookup(), (None, None))
        self.assertEqual(resolve.call_count, 1)

    def test_a_failure_never_escapes(self):
        with mock.patch.object(r8, "_resolve_build", side_effect=RuntimeError("index down")):
            self.assertEqual(self._lookup(), (None, None))
        self.load.side_effect = RuntimeError("disk full")
        r8._BUILDS[("nightly", self.BID)] = r8._Build("B", self.PUSHED)
        self.assertEqual(self._lookup(), (None, None))

    def test_no_download_makes_no_network_call(self):
        with mock.patch.object(r8, "_resolve_build") as resolve:
            self.assertEqual(self._lookup(download=False), (None, None))
        resolve.assert_not_called()
        r8._BUILDS[("nightly", self.BID)] = r8._Build("B", self.PUSHED, self.END)
        self.assertEqual(self._lookup(self.GOOD, download=False), ("B", "R"))
        self.load.assert_called_with("B", False)

    def test_version_code_hour(self):
        self.assertEqual(str(r8.version_code_hour(self.GOOD)), "2026-11-19 23:00:00+00:00")
        self.assertIsNone(r8.version_code_hour("1"))
        self.assertIsNone(r8.version_code_hour(None))


class TestDownload(unittest.TestCase):
    def test_an_interrupted_stream_is_a_miss(self):
        def stream(*args, **kwargs):
            yield b"\x1f\x8b"
            raise ProtocolError("Connection broken")

        response = SimpleNamespace(status_code=200, headers={"Content-Encoding": "gzip"},
                                   raw=SimpleNamespace(stream=stream))
        with TemporaryDirectory() as d, \
                mock.patch.object(r8.net, "get", return_value=nullcontext(response)):
            self.assertFalse(r8._download("B", Path(d) / "B.mapping.gz"))
            self.assertEqual(os.listdir(d), [])

    def test_a_trickling_download_respects_the_deadline(self):
        with mock.patch.object(r8.time, "monotonic", side_effect=[1, 6]):
            with self.assertRaises(ValueError):
                r8._copy([b"a", b"b"], BytesIO(), deadline=5)

    def test_disk_mapping_is_loaded_once_without_a_download(self):
        with TemporaryDirectory() as d, \
                mock.patch.multiple(r8, CACHE_DIR=d, _loaded=(None, None)), \
                mock.patch.object(r8, "_download") as download:
            mapping = Path(d) / "B.mapping.gz"
            mapping.write_bytes(gzip.compress(MAPPING.read_bytes()))
            retracer = r8._load("B", download=False)
            self.assertIn("GeckoEngine.kt:188", retracer.retrace(TEXT))
            self.assertIs(r8._load("B"), retracer)
            self.assertEqual(list(Path(d).iterdir()), [mapping])
            download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
