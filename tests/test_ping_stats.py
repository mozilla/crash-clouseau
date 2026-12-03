# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Crash-ping counts in the bug's stats sentence."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

import unittest  # noqa: E402
from datetime import date, datetime, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau import report_bug  # noqa: E402
from tests import test_actionable_verdict as tav  # noqa: E402

INFO = {"signature": "mtx_do_lock", "channel": "release", "product": "Firefox",
        "version": "161.0", "buildid": "20261117094512"}
WEIGHTED = {"sampled": 406, "est": 16825.4, "clients": 389, "first_day": "2026-11-26",
            "last_day": "2026-12-01", "max_weight": 61.2, "channel": "release", "major": 161,
            "buildid": "20261117094512"}
FULL = {"sampled": 37, "est": 37.0, "clients": 10, "first_day": "2026-11-26",
        "last_day": "2026-12-01", "max_weight": 1.0, "channel": "nightly", "major": 163,
        "buildid": "20261117094512"}


class PingSentenceTest(unittest.TestCase):
    def test_sampled_counts_are_estimates(self):
        self.assertEqual(
            report_bug.ping_sentence(WEIGHTED),
            "Crash pings, which Firefox sends whether or not the crash report is submitted, put "
            "this signature at about 17,000 crashes on release 161 builds from buildid "
            "20261117094512 between 2026-11-26 and 2026-12-01 (estimated from a sample of 406 "
            "pings from 389 clients).")

    def test_complete_counts_are_exact(self):
        self.assertEqual(
            report_bug.ping_sentence(dict(FULL, last_day="2026-11-26")),
            "Crash pings, which Firefox sends whether or not the crash report is submitted, count "
            "37 crashes of this signature from 10 clients on nightly 163 builds from buildid "
            "20261117094512 on 2026-11-26.")

    def test_any_extrapolation_is_an_estimate(self):
        self.assertIn("about 38 crashes", report_bug.ping_sentence(
            dict(FULL, est=38.48, max_weight=1.04)))

    def test_follows_the_socorro_sentence(self):
        s = report_bug.build_stats_sentence(True, {"count": 2, "installs": 2, "pings": WEIGHTED},
                                            INFO)
        self.assertTrue(s.startswith("There are 2 crashes (from 2 installations) in 161.0 with "
                                     "buildid 20261117094512. Crash pings, "))
        self.assertIsNone(report_bug.ping_sentence(None))


class FetchPingCountsTest(unittest.TestCase):
    def test_window_starts_at_the_build_and_spans_at_most_30_days(self):
        now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
        counts = {k: WEIGHTED[k] for k in ("sampled", "est", "clients", "first_day", "last_day",
                                           "max_weight")}
        with mock.patch.object(report_bug, "datetime", wraps=datetime) as dt, \
                mock.patch.object(report_bug.crashpings, "signature_counts",
                                  return_value=counts) as sc:
            dt.now.return_value = now
            out = report_bug.fetch_ping_counts(INFO, "161.0")
            report_bug.fetch_ping_counts(dict(INFO, buildid="20260901000000"), "161.0")
        self.assertEqual(sc.call_args_list[0].args, ("mtx_do_lock", "release", 161,
                                                     "20261117094512", date(2026, 11, 17),
                                                     date(2026, 12, 3)))
        self.assertEqual(sc.call_args_list[1].args[4], date(2026, 11, 3))
        self.assertEqual((out["channel"], out["major"], out["buildid"]),
                         ("release", 161, "20261117094512"))

    def test_other_products_are_not_read(self):
        with mock.patch.object(report_bug.crashpings, "signature_counts") as sc:
            self.assertIsNone(report_bug.fetch_ping_counts(dict(INFO, product="Fenix"), "161.0"))
            self.assertIsNone(report_bug.fetch_ping_counts(INFO, None))
        sc.assert_not_called()



class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.fetch = self.enterContext(mock.patch.object(report_bug, "fetch_ping_counts",
                                                         return_value=WEIGHTED))

    def test_preview_skips_pings_by_default(self):
        preview = tav._build_preview(tav._preview_dossier())
        self.fetch.assert_not_called()
        self.assertNotIn("Crash pings", preview["comment"])

    def test_filing_preview_only_reads_cached_pings(self):
        preview = tav._build_preview(tav._preview_dossier(), pings=True)
        self.fetch.assert_called_once_with(tav._UI, tav._UI["version"])
        self.assertIn("put this signature at about 17,000 crashes", preview["comment"])


if __name__ == "__main__":
    unittest.main()
