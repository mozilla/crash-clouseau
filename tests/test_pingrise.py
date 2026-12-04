# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Crash-ping rises within a channel."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import unittest  # noqa: E402
from datetime import date, datetime, timedelta, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from tests.test_spike_escalation import _FakeEscalation  # noqa: E402

from crashclouseau import (  # noqa: E402
    config, crashpings, db, html, models, pingrise, spike_report, spikes,
)
from crashclouseau.agent import spike_agent, spike_escalation as se  # noqa: E402

TODAY = date(2026, 12, 4)
FIRE = {"signature": "NvGlEglGetFunctions", "clients": 334, "from_clients": 2, "est": 2900,
        "from_est": 60, "per_million": 2560.36, "from_per_million": 3.26, "ratio": 786.12,
        "z": 15.2}


RISE = date(2026, 11, 30)
LANDED = date(2026, 12, 2)
MAJORS = {"nightly": (162, 163), "beta": (161, 162), "release": (160, 161)}
MERGE = date(2026, 11, 26)


def _major(channel, day):
    old, new = MAJORS[channel]
    return new if day >= MERGE else old


def _site_day(day, signatures=None):
    """Five steady clients a day; ``a`` goes from one client a day to 20 from ``RISE``."""
    out = {}
    for channel in MAJORS:
        pairs = {("steady", "c{}".format(i)): [1, 1.0] for i in range(5)}
        if day >= RISE:
            pairs.update({("a", "r{}-{}".format(i, day)): [1, 1.0] for i in range(20)})
        else:
            pairs[("a", "b-{}".format(day))] = [1, 1.0]
        if signatures is not None:
            pairs = {k: v for k, v in pairs.items() if k[0] in signatures}
        out[channel] = {"major": _major(channel, day), "pairs": pairs}
    return out


class _Store:
    """``models.PingDaily`` in memory."""

    def __init__(self):
        self.rows = {}

    def days(self, channel, start, end):
        return {d: dict(r) for (c, d), r in self.rows.items() if c == channel and start <= d <= end}

    def record(self, rows, before=None):
        for key in [k for k in self.rows if before is not None and k[1] < before]:
            del self.rows[key]
        for key, row in rows.items():
            dau = self.rows.get(key, {}).get("dau")
            self.rows[key] = {"major": row["major"], "signatures": row["signatures"], "dau": dau}
        return True

    def record_dau(self, dau, landed):
        out = {}
        for (channel, day), row in self.rows.items():
            if day in landed and row["dau"] is None:
                total = sum(v for k, v in dau.items() if k[:2] == (channel, day))
                row["dau"] = dau.get((channel, day, row["major"]), 0.0)
                row["dau_share"] = row["dau"] / total if total else 0.0
                out[(channel, day)] = (row["dau"], row["dau_share"])
        return out


STRAGGLERS = {}


def _dau(days):
    """1000 users a day on the ingested major; ``STRAGGLERS`` days have 9000 on the next one."""
    out = {}
    for d in days:
        if d > LANDED:
            continue
        for c in MAJORS:
            out[(c, d, _major(c, d))] = 1000.0
            if (c, d) in STRAGGLERS:
                out[(c, d, _major(c, d) + 1)] = 9000.0
    return out


class _ScanTest(unittest.TestCase):
    site_data = staticmethod(_site_day)

    def setUp(self):
        for cache in (pingrise._SCANS, pingrise._PAIRS, pingrise._SIGNATURE_PAIRS):
            cache.clear()
            self.addCleanup(cache.clear)
        self.store = _Store()
        for name in ("days", "record", "record_dau"):
            self.enterContext(mock.patch.object(models.PingDaily, name,
                                                side_effect=getattr(self.store, name)))
        self.site = self.enterContext(mock.patch.object(crashpings, "site_pairs",
                                                        side_effect=self.site_data))
        self.dau = self.enterContext(mock.patch.object(crashpings, "daily_dau",
                                                       side_effect=_dau))
        self.enterContext(mock.patch.object(pingrise, "_MAX_DOWNLOADS", 100))
        self.enterContext(mock.patch.dict(STRAGGLERS, clear=True))


