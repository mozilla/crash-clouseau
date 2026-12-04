# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Crash-ping reads through STMO."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import base64  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import unittest  # noqa: E402
from contextlib import closing  # noqa: E402
from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau import crashpings  # noqa: E402

CFG = {"enabled": True, "key": "k", "url": "https://stmo.test/", "data_source_id": 63,
       "timeout_s": 30, "max_age_s": 3600}


class Response:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def _result(rows):
    return {"query_result": {"data": {"rows": rows, "metadata": {"data_scanned": 1}}}}


class QueryTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.cfg = self.enterContext(mock.patch.object(crashpings.config, "get_crash_pings",
                                                       return_value=dict(CFG)))
        self.post = self.enterContext(mock.patch.object(crashpings.net, "post",
                                                        return_value=self._job(1)))
        self.get = self.enterContext(mock.patch.object(crashpings.net, "get"))
        self.enterContext(mock.patch.object(crashpings.time, "monotonic",
                                            side_effect=lambda: self.now))
        self.enterContext(mock.patch.object(crashpings.time, "sleep", side_effect=self._advance))

    def _advance(self, seconds):
        self.now += seconds

    @staticmethod
    def _job(status, **fields):
        return Response({"job": dict(id="j", status=status, **fields)})

    def test_disabled_without_a_key(self):
        self.cfg.return_value["enabled"] = False
        self.assertIsNone(crashpings.query("SELECT 1"))
        self.post.assert_not_called()

    def test_polls_the_job_then_reads_the_result(self):
        rows = [{"one": 1}]
        self.get.side_effect = [self._job(2), self._job(3, query_result_id=7),
                                Response(_result(rows))]
        self.assertEqual(crashpings.query("SELECT 1"), rows)
        self.assertEqual(self.post.call_args.kwargs["headers"], {"Authorization": "Key k"})
        self.assertEqual(self.post.call_args.kwargs["json"]["data_source_id"], 63)
        self.assertEqual(self.post.call_args.args[0], "https://stmo.test/api/query_results")
        self.assertEqual([call.args[0] for call in self.get.call_args_list], [
            "https://stmo.test/api/jobs/j", "https://stmo.test/api/jobs/j",
            "https://stmo.test/api/query_results/7"])

    def test_cached_result_needs_no_job(self):
        rows = [{"a": 2}]
        self.post.return_value = Response(_result(rows))
        self.assertEqual(crashpings.query("SELECT 2"), rows)
        self.get.assert_not_called()

    def test_failed_job_returns_none(self):
        self.get.return_value = self._job(4, error="boom")
        self.assertIsNone(crashpings.query("SELECT 1"))

    def test_http_error_returns_none(self):
        self.post.return_value = Response({}, 403)
        self.assertIsNone(crashpings.query("SELECT 1"))

    def test_the_result_fetch_gets_the_remaining_budget(self):
        def get(url, **kwargs):
            if "/api/jobs/" in url:
                self._advance(26)
                return self._job(3, query_result_id=7)
            return Response(_result([{"one": 1}]))

        self.get.side_effect = get
        self.assertEqual(crashpings.query("SELECT 1"), [{"one": 1}])
        self.assertEqual(self.post.call_args.kwargs["timeout"].total, 30)
        self.assertEqual([call.kwargs["timeout"].total for call in self.get.call_args_list],
                         [28, 2])

    def test_the_caller_can_shorten_the_wait_and_prevent_a_late_fetch(self):
        def get(url, **kwargs):
            self._advance(3)
            return self._job(3, query_result_id=7)

        self.get.side_effect = get
        self.assertIsNone(crashpings.query("SELECT 1", timeout_s=5))
        self.assertEqual(self.post.call_args.kwargs["timeout"].total, 5)
        self.get.assert_called_once()
        self.assertIn("/api/jobs/", self.get.call_args.args[0])

    def test_an_expired_budget_starts_no_query(self):
        self.cfg.return_value["timeout_s"] = 0
        self.assertIsNone(crashpings.query("SELECT 1"))
        self.post.assert_not_called()


