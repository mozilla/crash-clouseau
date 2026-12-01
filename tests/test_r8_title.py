# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

# A Fenix bug's TITLE carries the deobfuscated signature; `cf_crash_signature` keeps Socorro's.
#   DATABASE_URL=sqlite:// uv run python -m unittest tests.test_r8_title
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import unittest  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau import inspector, r8, spike_report  # noqa: E402

SIGNATURE = "java.lang.RuntimeException: at og4.onShutdown(R8$$SyntheticClass:5)"
DEOBFUSCATED = ("java.lang.RuntimeException: at mozilla.components.browser.engine.gecko."
                "GeckoEngine._init_$lambda$1(GeckoEngine.kt:188)")


class TestTitle(unittest.TestCase):
    def test_title_signature(self):
        raw = {"signature": SIGNATURE, "deobfuscated_signature": DEOBFUSCATED}
        self.assertEqual(r8.title_signature(SIGNATURE, raw_crash=raw), DEOBFUSCATED)
        # The crash must be the one the signature is about.
        self.assertEqual(r8.title_signature("other", raw_crash=raw), "other")
        self.assertEqual(r8.title_signature(SIGNATURE, raw_crash={"signature": SIGNATURE}),
                         SIGNATURE)

    def test_no_lookup_outside_fenix(self):
        with mock.patch.object(inspector, "get_crash_data") as get:
            self.assertEqual(r8.title_signature(SIGNATURE, uuid="u", product="Firefox"),
                             SIGNATURE)
            get.assert_not_called()

    def test_the_title_never_downloads(self):
        # A web preview has 30 s: only a mapping already cached may serve the title.
        raw = {"signature": SIGNATURE, "deobfuscated_signature": DEOBFUSCATED}
        with mock.patch.object(inspector, "get_crash_data", return_value=raw) as get:
            self.assertEqual(r8.title_signature(SIGNATURE, uuid="u", product="Fenix"),
                             DEOBFUSCATED)
        get.assert_called_once_with("u", download=False)

    def test_lookup_failure_keeps_the_signature(self):
        with mock.patch.object(inspector, "get_crash_data", side_effect=RuntimeError("x")):
            self.assertEqual(r8.title_signature(SIGNATURE, uuid="u", product="Fenix"),
                             SIGNATURE)

    def test_spike_preview(self):
        brief = {"signature": SIGNATURE, "channel": "nightly", "product": "Fenix",
                 "buildid": "20261119211919", "uuid": "u",
                 "raw_crash": {"signature": SIGNATURE, "deobfuscated_signature": DEOBFUSCATED}}
        with mock.patch.object(spike_report, "build_spike_comment", return_value=""):
            p = spike_report.build_spike_preview(brief, None, product="Firefox for Android",
                                                 component="General")
        self.assertEqual(p["title"], "Crash in [@ {}]".format(DEOBFUSCATED))
        self.assertEqual(p["cf_crash_signature"], "[@ {}]".format(SIGNATURE))


if __name__ == "__main__":
    unittest.main()