class TestScan(_ScanTest):
    def setUp(self):
        super().setUp()
        self.cfg = config.get_ping_rise()

    def test_the_window_ends_on_the_newest_day_with_dau(self):
        out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual((out["window_start"], out["window_end"], out["days"]),
                         (date(2026, 11, 30), LANDED, 3))
        self.assertEqual((out["baseline_start"], out["baseline_end"], out["baseline_days"]),
                         (date(2026, 11, 16), date(2026, 11, 29), 14))
        self.assertEqual((out["major"], out["majors"]), (163, [162, 163]))
        fire, = out["fires"]
        self.assertEqual((fire["signature"], fire["clients"], fire["ratio"]), ("a", 60, 20.0))

    def _full_downloads(self):
        return [c for c in self.site.call_args_list if c.kwargs.get("signatures") is None]

    def test_each_day_is_downloaded_and_its_dau_read_once(self):
        pingrise._scan("nightly", TODAY, self.cfg)
        downloads = len(self._full_downloads())
        self.assertEqual(downloads, 21)
        first, = self.dau.call_args_list
        self.assertEqual(len(first.args[0]), 21)
        for channel in ("beta", "release", "nightly"):
            pingrise._scan(channel, TODAY, self.cfg)
        self.assertEqual(len(self._full_downloads()), downloads)
        # Every channel's DAU came from the first read; only the unlanded day is asked again.
        self.assertEqual([c.args[0] for c in self.dau.call_args_list[1:]],
                         [[date(2026, 12, 3)]] * 3)

    def test_a_restart_downloads_only_the_recent_days_again(self):
        pingrise._scan("nightly", TODAY, self.cfg)
        pingrise._PAIRS.clear()
        self.site.reset_mock()
        pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual(sorted(c.args[0] for c in self._full_downloads()),
                         [date(2026, 11, 30), date(2026, 12, 1), LANDED])

    def test_downloads_are_capped_per_scan(self):
        with mock.patch.object(pingrise, "_MAX_DOWNLOADS", 8):
            self.assertIsNone(pingrise._scan("nightly", TODAY, self.cfg))
            self.assertEqual(self.site.call_count, 8)
            pingrise._scan("nightly", TODAY, self.cfg)
            out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual(len(self._full_downloads()), 21)
        self.assertEqual(out["baseline_days"], 14)

    def test_a_landed_day_without_the_major_counts_no_day(self):
        self.dau.side_effect = lambda days: {
            k: v for k, v in _dau(days).items() if k[:2] != ("nightly", date(2026, 11, 20))}
        out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual(self.store.rows[("nightly", date(2026, 11, 20))]["dau"], 0.0)
        self.assertEqual(out["baseline_days"], 13)

    def test_straggler_days_are_left_out(self):
        STRAGGLERS.update({("nightly", date(2026, 11, 20)): True,
                           ("nightly", date(2026, 11, 21)): True})
        out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual(self.store.rows[("nightly", date(2026, 11, 20))]["dau_share"], 0.1)
        self.assertEqual(out["baseline_days"], 12)
        self.assertEqual(pingrise._scan("beta", TODAY, self.cfg)["baseline_days"], 14)

    def test_recent_straggler_days_skip_the_scan(self):
        STRAGGLERS.update({("nightly", date(2026, 12, 1)): True,
                           ("nightly", LANDED): True})
        # The window may end two days before the newest landed day, not three.
        self.assertEqual(pingrise._scan("nightly", TODAY, self.cfg)["window_end"],
                         date(2026, 11, 30))
        pingrise._PAIRS.clear()
        self.store.rows.clear()
        STRAGGLERS[("nightly", date(2026, 11, 30))] = True
        out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual(out["fires"], [])
        self.assertIn("ingested nightly major has under 50% of its DAU", out["skipped"])

    def test_release_keeps_to_the_current_major(self):
        out = pingrise._scan("release", TODAY, self.cfg)
        self.assertEqual((out["baseline_start"], out["baseline_end"]),
                         (MERGE, date(2026, 11, 29)))
        self.assertEqual(out["majors"], [161])

    def test_release_needs_enough_baseline_days_in_the_major(self):
        with mock.patch.object(pingrise, "_DAU_LAG_DAYS", 4), \
                mock.patch(__name__ + ".MERGE", date(2026, 11, 28)):
            out = pingrise._scan("release", TODAY, self.cfg)
        self.assertIn("fewer than 4 usable baseline days on 161", out["skipped"])
        self.assertEqual(out["fires"], [])

    def test_the_baseline_minimum_counts_usable_days(self):
        """Four calendar days of 161 before the window, but its rollout day is a straggler."""
        STRAGGLERS[("release", MERGE)] = True
        out = pingrise._scan("release", TODAY, self.cfg)
        self.assertIn("fewer than 4 usable baseline days on 161", out["skipped"])

    def test_the_baseline_is_re_scored_one_cluster_per_client(self):
        """One client produces fourteen daily clusters and one period cluster."""
        def site(day, signatures=None):
            out = _site_day(day, signatures)
            if day < RISE:
                for data in out.values():
                    data["pairs"].pop(("a", "b-{}".format(day)), None)
                    if signatures is None or "a" in signatures:
                        data["pairs"][("a", "L")] = [3, 3.0]
            return out

        self.site.side_effect = site
        with mock.patch.object(crashpings, "score", wraps=crashpings.score) as score:
            out = pingrise._scan("nightly", TODAY, self.cfg)
        screened, exact = (c.args[0]["signatures"]["a"] for c in score.call_args_list)
        self.assertEqual((screened["var"], exact["var"]), (14 * 9.0, 42.0 ** 2))
        self.assertEqual((screened["clients"], exact["clients"]), (14, 1))
        self.assertEqual(out["fires"], [])

    def test_a_steady_signature_does_not_rise_from_zero_beside_a_candidate(self):
        """``a`` passes the screen; ``many`` (40 clients a day throughout) is not re-read."""
        def site(day, signatures=None):
            out = _site_day(day, signatures)
            for data in out.values():
                if signatures is None or "many" in signatures:
                    data["pairs"].update({("many", "m{}-{}".format(i, day)): [1, 1.0]
                                          for i in range(40)})
            return out

        self.site.side_effect = site
        out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual([f["signature"] for f in out["fires"]], ["a"])

    def test_a_day_the_site_failed_is_tried_again(self):
        self.site.side_effect = lambda day, signatures=None: (
            None if day == date(2026, 11, 20) else _site_day(day, signatures))
        out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual((out["baseline_days"], out["complete"]), (13, False))
        self.site.side_effect = _site_day
        with mock.patch(__name__ + ".LANDED", date(2026, 12, 3)):
            out = pingrise._scan("nightly", TODAY, self.cfg)
        self.assertEqual((out["baseline_days"], out["complete"]), (14, True))

    def test_a_failed_write_is_not_scored(self):
        with mock.patch.object(models.PingDaily, "record", return_value=False):
            self.assertIsNone(pingrise._scan("nightly", TODAY, self.cfg))

    def test_unreadable_sources_are_none(self):
        self.dau.side_effect = lambda days: None
        self.assertIsNone(pingrise._scan("beta", TODAY, self.cfg))
        self.site.side_effect = lambda day: None
        self.store.rows.clear()
        self.assertIsNone(pingrise._scan("beta", TODAY, self.cfg))

    def test_a_result_is_kept_until_an_hour_later(self):
        clock = self.enterContext(mock.patch.object(pingrise.time, "monotonic",
                                                    return_value=1000.0))
        with mock.patch.object(pingrise, "_scan", return_value={"complete": False}) as run:
            first = pingrise.scan("nightly", TODAY, self.cfg)
            self.assertIs(pingrise.scan("nightly", TODAY, self.cfg), first)
            run.return_value = None
            clock.return_value = 1000.0 + pingrise._RETRY_S
            self.assertIs(pingrise.scan("nightly", TODAY, self.cfg), first)
            run.return_value = {"complete": True}
            clock.return_value += pingrise._RETRY_S
            final = pingrise.scan("nightly", TODAY, self.cfg)
            clock.return_value = 1e12
            self.assertIs(pingrise.scan("nightly", TODAY, self.cfg), final)
        self.assertEqual(run.call_count, 3)