class SignatureCountsTest(unittest.TestCase):
    def setUp(self):
        crashpings._CACHE.clear()

    def test_signature_is_base64_in_the_sql(self):
        sig = "it's a \\ sig"
        with mock.patch.object(crashpings, "query", return_value=[
                {"sampled": 3, "est": 150.0, "clients": 2, "first_day": "2026-11-26",
                 "last_day": "2026-12-01", "max_weight": 50.0}]) as q:
            out = crashpings.signature_counts(sig, "release", 161, "20261117000000",
                                              date(2026, 11, 26), date(2026, 12, 2))
        self.assertEqual(out["est"], 150.0)
        self.assertEqual(out["clients"], 2)
        sql = q.call_args.args[0]
        self.assertNotIn(sig, sql)
        encoded = re.search(r"FROM_BASE64\('([^']+)'\)", sql).group(1)
        self.assertEqual(base64.b64decode(encoded).decode(), sig)
        self.assertIn("version = 161", sql)
        self.assertIn("build >= '20261117000000'", sql)

    def test_no_sampled_ping_is_none(self):
        with mock.patch.object(crashpings, "query", return_value=[{"sampled": 0}]):
            self.assertIsNone(crashpings.signature_counts(
                "s", "release", 161, "20261117000000", date(2026, 11, 26), date(2026, 12, 2)))

    def test_rejects_unexpected_inputs(self):
        with mock.patch.object(crashpings, "query") as q:
            self.assertIsNone(crashpings.signature_counts(
                "s", "release", 161, "2026' OR 1=1", date(2026, 11, 26), date(2026, 12, 2)))
            self.assertIsNone(crashpings.signature_counts(
                "s", "aurora", 161, "20261117000000", date(2026, 11, 26), date(2026, 12, 2)))
        q.assert_not_called()

    def test_cached(self):
        rows = [{"sampled": 1, "est": 1.0, "clients": 1, "max_weight": 1.0}]
        args = ("s", "nightly", 163, "20261117000000", date(2026, 11, 20), date(2026, 12, 2))
        with mock.patch.object(crashpings, "query", return_value=rows) as q:
            self.assertIsNone(crashpings.signature_counts(*args, cached_only=True))
            for _ in range(2):
                crashpings.signature_counts(*args)
            self.assertEqual(crashpings.signature_counts(*args, cached_only=True)["est"], 1.0)
        self.assertEqual(q.call_count, 1)

    def test_expired_entries_are_dropped(self):
        rows = [{"sampled": 1, "est": 1.0, "clients": 1, "max_weight": 1.0}]
        args = ("s", "nightly", 163, "20261117000000", date(2026, 11, 20), date(2026, 12, 2))
        with mock.patch.object(crashpings, "query", return_value=rows) as q, \
                mock.patch.object(crashpings.time, "monotonic", side_effect=[0, 0, 4000, 4000]):
            crashpings.signature_counts(*args)
            crashpings.signature_counts(*args)
        self.assertEqual(q.call_count, 2)
        self.assertEqual(len(crashpings._CACHE), 1)


def _major(dau_days, signatures):
    return {"dau_days": dau_days, "signatures": {
        s: {"units": u, "clients": c, "est": e, "var": v} for s, (u, c, e, v) in signatures.items()}}


class SampleTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(crashpings, "_CACHE", {}))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE pings (doc TEXT, signature TEXT, date TEXT,
                        cid TEXT, build TEXT, rw REAL, m INTEGER)""")
        self.enterContext(mock.patch.object(crashpings, "_sample_ctes",
                                            return_value="s AS (SELECT *, rw / m AS w FROM pings)"))
        self.enterContext(mock.patch.object(crashpings, "_literal", return_value="'s'"))
        self.enterContext(mock.patch.object(crashpings, "query", side_effect=self._query))

    def _query(self, sql, **kwargs):
        return [dict(row) for row in self.db.execute(sql)]

    def _counts(self, weights):
        self.db.executemany(
            "INSERT INTO pings VALUES ('d', 's', '2026-12-01', 'c', '20261117000000', ?, 2)",
            [(weight,) for weight in weights],
        )
        return crashpings.signature_counts("s", "release", 161, "20261117000000",
                                           date(2026, 11, 26), date(2026, 12, 2))

    def test_a_ping_missing_one_of_its_strata_is_partial(self):
        counts = self._counts([1])
        self.assertEqual((counts["sampled"], counts["est"], counts["partial"]), (1, 0.5, 1))

    def test_a_ping_in_all_of_its_strata_is_counted_once(self):
        counts = self._counts([1, 1])
        self.assertEqual((counts["sampled"], counts["est"], counts["partial"]), (1, 1, 0))


class MajorRatesTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(crashpings, "_CACHE", {}))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE cfg (date TEXT, version INTEGER);
            INSERT INTO cfg VALUES ('2026-12-01', 161), ('2026-12-02', 161);
            CREATE TABLE pings (doc TEXT, signature TEXT, date TEXT, cid TEXT, w REAL);
            INSERT INTO pings VALUES
                ('one', 'a', '2026-12-01', 'client', 2),
                ('two', 'a', '2026-12-01', 'client', 3),
                ('three', 'a', '2026-12-01', NULL, 4),
                ('four', 'a', '2026-12-01', NULL, 5),
                ('five', 'a', '2026-12-02', 'other', 100),
                ('six', 'rare', '2026-12-01', 'client', 1);
            CREATE TABLE active_users (submission_date TEXT, channel TEXT,
                                       app_version_major INTEGER, dau INTEGER);
        """)
        self.enterContext(mock.patch.object(crashpings, "_sample_ctes",
                                            return_value="s AS (SELECT * FROM pings)"))
        self.enterContext(mock.patch.object(crashpings, "query", side_effect=self._query))

    def _query(self, sql, **kwargs):
        table = "`moz-fx-data-shared-prod.firefox_desktop.active_users_aggregates`"
        return [dict(row) for row in self.db.execute(sql.replace(table, "active_users"))]

    def _rates(self):
        return crashpings.major_rates("release", 161, date(2026, 12, 1), date(2026, 12, 3))

    def test_uses_the_same_days_for_pings_and_dau(self):
        self.db.executemany("INSERT INTO active_users VALUES (?, 'release', 161, ?)",
                            [("2026-12-01", 100), ("2026-12-01", 200), ("2026-12-03", 400)])
        # December 1 contributes (2 + 3)**2 + 4**2 + 5**2 after grouping by client.
        self.assertEqual(self._rates(), {
            "days": 1, "first_day": "2026-12-01", "last_day": "2026-12-01", "dau_days": 300,
            "signatures": {"a": {"units": 4, "clients": 1, "est": 14, "var": 66}},
        })

    def test_a_ping_in_two_actor_strata_counts_once(self):
        self.db.execute("INSERT INTO active_users VALUES ('2026-12-01', 'release', 161, 300)")
        self.db.executemany("INSERT INTO pings VALUES (?, 'multi', '2026-12-01', ?, ?)",
                            [("d1", "c1", 0.5), ("d1", "c1", 0.5), ("d2", "c2", 1),
                             ("d3", "c3", 1)])
        self.assertEqual(self._rates()["signatures"]["multi"],
                         {"units": 3, "clients": 3, "est": 3, "var": 3})

    def test_no_exposure_is_none(self):
        self.assertIsNone(self._rates())

    def test_each_day_counts_the_dau_of_its_ingested_major(self):
        self.db.execute("UPDATE cfg SET version = 162 WHERE date = '2026-12-02'")
        self.db.executemany("INSERT INTO active_users VALUES (?, 'release', ?, ?)",
                            [("2026-12-01", 161, 300), ("2026-12-01", 162, 7),
                             ("2026-12-02", 161, 9), ("2026-12-02", 162, 500)])
        out = crashpings.major_rates("release", None, date(2026, 12, 1), date(2026, 12, 3))
        self.assertEqual((out["days"], out["dau_days"]), (2, 800))
        self.assertEqual(out["signatures"]["a"]["est"], 114)


def _indexed(values):
    strings = sorted({v for v in values if v is not None})
    return {"strings": strings, "values": [None if v is None else strings.index(v)
                                           for v in values]}


