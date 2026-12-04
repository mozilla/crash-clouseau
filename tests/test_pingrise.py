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


def _rates(first, last, days, sigs=None):
    return {"days": days, "first_day": first, "last_day": last, "dau_days": 1e6,
            "signatures": sigs or {}}


def _majors(*spans):
    out = {}
    for major, first, last in spans:
        day = first
        while day <= last:
            out[day] = major
            day += timedelta(days=1)
    return out


class TestScan(unittest.TestCase):
    def setUp(self):
        pingrise._SCANS.clear()
        self.addCleanup(pingrise._SCANS.clear)
        self.cfg = config.get_ping_rise()
        self.majors = self.enterContext(mock.patch.object(crashpings, "ingested_majors"))
        self.rates = self.enterContext(mock.patch.object(crashpings, "major_rates"))
        self.baseline = self.enterContext(mock.patch.object(pingrise, "_baseline"))
        self.score = self.enterContext(mock.patch.object(crashpings, "score",
                                                         return_value=[dict(FIRE)]))

    def _full(self):
        self.rates.side_effect = [_rates("2026-12-01", "2026-12-03", 3)]
        self.baseline.side_effect = [_rates("2026-11-17", "2026-11-30", 14)]

    def test_nightly_spans_its_majors(self):
        self.majors.return_value = _majors((162, date(2026, 11, 12), date(2026, 11, 25)),
                                           (163, date(2026, 11, 26), date(2026, 12, 3)))
        self._full()
        out = pingrise.scan("nightly", TODAY, self.cfg)
        self.assertEqual(self.rates.call_args.args,
                         ("nightly", None, date(2026, 12, 1), date(2026, 12, 3), 3))
        self.assertEqual(self.baseline.call_args.args,
                         ("nightly", None, date(2026, 11, 17), date(2026, 11, 30), 3))
        self.assertEqual(self.score.call_args.args[2:],
                         (5.0, 2.0, 10, 3))
        self.assertEqual(self.score.call_args.kwargs, {"new_min_clients": 20})
        self.assertEqual((out["major"], out["majors"]), (163, [162, 163]))
        self.assertEqual((out["window_start"], out["window_end"]),
                         (date(2026, 12, 1), date(2026, 12, 3)))
        self.assertTrue(out["fires"][0]["large"])

    def test_release_keeps_to_the_current_major(self):
        self.majors.return_value = _majors((160, date(2026, 11, 12), date(2026, 11, 25)),
                                           (161, date(2026, 11, 26), date(2026, 12, 3)))
        self.rates.return_value = _rates("2026-12-01", "2026-12-03", 3)
        self.baseline.return_value = _rates("2026-11-26", "2026-11-30", 5)
        out = pingrise.scan("release", TODAY, self.cfg)
        self.assertEqual(self.baseline.call_args.args,
                         ("release", 161, date(2026, 11, 26), date(2026, 11, 30), 3))
        self.assertEqual(out["majors"], [161])
        self.assertTrue(out["fires"][0]["large"])

    def test_release_needs_enough_baseline_days_in_the_major(self):
        self.majors.return_value = _majors((161, date(2026, 11, 29), date(2026, 12, 3)))
        out = pingrise.scan("release", TODAY, self.cfg)
        self.assertEqual(out["fires"], [])
        self.assertIn("fewer than 4 baseline days", out["skipped"])
        self.rates.assert_not_called()

    def test_a_missing_yesterday_is_read_again_an_hour_later(self):
        self.majors.return_value = _majors((163, date(2026, 11, 1), date(2026, 12, 3)))
        self.rates.side_effect = [_rates("2026-12-01", "2026-12-02", 2)]
        self.baseline.return_value = _rates("2026-11-17", "2026-11-30", 14)
        clock = self.enterContext(mock.patch.object(pingrise.time, "monotonic",
                                                    return_value=1000.0))
        first = pingrise.scan("nightly", TODAY, self.cfg)
        self.assertIs(pingrise.scan("nightly", TODAY, self.cfg), first)
        self.rates.side_effect = [_rates("2026-12-01", "2026-12-03", 3)]
        clock.return_value = 1000.0 + pingrise._RETRY_S
        second = pingrise.scan("nightly", TODAY, self.cfg)
        self.assertEqual(second["window_end"], date(2026, 12, 3))
        clock.return_value = 1e9
        self.assertIs(pingrise.scan("nightly", TODAY, self.cfg), second)
        self.assertEqual(self.rates.call_count, 2)

    def test_a_failed_read_keeps_the_last_good_scan(self):
        self.majors.return_value = _majors((163, date(2026, 11, 1), date(2026, 12, 3)))
        self.rates.side_effect = [_rates("2026-12-01", "2026-12-02", 2), None]
        self.baseline.return_value = _rates("2026-11-17", "2026-11-30", 14)
        clock = self.enterContext(mock.patch.object(pingrise.time, "monotonic",
                                                    return_value=1000.0))
        first = pingrise.scan("nightly", TODAY, self.cfg)
        clock.return_value = 1000.0 + pingrise._RETRY_S
        self.assertIs(pingrise.scan("nightly", TODAY, self.cfg), first)

    def test_no_ingest_is_none(self):
        self.majors.return_value = None
        self.assertIsNone(pingrise.scan("beta", TODAY, self.cfg))