def _step_site(day, signatures=None):
    """Release 160 -> 161 on ``MERGE``: ``v`` goes from one client a day to 20, and ``loop``
    from one client a day to one client with 30 pings a day."""
    if day >= MERGE:
        pairs = {("v", "v{}-{}".format(i, day)): [1, 1.0] for i in range(20)}
        pairs[("loop", "L")] = [30, 30.0]
    else:
        pairs = {("v", "b-{}".format(day)): [1, 1.0], ("loop", "l-{}".format(day)): [1, 1.0]}
    pairs[("steady", "s-{}".format(day))] = [5, 5.0]
    if signatures is not None:
        pairs = {k: v for k, v in pairs.items() if k[0] in signatures}
    return {"release": {"major": _major("release", day), "pairs": pairs}}


class TestVersionStep(_ScanTest):
    site_data = staticmethod(_step_site)
    PCFG = {"z_min": 2.0, "ratio": 2.0, "min_clients": 5, "min_units": 3}

    def _step(self):
        return pingrise.version_step("release", 161, 160, MERGE, date(2026, 11, 12), TODAY,
                                     self.PCFG)

    def test_a_looping_client_passes_the_screen_but_not_the_exact_count(self):
        with mock.patch.object(crashpings, "score", wraps=crashpings.score) as score:
            step = self._step()
        screened, exact = (c.args[1]["signatures"] for c in score.call_args_list)
        self.assertEqual((screened["loop"]["clients"], exact["loop"]["clients"]), (7, 1))
        self.assertEqual(sorted(exact), ["loop", "v"])
        self.assertEqual([f["signature"] for f in step["fires"]], ["v"])
        fire = step["fires"][0]
        self.assertEqual((fire["clients"], fire["ratio"]), (140, 20.0))
        self.assertEqual((step["days"], step["first_day"], step["last_day"]),
                         (7, "2026-11-26", "2026-12-02"))
        self.assertEqual((step["from_days"], step["from_first_day"], step["from_last_day"]),
                         (14, "2026-11-12", "2026-11-25"))

    def test_exact_scoring_reuses_full_and_candidate_downloads(self):
        self._step()
        # Recent days are still in the full-ping cache.
        downloads = sorted(c.args[0] for c in self.site.call_args_list if c.kwargs.get("signatures"))
        self.assertEqual(downloads,
                         [date(2026, 11, 12) + timedelta(days=i) for i in range(15)])
        self.site.reset_mock()
        self._step()
        self.site.assert_not_called()

    def test_a_looping_client_of_the_previous_major_widens_its_spread(self):
        """The previous major's ``v`` is one client crashing three times a day."""
        def site(day, signatures=None):
            out = _step_site(day, signatures)
            pairs = out["release"]["pairs"]
            if day < MERGE and pairs.pop(("v", "b-{}".format(day)), None):
                pairs[("v", "B")] = [3, 3.0]
            return out

        self.site.side_effect = site
        cfg = dict(self.PCFG, z_min=6.0)
        with mock.patch.object(crashpings, "score", wraps=crashpings.score) as score:
            step = pingrise.version_step("release", 161, 160, MERGE, date(2026, 11, 12), TODAY,
                                         cfg)
        screened, exact = (c.args[0]["signatures"]["v"] for c in score.call_args_list)
        self.assertEqual((screened["var"], exact["var"]), (14 * 9.0, 42.0 ** 2))
        self.assertEqual(step["fires"], [])

    def test_a_step_is_complete_once_every_day_has_pings_and_dau(self):
        self.assertFalse(self._step()["complete"])
        with mock.patch(__name__ + ".LANDED", date(2026, 12, 3)):
            self.assertTrue(self._step()["complete"])

    def test_a_rollout_day_under_the_dau_share_is_left_out(self):
        STRAGGLERS[("release", MERGE)] = True
        step = self._step()
        self.assertEqual((step["days"], step["first_day"]), (6, "2026-11-27"))

    def test_unreadable_pings_are_none(self):
        self._step()
        pingrise._SIGNATURE_PAIRS.clear()
        self.site.side_effect = lambda day, signatures=None: None
        self.assertIsNone(self._step())
        self.store.rows.clear()
        self.assertIsNone(self._step())

    def test_old_days_are_pruned(self):
        self.store.rows[("release", date(2026, 9, 1))] = _day_row(158, 1.0)
        self._step()
        self.assertNotIn(("release", date(2026, 9, 1)), self.store.rows)