class SitePairsTest(unittest.TestCase):
    DAY = date(2026, 12, 2)
    ROWS = [  # channel, process, actor, client, crash, version, os, signature
        ("release", "gpu", None, "c1", "x1", "161.0", "Windows", "a"),
        ("release", "gpu", None, "c1", "x2", "161.0.1", "Windows", "a"),
        ("release", "gpu", None, None, "x3", "161.0", "Windows", "a"),
        ("release", "utility", "mf-media-engine", "c2", "x4", "161.0", "Windows", "b"),
        ("release", "utility", "mf-media-engine", "c2", "x5", "161.0", "Windows", "b"),
        ("release", "utility", "audio-decoder-wmf", "c2", "x5", "161.0", "Windows", "b"),
        ("release", "main", None, "c3", "x6", "161.0", "Android", "fenix"),
        ("nightly", "main", None, "c4", "x7", "163.0a1", "Linux", "n\x00"),
    ]
    COUNTS = {("release", 161, "Windows", "gpu", None): 30,
              ("release", 161, "Windows", "utility", "mf-media-engine"): 10,
              ("release", 161, "Windows", "utility", "audio-decoder-wmf"): 4,
              ("nightly", 163, "Linux", "main", None): 1}

    def _site(self, rows=None, status=200):
        rows = self.ROWS if rows is None else rows
        names = ("channel", "process", "ipc_actor", "clientid", "crashid", "version", "os",
                 "signature")
        body = {name: _indexed([r[i] for r in rows]) for i, name in enumerate(names)}
        body["crashid"] = [r[4] for r in rows]
        return Response(body, status)

    def _pairs(self, response, counts=COUNTS, signatures=None):
        with mock.patch.object(crashpings.net, "get", return_value=response) as get, \
                mock.patch.object(crashpings, "stratum_counts", return_value=counts):
            out = crashpings.site_pairs(self.DAY, signatures=signatures)
        return get, out

    def test_weights_follow_the_strata(self):
        get, out = self._pairs(self._site())
        self.assertEqual(get.call_args.args[0],
                         "https://crash-pings.mozilla.org/ping_data/2026-12-02")
        self.assertEqual(out["nightly"], {"major": 163, "pairs": {("n", "c4"): [1, 1.0]}})
        release = out["release"]
        self.assertEqual(release["major"], 161)
        # Three gpu rows share 30 pings; a client-less ping is its own cluster.
        self.assertEqual(release["pairs"][("a", "c1")], [2, 20.0])
        self.assertEqual(release["pairs"][("a", (None, "x3"))], [1, 10.0])
        # x5 sits in two actor strata: one crash, each of its rows weighing half.
        self.assertEqual(release["pairs"][("b", "c2")], [2, 5.0 + 2.5 + 2.0])
        self.assertNotIn(("fenix", "c3"), release["pairs"])

    def test_signatures_keep_their_weights_alone(self):
        _get, out = self._pairs(self._site(), signatures={"b"})
        self.assertEqual(out["release"]["pairs"], {("b", "c2"): [2, 9.5]})
        self.assertEqual(out["nightly"], {"major": 163, "pairs": {}})

    def test_a_day_the_site_has_not_built_is_none(self):
        self.assertIsNone(self._pairs(self._site(status=202))[1])

    def test_unreadable_strata_are_none(self):
        self.assertIsNone(self._pairs(self._site(), counts=None)[1])

    def test_a_failed_download_is_none(self):
        with mock.patch.object(crashpings.net, "get", side_effect=OSError("reset")):
            self.assertIsNone(crashpings.site_pairs(self.DAY))


class PairRatesTest(unittest.TestCase):
    def test_a_client_is_one_cluster_over_the_days(self):
        days = [{("loop", "c"): [30, 30.0], ("a", "x"): [1, 1.0]},
                {("loop", "c"): [30, 30.0], ("a", "y"): [1, 1.0]}]
        self.assertEqual(crashpings.pair_rates(days), {
            "loop": [60, 1, 60.0, 3600.0], "a": [2, 2, 2.0, 2.0]})
        self.assertEqual(sorted(crashpings.pair_rates(days, min_units=3)), ["loop"])

    def test_a_ping_without_a_client_is_a_cluster_but_not_a_client(self):
        days = [{("a", (None, "x1")): [1, 3.0], ("a", (None, "x2")): [1, 3.0],
                 ("a", "c"): [1, 1.0]}]
        self.assertEqual(crashpings.pair_rates(days), {"a": [3, 1, 7.0, 19.0]})


class DailyDauTest(unittest.TestCase):
    def test_reads_the_given_days_for_every_channel(self):
        rows = [{"date": "2026-12-01", "channel": "beta", "major": 162, "dau": 10},
                {"date": "2026-12-01", "channel": "beta", "major": None, "dau": 5}]
        with mock.patch.object(crashpings, "query", return_value=rows) as q:
            out = crashpings.daily_dau([date(2026, 12, 1), date(2026, 11, 30)])
        self.assertIn("submission_date IN ('2026-11-30', '2026-12-01')", q.call_args.args[0])
        self.assertEqual(out, {("beta", date(2026, 12, 1), 162): 10.0})
        self.assertEqual(crashpings.daily_dau([]), {})


class SampleCtesTest(unittest.TestCase):
    def test_a_major_filters_the_strata(self):
        sql = crashpings._sample_ctes("nightly", 163, date(2026, 12, 1), date(2026, 12, 3))
        self.assertIn("channel = 'nightly' AND version = 163 AND", sql)

    def test_no_major_keeps_every_ingested_major(self):
        sql = crashpings._sample_ctes("nightly", None, date(2026, 12, 1), date(2026, 12, 3))
        self.assertIn("channel = 'nightly' AND TRUE AND", sql)