def _day_row(major, dau, **signatures):
    return {"major": major, "dau": dau, "signatures": signatures}


class TestBaseline(unittest.TestCase):
    START, END = date(2026, 11, 17), date(2026, 11, 20)

    def setUp(self):
        self.stored = {date(2026, 11, 17): _day_row(162, 100.0, a=[2, 1, 4.0, 16.0]),
                       date(2026, 11, 18): _day_row(162, 100.0, a=[1, 1, 2.0, 4.0])}
        self.days = self.enterContext(mock.patch.object(
            models.PingDaily, "days", side_effect=lambda *a: dict(self.stored)))
        self.record = self.enterContext(mock.patch.object(models.PingDaily, "record"))
        self.fetch = self.enterContext(mock.patch.object(crashpings, "daily_rates", return_value={
            date(2026, 11, 19): _day_row(163, 200.0, a=[3, 2, 6.0, 12.0], b=[3, 3, 3.0, 3.0]),
            date(2026, 11, 20): _day_row(163, 200.0, b=[1, 1, 1.0, 1.0])}))

    def test_only_the_missing_days_are_read_and_stored(self):
        out = pingrise._baseline("nightly", None, self.START, self.END, 3)
        self.fetch.assert_called_once_with("nightly", date(2026, 11, 19), date(2026, 11, 20))
        channel, fresh = self.record.call_args.args
        self.assertEqual((channel, sorted(fresh)),
                         ("nightly", [date(2026, 11, 19), date(2026, 11, 20)]))
        self.assertEqual(out, {"days": 4, "first_day": "2026-11-17", "last_day": "2026-11-20",
                               "dau_days": 600.0, "signatures": {
                                   "a": {"units": 6, "clients": 4, "est": 12.0, "var": 32.0},
                                   "b": {"units": 4, "clients": 4, "est": 4.0, "var": 4.0}}})

    def test_a_stored_span_reads_nothing(self):
        self.stored.update(self.fetch.return_value)
        pingrise._baseline("nightly", None, self.START, self.END, 3)
        self.fetch.assert_not_called()

    def test_same_major_keeps_its_days(self):
        out = pingrise._baseline("release", 163, self.START, self.END, 1)
        self.assertEqual((out["days"], out["dau_days"]), (2, 400.0))

    def test_a_recent_day_without_dau_is_not_stored(self):
        self.fetch.return_value = {date(2026, 11, 19): _day_row(163, None),
                                   date(2026, 11, 20): _day_row(163, 200.0)}
        with mock.patch.object(pingrise, "date", wraps=date) as today:
            today.today.return_value = date(2026, 11, 24)
            pingrise._baseline("nightly", None, self.START, self.END, 3)
            self.assertEqual(sorted(self.record.call_args.args[1]), [date(2026, 11, 20)])
            today.today.return_value = date(2026, 11, 26)
            pingrise._baseline("nightly", None, self.START, self.END, 3)
            self.assertEqual(sorted(self.record.call_args.args[1]),
                             [date(2026, 11, 19), date(2026, 11, 20)])

    def test_failed_reads_are_none(self):
        self.fetch.return_value = None
        self.assertIsNone(pingrise._baseline("nightly", None, self.START, self.END, 3))
        self.days.side_effect = None
        self.days.return_value = None
        self.assertIsNone(pingrise._baseline("nightly", None, self.START, self.END, 3))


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
            models.PingDaily.channel == self.CHANNEL).delete(synchronize_session=False)
        db.session.commit()

    def test_days_round_trip_and_upsert(self):
        day = date(2026, 11, 20)
        self.assertTrue(models.PingDaily.record(self.CHANNEL, {
            day: _day_row(163, None, a=[1, 1, 2.0, 4.0]),
            day + timedelta(days=1): _day_row(163, 9.0)}))
        self.assertTrue(models.PingDaily.record(self.CHANNEL, {
            day: _day_row(163, 100.0, a=[3, 2, 6.0, 14.0])}))
        self.assertEqual(models.PingDaily.days(self.CHANNEL, day, day + timedelta(days=5)), {
            day: _day_row(163, 100.0, a=[3, 2, 6.0, 14.0]),
            day + timedelta(days=1): _day_row(163, 9.0)})
        self.assertEqual(models.PingDaily.days(self.CHANNEL, day + timedelta(days=2),
                                               day + timedelta(days=5)), {})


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