def _day_row(major, dau, **signatures):
    return {"major": major, "dau": dau, "signatures": signatures}


def _is_postgres():
    try:
        return db.engine.dialect.name == "postgresql"
    except Exception:
        return False


@unittest.skipUnless(_is_postgres(), "the upsert needs a disposable Postgres")
class TestPingDailyRows(unittest.TestCase):
    CHANNEL = "test-pings"

    def setUp(self):
        models.create()
        self._clean()
        self.addCleanup(self._clean)

    def _clean(self):
        db.session.rollback()
        db.session.query(models.PingDaily).filter(
            models.PingDaily.channel.like(self.CHANNEL + "%")).delete(synchronize_session=False)
        db.session.commit()

    def test_days_round_trip_upsert_and_dau(self):
        day, other = date(2026, 11, 20), self.CHANNEL + "-2"
        self.assertTrue(models.PingDaily.record({
            (self.CHANNEL, day): _day_row(163, None, a=[1, 1, 2.0, 4.0]),
            (self.CHANNEL, day + timedelta(days=1)): _day_row(163, None),
            (other, day): _day_row(162, None)}))
        done = models.PingDaily.record_dau(
            {(self.CHANNEL, day, 163): 100.0, (self.CHANNEL, day, 164): 300.0,
             (other, day, 161): 7.0}, {day})
        self.assertEqual(done, {(self.CHANNEL, day): (100.0, 0.25), (other, day): (0.0, 0.0)})
        # A new download keeps the DAU, and recorded DAU is not overwritten.
        self.assertTrue(models.PingDaily.record({
            (self.CHANNEL, day): _day_row(163, None, a=[3, 2, 6.0, 14.0])}))
        self.assertEqual(models.PingDaily.record_dau({(self.CHANNEL, day, 163): 5.0}, {day}), {})
        self.assertEqual(models.PingDaily.days(self.CHANNEL, day, day + timedelta(days=5)), {
            day: dict(_day_row(163, 100.0, a=[3, 2, 6.0, 14.0]), dau_share=0.25),
            day + timedelta(days=1): dict(_day_row(163, None), dau_share=None)})
        self.assertEqual(models.PingDaily.days(self.CHANNEL, day + timedelta(days=2),
                                               day + timedelta(days=5)), {})
        self.assertTrue(models.PingDaily.record({}, before=day + timedelta(days=1)))
        self.assertEqual(sorted(models.PingDaily.days(self.CHANNEL, day, day + timedelta(days=5))),
                         [day + timedelta(days=1)])


