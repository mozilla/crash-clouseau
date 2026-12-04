# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Crash-ping counts in the bug's stats sentence."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

import unittest  # noqa: E402
from contextlib import nullcontext  # noqa: E402
from datetime import date, datetime, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau import bugzilla_apply, report_bug  # noqa: E402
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

    def test_a_multi_actor_ping_missing_a_stratum_is_an_estimate(self):
        # Fully sampled rows, but a ping absent from its second stratum: not an exact count.
        sentence = report_bug.ping_sentence(dict(FULL, est=2.0, max_weight=1.0, partial=4))
        self.assertIn("put this signature at about 2 crashes", sentence)

    def test_follows_the_socorro_sentence(self):
        s = report_bug.build_stats_sentence(True, {"count": 2, "installs": 2, "pings": WEIGHTED},
                                            INFO)
        self.assertTrue(s.startswith("There are 2 crashes (from 2 installations) in 161.0 with "
                                     "buildid 20261117094512. Crash pings, "))
        self.assertIsNone(report_bug.ping_sentence(None))


class FetchPingCountsTest(unittest.TestCase):
    def setUp(self):
        self.settings = self.enterContext(mock.patch.object(
            report_bug.config, "get_crash_pings", return_value={"enabled": True}))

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

    def test_prefetch_resolves_a_missing_version(self):
        info = dict(INFO, version=None)
        with mock.patch.object(report_bug.models.UUID, "get_info",
                               return_value={"version": INFO["version"]}), \
                mock.patch.object(report_bug, "fetch_ping_counts") as fetch:
            report_bug.prefetch_ping_counts("u-1", info)
        fetch.assert_called_once_with(info, INFO["version"], timeout_s=None)

    def test_prefetch_ignores_fetch_failures(self):
        with mock.patch.object(report_bug, "fetch_ping_counts", side_effect=RuntimeError), \
                self.assertLogs(level="WARNING"):
            report_bug.prefetch_ping_counts("u-1", INFO)

    def test_prefetch_skips_db_lookup_when_pings_are_disabled(self):
        self.settings.return_value["enabled"] = False
        with mock.patch.object(report_bug.models.UUID, "get_info") as lookup:
            report_bug.prefetch_ping_counts("u-1", dict(INFO, version=None))
        lookup.assert_not_called()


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
        self.fetch.assert_called_once_with(tav._UI, tav._UI["version"], cached_only=True)
        self.assertIn("put this signature at about 17,000 crashes", preview["comment"])


class PrefetchTest(unittest.TestCase):
    def setUp(self):
        policy = {"enabled": True, "verdicts": ["actionable", "lead"], "min_confidence": 50}
        self.enterContext(mock.patch.object(bugzilla_apply.config, "get_agent_autofile",
                                            return_value=policy))
        self.enterContext(mock.patch.object(bugzilla_apply.config, "autofile_product_held",
                                            return_value=False))
        self.enterContext(mock.patch.object(bugzilla_apply.config, "autofile_product_declared",
                                            return_value=True))
        self.enterContext(mock.patch.object(bugzilla_apply.config, "autofile_channel_declared",
                                            return_value=True))
        dossier = bugzilla_apply.models.Dossier
        self.options = self.enterContext(mock.patch.object(dossier, "run_options", return_value={}))
        self.prior = self.enterContext(mock.patch.object(dossier, "already_filed",
                                                         return_value={"bug": 123}))
        self.prefetch = self.enterContext(mock.patch.object(report_bug, "prefetch_ping_counts"))
        self.lock = self.enterContext(mock.patch.object(
            bugzilla_apply, "filing_lock", return_value=nullcontext(True)))

    def _file(self, verdict="lead", confidence=70, dossier=None, **kwargs):
        return bugzilla_apply.autofile_bug(
            "u-1", INFO, {}, dossier or {}, verdict, confidence, **kwargs)

    def test_a_suppressed_abstain_skips_stmo_and_the_lock(self):
        dossier = {"corroborations": {"test_case_suppressed": True}}
        self.assertEqual(self._file("abstain", dossier=dossier)["skipped"],
                         "suppressed by test_case_suppressed")
        self.prefetch.assert_not_called()
        self.lock.assert_not_called()

    def assert_no_prefetch_for_verdict(self, verdict, confidence):
        self._file(verdict, confidence)
        self.prefetch.assert_not_called()
        self.lock.assert_called_once()

    def test_an_abstain_skips_prefetch(self):
        self.assert_no_prefetch_for_verdict("abstain", 90)

    def test_a_verdict_below_the_floor_skips_prefetch(self):
        self.assert_no_prefetch_for_verdict("lead", 40)

    def test_a_verdict_without_confidence_skips_prefetch(self):
        self.assert_no_prefetch_for_verdict("lead", None)

    def test_prefetch_runs_before_the_lock(self):
        calls = mock.Mock()
        calls.attach_mock(self.prefetch, "prefetch")
        calls.attach_mock(self.lock, "lock")
        self._file()
        self.assertEqual(calls.mock_calls, [
            mock.call.prefetch("u-1", INFO, timeout_s=None), mock.call.lock(None),
        ])

    def test_prefetch_spends_only_the_spare_lock_wait(self):
        with mock.patch.object(bugzilla_apply.time, "monotonic", side_effect=[100, 220]):
            self._file(lock_wait=600)
        self.prefetch.assert_called_once_with("u-1", INFO, timeout_s=300)
        self.lock.assert_called_once_with(480)

    def test_no_spare_wait_skips_prefetch(self):
        self._file(lock_wait=320)
        self.prefetch.assert_not_called()
        self.lock.assert_called_once_with(320)

    def test_dry_runs_do_not_read_stmo(self):
        self._file(dry_run=True)
        self.prefetch.assert_not_called()
        self.lock.assert_not_called()

    def test_file_bug_false_set_during_prefetch_is_honoured(self):
        def disable_filing(*args, **kwargs):
            self.options.return_value = {"autofile": False}

        self.prefetch.side_effect = disable_filing
        self.assertEqual(self._file()["skipped"],
                         "filing disabled for this run (triggered with file_bug: false)")
        self.lock.assert_called_once()
        self.prior.assert_not_called()


if __name__ == "__main__":
    unittest.main()