class ScoreTest(unittest.TestCase):
    def test_one_looping_client_does_not_fire(self):
        before = _major(1e8, {"a": (100, 100, 1000.0, 1000.0 * 10)})
        now = _major(1e8, {"a": (300, 100, 3000.0, 99 * 100.0 + 2000.0 ** 2)})
        self.assertEqual(crashpings.score(before, now, 5, 2, 100, 3), [])

    def test_rise_per_dau_fires(self):
        before = _major(1e8, {"a": (100, 100, 1000.0, 50000.0), "b": (500, 500, 10000.0, 5e5)})
        now = _major(5e7, {"a": (300, 300, 3000.0, 150000.0), "b": (250, 250, 5000.0, 2.5e5)})
        fires = crashpings.score(before, now, 5, 2, 100, 3)
        self.assertEqual([f["signature"] for f in fires], ["a"])
        self.assertEqual(fires[0]["ratio"], 6.0)
        self.assertEqual(fires[0]["per_million"], 60.0)
        self.assertEqual(fires[0]["from_per_million"], 10.0)

    def test_needs_a_baseline_and_enough_clients(self):
        before = _major(1e8, {"thin": (2, 2, 20.0, 200.0)})
        now = _major(1e8, {"thin": (300, 300, 3000.0, 1e5), "new": (300, 300, 3000.0, 1e5),
                           "few": (50, 50, 500.0, 1e4)})
        before["signatures"]["few"] = {"units": 10, "clients": 10, "est": 10.0, "var": 100.0}
        self.assertEqual(crashpings.score(before, now, 5, 2, 100, 3), [])

    def test_no_exposure_no_fire(self):
        self.assertEqual(crashpings.score(_major(0, {}), _major(1e8, {}), 5, 2, 100, 3), [])

    def test_a_new_signature_fires_from_zero_above_its_own_floor(self):
        before = _major(1e8, {"thin": (2, 2, 20.0, 200.0)})
        now = _major(1e8, {"thin": (300, 300, 3000.0, 1e5), "new": (300, 300, 3000.0, 1e5),
                           "small": (150, 150, 1500.0, 1e4)})
        fires = crashpings.score(before, now, 5, 2, 100, 3, new_min_clients=200)
        self.assertEqual(sorted(f["signature"] for f in fires), ["new", "thin"])
        self.assertTrue(all(f["ratio"] is None for f in fires))
        self.assertEqual(next(f for f in fires if f["signature"] == "new")["from_clients"], 0)


class VersionStepTest(unittest.TestCase):
    def test_compares_the_new_major_with_the_previous_release_period(self):
        cfg = {"z_min": 5, "ratio": 2, "min_clients": 100, "min_units": 3}
        now = dict(_major(5e7, {"a": (300, 300, 3000.0, 150000.0)}), days=7,
                   first_day="2026-11-26", last_day="2026-12-02")
        before = dict(_major(1e8, {"a": (100, 100, 1000.0, 50000.0)}), days=12,
                      first_day="2026-11-12", last_day="2026-11-23")
        with mock.patch.object(crashpings, "major_rates", side_effect=[now, before]) as m:
            out = crashpings.version_step("release", 161, 160, date(2026, 11, 24),
                                          date(2026, 11, 10), date(2026, 12, 3), cfg)
        self.assertEqual(m.call_args_list[0].args,
                         ("release", 161, date(2026, 11, 24), date(2026, 12, 2), 3))
        self.assertEqual(m.call_args_list[1].args,
                         ("release", 160, date(2026, 11, 10), date(2026, 11, 23), 3))
        self.assertEqual(out["days"], 7)
        self.assertEqual(out["from_days"], 12)
        self.assertEqual([f["signature"] for f in out["fires"]], ["a"])

    def test_unreadable_side_is_none(self):
        cfg = {"z_min": 5, "ratio": 2, "min_clients": 100, "min_units": 3}
        with mock.patch.object(crashpings, "major_rates", side_effect=[None, {}]):
            self.assertIsNone(crashpings.version_step("release", 161, 160, date(2026, 11, 24),
                                                      date(2026, 11, 10), date(2026, 12, 3), cfg))


class RoundTest(unittest.TestCase):
    def test_two_significant_digits(self):
        self.assertEqual(crashpings.round_estimate(16825.4), 17000)
        self.assertEqual(crashpings.round_estimate(659.8), 660)
        self.assertEqual(crashpings.round_estimate(37.0), 37)


if __name__ == "__main__":
    unittest.main()