class TestSumDays(unittest.TestCase):
    def test_days_without_dau_are_left_out(self):
        out = crashpings.sum_days({date(2026, 11, 1): _day_row(1, None, a=[9, 9, 9.0, 9.0]),
                                   date(2026, 11, 2): _day_row(1, 50.0, a=[3, 1, 3.0, 9.0])})
        self.assertEqual((out["days"], out["dau_days"], out["signatures"]["a"]["units"]),
                         (1, 50.0, 3))
        self.assertIsNone(crashpings.sum_days({date(2026, 11, 1): _day_row(1, None)}))


class TestLarge(unittest.TestCase):
    BARS = {"z_min": 8.0, "ratio": 4.0, "min_clients": 200}

    def test_bars(self):
        self.assertTrue(pingrise.is_large(FIRE, self.BARS))
        self.assertFalse(pingrise.is_large(dict(FIRE, clients=199), self.BARS))
        self.assertFalse(pingrise.is_large(dict(FIRE, ratio=3.9), self.BARS))
        self.assertFalse(pingrise.is_large(dict(FIRE, z=7.9), self.BARS))
        self.assertTrue(pingrise.is_large(dict(FIRE, ratio=None), self.BARS))
        self.assertFalse(pingrise.is_large(FIRE, None))


class TestSampleReport(unittest.TestCase):
    HIT = {"uuid": "u1", "build_id": "20261202093000", "date": "2026-12-02T10:00:00+00:00",
           "version": "163.0a1"}

    def test_a_recent_report_is_preferred(self):
        with mock.patch.object(spikes, "_search", return_value={"hits": [self.HIT]}) as search:
            report = pingrise.sample_report("Firefox", "nightly", ["s"], date(2026, 12, 1),
                                            older_since=date(2026, 6, 4))
        self.assertEqual(report, {"uuid": "u1", "buildid": "20261202093000",
                                  "date": "2026-12-02", "version": "163.0a1", "recent": True})
        params = search.call_args.args[0]
        self.assertEqual((params["date"], params["signature"], params["_sort"]),
                         (">=2026-12-01", ["=s"], "-date"))
        self.assertNotIn("major_version", params)

    def test_an_older_report_is_flagged(self):
        with mock.patch.object(spikes, "_search",
                               side_effect=[{"hits": []}, {"hits": [self.HIT]}]) as search:
            report = pingrise.sample_report("Firefox", "release", ["s"], date(2026, 12, 1),
                                            older_since=date(2026, 6, 4), major=161)
        self.assertFalse(report["recent"])
        first, second = (c.args[0] for c in search.call_args_list)
        self.assertEqual(first["major_version"], "161")
        self.assertEqual(second["date"], [">=2026-06-04", "<2026-12-01"])
        self.assertNotIn("major_version", second)

    def test_without_older_since_only_recent_reports_count(self):
        with mock.patch.object(spikes, "_search", return_value={"hits": []}) as search:
            self.assertIsNone(pingrise.sample_report("Firefox", "beta", ["s"],
                                                     date(2026, 12, 1)))
        search.assert_called_once()

    def test_a_failed_read_is_none(self):
        with mock.patch.object(spikes, "_search", side_effect=RuntimeError("503")):
            self.assertIsNone(pingrise.sample_report("Firefox", "beta", ["s"],
                                                     date(2026, 12, 1), date(2026, 6, 1)))


def _result(channel="beta", fires=None):
    cfg = config.get_ping_rise()
    return {"channel": channel, "major": 162, "majors": [161, 162], "same_major": False,
            "fires": [dict(FIRE, large=True)] if fires is None else fires,
            "window_start": date(2026, 12, 1), "window_end": date(2026, 12, 3), "days": 3,
            "baseline_start": date(2026, 11, 17), "baseline_end": date(2026, 11, 30),
            "baseline_days": 14, "bars": cfg["bars"][channel],
            "large_bars": cfg["large"][channel]}


RECENT = {"uuid": "u-new", "buildid": "20261201000000", "date": "2026-12-02",
          "version": "162.0b3", "recent": True}
OLDER = {"uuid": "u-old", "buildid": "20260901000000", "date": "2026-09-03",
         "version": "157.0b9", "recent": False}


class TestText(unittest.TestCase):
    def test_the_sentence(self):
        spike = pingrise.spike_facts("Firefox", _result(), dict(FIRE, large=True), OLDER)
        self.assertEqual((spike["kind"], spike["baseline_days"], spike["window_days"]),
                         ("ping_rise", 14, 3))
        self.assertEqual(spikes.describe(spike, "beta"), (
            "Crash pings, which Firefox sends whether or not a crash report is submitted, show "
            "2560.36 crash pings of this signature per million daily users on Firefox Beta from "
            "2026-12-01 to 2026-12-03 against 3.26 over the 14 days before: 786.12x (z = 15.2; "
            "sampled from 334 clients). The beta major sampled changed over these dates (161, "
            "162). No crash report of it reached crash-stats since 2026-12-01; the report "
            "analysed is older (2026-09-03, version 157.0b9), so its build does not mark when "
            "the rise began."))

    def test_a_rise_from_zero_and_a_recent_report(self):
        result = dict(_result("release"), majors=[161], same_major=True, major=161)
        spike = pingrise.spike_facts("Firefox", result, dict(FIRE, ratio=None), RECENT)
        text = spikes.describe(spike, "release")
        self.assertIn("on Firefox Release 161 from", text)
        self.assertIn("over the 14 days before, when it was almost absent (z = 15.2;", text)
        self.assertTrue(text.endswith("The crash report analysed is from 2026-12-02, "
                                      "version 162.0b3."))
        self.assertNotIn("major sampled changed", text)

    def test_the_bug_paragraph_and_the_dashboard(self):
        spike = pingrise.spike_facts("Firefox", _result(), FIRE, RECENT)
        paragraph = spike_report.spike_paragraph({"spike": spike, "channel": "beta"})
        self.assertTrue(paragraph.startswith(
            "**Filed because this signature's crash pings rose.** Crash pings"))
        self.assertEqual(html._spike_numbers(spike),
                         "pings 2560.36/M DAU vs 3.26 · 786.12x · 334 clients · z 15.2")

    def test_the_prompt_says_an_older_report_predates_the_rise(self):
        spike = pingrise.spike_facts("Firefox", _result(), FIRE, OLDER)
        brief = {"signature": FIRE["signature"], "product": "Firefox", "channel": "beta",
                 "buildid": OLDER["buildid"], "spike": spike,
                 "spike_sentence": spikes.describe(spike, "beta")}
        prompt = spike_agent._user_prompt(brief)
        self.assertIn("Representative report's build: 20260901000000 (crash pings rose from "
                      "2026-12-01 to 2026-12-03)", prompt)
        self.assertIn("a CRASH-PING RISE compares", prompt)
        self.assertIn("The representative report PREDATES the rise (2026-09-03)", prompt)
        self.assertIn("No pushlog window is given.", prompt)

    def test_the_population_table_uses_the_rise_dates(self):
        spike = pingrise.spike_facts("Firefox", _result(), FIRE, RECENT)
        esc = _FakeEscalation(id=1, signature=FIRE["signature"], product="Firefox",
                              channel="beta", build_day=date(2026, 12, 3), kind="ping_rise",
                              payload={"spike": spike, "siblings": [FIRE["signature"]]},
                              created=datetime(2026, 12, 4, 9, tzinfo=timezone.utc))
        (label, during), (before_label, before), _end = se._spike_scopes(esc, FIRE["signature"])
        self.assertEqual(during["date"], [">=2026-12-01", "<2026-12-04"])
        self.assertEqual(before["date"], [">=2026-11-17", "<2026-12-01"])
        self.assertEqual(before_label, "The 14 days before")


class TestSweep(unittest.TestCase):
    def setUp(self):
        self.created = []

        def create(signature, product, channel, build_day, buildid=None, uuid=None,
                   kind="build_day", payload=None, commit=True):
            row = _FakeEscalation(id=len(self.created) + 1, signature=signature,
                                  product=product, channel=channel, build_day=build_day,
                                  buildid=buildid, uuid=uuid, kind=kind, payload=payload or {})
            self.created.append(row)
            return row

        for patch in [
            mock.patch.object(pingrise, "scan", return_value=_result()),
            mock.patch.object(pingrise, "sample_report", return_value=dict(RECENT)),
            mock.patch.object(models.SpikeEscalation, "waiting_for", return_value=None),
            mock.patch.object(models.SpikeEscalation, "latest_for_signature", return_value=None),
            mock.patch.object(models.SpikeEscalation, "count_since", return_value=0),
            mock.patch.object(models.SpikeEscalation, "create", side_effect=create),
            mock.patch.object(se, "classic_runs", return_value=[]),
        ]:
            self.enterContext(patch)
        self.escalate = self.enterContext(mock.patch.object(se, "_escalate", return_value=True))
        self.cfg = config.get_agent_spike_escalation()

    def _sweep(self, channel="beta", room=2):
        return se._sweep_ping_rises("Firefox", channel, self.cfg, room)

    def test_a_rise_with_a_recent_report_is_escalated(self):
        self.assertEqual(self._sweep(), 1)
        args, kw = self.escalate.call_args
        signature, _siblings, product, channel, day, picked, spike, payload = args[:8]
        self.assertEqual((signature, product, channel, day, picked),
                         (FIRE["signature"], "Firefox", "beta", date(2026, 12, 3),
                          RECENT["buildid"]))
        self.assertEqual((spike["kind"], spike["source"], spike["report"]["recent"]),
                         ("ping_rise", "pings", True))
        self.assertEqual(kw["fallback_uuid"], "u-new")
        self.assertIn("The crash report analysed is from 2026-12-02", payload["spike_sentence"])
        _, kw = pingrise.sample_report.call_args
        self.assertEqual(kw["older_since"], date(2026, 12, 1) - timedelta(days=config.get_ping_rise()["older_report_days"]))
        self.assertIsNone(kw["major"])

    def test_a_small_rise_does_not_look_for_an_older_report(self):
        pingrise.scan.return_value = _result(fires=[dict(FIRE, large=False)])
        self._sweep()
        self.assertIsNone(pingrise.sample_report.call_args.kwargs["older_since"])

    def test_release_samples_its_own_major(self):
        pingrise.scan.return_value = dict(_result("release"), same_major=True, major=161)
        self._sweep("release")
        self.assertEqual(pingrise.sample_report.call_args.kwargs["major"], 161)

    def test_an_older_report_skips_the_build_triage_check(self):
        pingrise.sample_report.return_value = dict(OLDER)
        se.classic_runs.return_value = [{"status": "done", "filed_bug": {"bug": 1}}]
        self.assertEqual(self._sweep(), 1)
        self.assertEqual(self.escalate.call_args.args[5], OLDER["buildid"])
        self.assertEqual(self.escalate.call_args.args[6]["report"], OLDER)

    def test_a_recent_report_already_filed_by_triage_is_recorded(self):
        se.classic_runs.return_value = [{"status": "done", "uuid": "u-new",
                                         "filed_bug": {"bug": 2101000}}]
        self.assertEqual(self._sweep(), 0)
        self.escalate.assert_not_called()
        self.assertIn("ordinary triage filed bug 2101000", self.created[0].payload["skipped"])

    def test_no_report_records_a_placeholder_once(self):
        pingrise.sample_report.return_value = None
        pingrise.scan.return_value = _result(fires=[dict(FIRE, large=False)])
        self.assertEqual(self._sweep(), 0)
        row, = self.created
        self.assertTrue(row.awaiting_report)
        self.assertEqual((row.kind, row.build_day), ("ping_rise", date(2026, 12, 3)))
        self.assertIn("below the bars for an older report", row.payload["skipped"])
        models.SpikeEscalation.waiting_for.return_value = row
        self.assertEqual(self._sweep(), 0)
        self.assertEqual(len(self.created), 1)

    def test_a_waiting_rise_keeps_its_day_when_a_report_arrives(self):
        models.SpikeEscalation.waiting_for.return_value = _FakeEscalation(
            id=9, build_day=date(2026, 11, 30), payload={"awaiting_report": True})
        self.assertEqual(self._sweep(), 1)
        self.assertEqual(self.escalate.call_args.args[4], date(2026, 11, 30))

    def test_a_recent_escalation_of_the_signature_wins(self):
        models.SpikeEscalation.latest_for_signature.return_value = _FakeEscalation(id=8)
        self.assertEqual(self._sweep(), 0)
        pingrise.sample_report.assert_not_called()

    def test_record_only_prefixes_are_not_investigated(self):
        pingrise.scan.return_value = _result(fires=[dict(FIRE, signature="OOM | small")])
        self.assertEqual(self._sweep(), 0)
        pingrise.sample_report.assert_not_called()
        self.assertIn("record_only_prefixes", self.created[0].payload["skipped"])

    def test_pings_use_only_half_the_daily_budget(self):
        models.SpikeEscalation.count_since.return_value = self.cfg["breaker_runs_per_day"] // 2
        self.assertEqual(self._sweep(), 0)
        self.escalate.assert_not_called()

    def test_channels_and_switches(self):
        with mock.patch.object(config, "get_ping_rise",
                               return_value=dict(config.get_ping_rise(), enabled=False)):
            self.assertEqual(self._sweep(), 0)
        self.assertEqual(se._sweep_ping_rises("Fenix", "beta", self.cfg, 2), 0)
        self.assertEqual(self._sweep(room=0), 0)
        pingrise.scan.assert_not_called()

    def test_a_sweep_failure_is_contained(self):
        pingrise.scan.side_effect = RuntimeError("boom")
        self.assertEqual(self._sweep(), 0)


class TestFixedCutoff(unittest.TestCase):
    def _escalate(self, report, resolved):
        spike = pingrise.spike_facts("Firefox", _result(), FIRE, report)
        fixed = {"id": 5, "kind": "fixed", "resolved": resolved}
        with mock.patch.object(se, "_fixed_before_spending", return_value=fixed) as check, \
                mock.patch.object(models.SpikeEscalation, "create") as create:
            self.assertFalse(se._escalate(
                "sig", ["sig"], "Firefox", "beta", date(2026, 12, 3), report["buildid"],
                spike, {"spike": spike}, [], config.get_agent_spike_escalation(), 5))
        return check.call_args.args[3], create.call_args.kwargs["payload"]["filing"]["skipped"]

    def test_the_rise_day_is_the_cutoff(self):
        cutoff, reason = self._escalate(OLDER, date(2026, 12, 2))
        self.assertEqual(cutoff, "20261201000000")
        self.assertIn("after the rise began on 2026-12-01", reason)

    def test_with_a_recent_report_the_build_is_the_cutoff(self):
        cutoff, reason = self._escalate(RECENT, date(2026, 12, 3))
        self.assertEqual(cutoff, RECENT["buildid"])
        self.assertIn("after build {} was produced".format(cutoff), reason)


if __name__ == "__main__":
    unittest.main()
