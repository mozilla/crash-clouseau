# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

# Automatic Bugzilla filing — the ONE unattended write in the product.
#   DATABASE_URL=sqlite:// python -m unittest tests.test_autofile
#
# `Dossier.already_commented` is a JSONB query, so its round-trip needs a disposable Postgres
# (as in tests/test_persistence.py) and SILENTLY SKIPS without one:
#   docker run -d --rm --name clouseau_test_pg -e POSTGRES_USER=clouseau \
#       -e POSTGRES_PASSWORD=passwd -e POSTGRES_DB=clouseau_test -p 55432:5432 postgres
#   DATABASE_URL=postgresql://clouseau:passwd@localhost:55432/clouseau_test \
#       uv run python -m unittest tests.test_autofile
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

import inspect  # noqa: E402
import requests  # noqa: E402
import unittest  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau import bugzilla_apply, db, models, report_bug, sigage  # noqa: E402
from crashclouseau import config as cconfig  # noqa: E402


def _is_postgres():
    try:
        return db.engine.dialect.name == "postgresql"
    except Exception:
        return False


_PREVIEW = {
    "title": "Crash in [@ Foo::Bar]",
    "comment": "the whole bug opener",
    "product": "Core", "component": "DOM: Core & HTML",
    "version": "Trunk", "type": "defect",
    "keywords": ["crash", "regression"],
    "cf_crash_signature": "[@ Foo::Bar]",
    # The tracking bug alone: the regressor is linked by `regressed_by`, not by blocks.
    "blocked": ["clouseau"],
    "regressed_by": [42],
    "needinfo": ":dev, can you have a look please?",
    "needinfo_email": "dev@moz.example",
}
_INFO = {"uuid": "u-1", "signature": "Foo::Bar", "channel": "nightly", "product": "Firefox"}
# Preserve the real writes before `_Base` mocks them.
_REAL_WRITES = {name: getattr(bugzilla_apply, name)
                for name in ("_create_bug", "_post_comment", "_put_bug")}
# Bug 1798397 (`Crash in [@ nsAtom::IsStatic]`, open since 2022, its own comments proposing
# nsAtom for the irrelevant-signature list) versus the changeset named for crash
# ddeac1a4-64d1-4413-b03b-f79540260809, which landed 1375 days later. The numbers below are
# that crash and the one filing this rule must NOT change (bug 2060924, which we had filed
# ourselves 9 days after its own regressor landed).
_OLD = "2022-10-31T19:44:56Z"
_LANDED = datetime(2026, 8, 7, tzinfo=timezone.utc)
_RECENT = "2026-08-01T00:00:00Z"                       # 6 days before `_LANDED`


def _cfg(**over):
    base = {"enabled": True, "min_confidence": 70, "verdicts": ["lead", "culprit", "actionable"],
            "needinfo": True, "daily_cap": 10, "comment_on_existing": True,
            "comment_max_bug_age_days": 30, "fresh_origin_days": 14}
    base.update(over)
    return base


def _bug(bid, created=_RECENT, product="Core", keywords=(), regressed_by=()):
    """One row of what `_open_bugs_for_signature` returns. A Firefox-side product by default:
    the age tests are about dates, and a bug in somebody else's product never reaches them.

    Created six days before `_LANDED` by default, i.e. INSIDE the 30-day window, so a test that
    is not about timing exercises the real age path rather than one of its fail-open branches.
    No keywords: a `[meta]` tracker is not a venue (`_split_out_metas`). No `regressed_by`:
    nobody has named this crash's cause yet, or we would have nothing to comment (see
    `TestABugThatAlreadyNamesItsRegressor`)."""
    return {"id": bid, "creation_time": created, "product": product,
            "keywords": list(keywords), "regressed_by": list(regressed_by)}


class _Base(unittest.TestCase):
    def setUp(self):
        self.created = []
        self.comments = []
        self.puts = []
        self.filed = []
        p = [
            mock.patch.object(bugzilla_apply.config, "get_agent_autofile",
                              return_value=_cfg()),
            mock.patch.object(bugzilla_apply.config, "get_bugzilla_token",
                              return_value="tok"),
            mock.patch.object(bugzilla_apply.models.Dossier, "already_filed",
                              return_value=None),
            mock.patch.object(bugzilla_apply.models.Dossier, "already_commented",
                              return_value=None),
            # Same reading as its two siblings above — "we have never written about this
            # before" — and mocked for the same reason, plus one that only bites here: it is a
            # JSONB query, so on sqlite it RAISES and returns its deliberate fail-closed
            # sentinel (a truthy dict), which the filer reads as "already filed". Left live it
            # silently converted every `comment_on_existing != "comment"` test in this file into
            # a test that the filer declines to write: two failed outright and two more
            # (`test_comment_on_existing_off_skips_*`) passed for the wrong reason, asserting a
            # kill-switch skip they never reached. The query itself is tested against real rows
            # in tests/test_beta_autofile.py::TestTheFiledBugJsonbHalf.
            mock.patch.object(bugzilla_apply.models.Dossier, "already_filed_for_signature",
                              return_value=None),
            mock.patch.object(bugzilla_apply.models.Dossier, "filed_bugs_since",
                              return_value=0),
            mock.patch.object(bugzilla_apply.models.Dossier, "record_filed_bug",
                              side_effect=lambda u, i: self.filed.append((u, i)) or True),
            mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[]),
            # Same-defect checks are covered in test_same_defect.py.
            mock.patch.object(bugzilla_apply.config, "get_agent_same_defect",
                              return_value=dict(cconfig.get_agent_same_defect(), enabled=False)),
            # Asked only on the file-a-new-bug branch, and it is a Bugzilla request: nothing on
            # this signature is already fixed unless a test says so.
            mock.patch.object(bugzilla_apply, "_fixed_after_build_bug", return_value=None),
            # Its sibling on the same branch, and a Bugzilla request too: no RESOLVED bug tracks
            # this signature on the crash's train unless a test says so.
            mock.patch.object(bugzilla_apply, "_known_on_train_bug", return_value=None),
            # RESOLVED by default (it would otherwise ask hg over the network), because that is
            # what production does: the shipped resolver answered 52/52 of the filed candidate
            # nodes. An unresolved date is no longer a neutral default — it now refuses every
            # venue — so a test that leaves it unresolved is testing that rule, not timing.
            mock.patch.object(bugzilla_apply, "_candidate_landed", return_value=_LANDED),
            # Never reopened, unless a test says otherwise (it is a Bugzilla request).
            mock.patch.object(bugzilla_apply, "_last_reopened", return_value=None),
            # Its sibling rescue, the same request: the signature was on every bug from the
            # start unless a test says it was attached later.
            mock.patch.object(bugzilla_apply, "_signature_attached", return_value=None),
            # Read before the needinfo PUT on the comment-on-existing branch, and it is a
            # Bugzilla request: nobody is needinfo'd on the venue unless a test says so.
            mock.patch.object(bugzilla_apply, "_existing_needinfos", return_value=set()),
            # Asked only on the file-a-new-bug branch, and it is a SuperSearch plus a
            # product-details read: the signature is on no other live train unless a test says
            # so (`None` = could not ask, which states the crash's own train alone).
            mock.patch("crashclouseau.sigage.affected_trains", return_value=None),
            # Create-time relationships are allowed unless a test says otherwise.
            mock.patch.object(bugzilla_apply, "_can_create_relationships", return_value=True),
            mock.patch.object(bugzilla_apply, "_create_bug",
                              side_effect=lambda p, t: self.created.append(p) or 999),
            mock.patch.object(bugzilla_apply, "_post_comment",
                              side_effect=lambda b, t, pv, tok: self.comments.append((b, t)) or 7),
            mock.patch.object(bugzilla_apply, "_put_bug",
                              side_effect=lambda b, c, t: self.puts.append((b, c)) or b),
            # Mock every referenced bug as public unless a test overrides it.
            mock.patch("crashclouseau.disclosure.public_bugs",
                       side_effect=lambda ids: {int(i) for i in ids if i}),
        ]
        for x in p:
            x.start()
            self.addCleanup(x.stop)
        pv = mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=_PREVIEW)
        pv.start()
        self.addCleanup(pv.stop)

    def _file(self, verdict="lead", confidence=70, dossier=None, **cfg_over):
        if cfg_over:
            bugzilla_apply.config.get_agent_autofile.return_value = _cfg(**cfg_over)
        return bugzilla_apply.autofile_bug("u-1", _INFO, {},
                                           dossier or {"candidate": {"node": "n"}},
                                           verdict, confidence)


class TestGates(_Base):
    def test_files_a_rung70_lead(self):
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual((res["bug"], res["mode"]), (999, "new_bug"))
        self.assertEqual(len(self.created), 1)

    def test_a_null_cap_is_no_cap(self):
        # `daily_cap: null` (2026-09-17): the bound is off, the knob stays -- a number re-arms it.
        bugzilla_apply.models.Dossier.filed_bugs_since.return_value = 999
        self.assertTrue(self._file(daily_cap=None)["filed"])
        self.assertEqual(self._file(daily_cap=2)["skipped"], "daily cap 2 reached on nightly")

    def test_disabled_is_the_kill_switch(self):
        res = self._file(enabled=False)
        self.assertFalse(res["filed"])
        self.assertEqual(self.created, [])

    def test_below_the_rung_is_not_filed(self):
        # The whole point of choosing rung 70: the medium rung (50) is ~2.5x the volume
        # and the population the blind reviewer refutes most often.
        for conf in (None, 25, 50, 69):
            with self.subTest(conf=conf):
                self.assertFalse(self._file(confidence=conf)["filed"])
        self.assertEqual(self.created, [])

    def test_abstain_is_never_filed(self):
        self.assertFalse(self._file(verdict="abstain", confidence=90)["filed"])
        self.assertEqual(self.created, [])

    def test_never_files_twice_for_one_crash(self):
        # The orphan reaper re-runs a crashed run; without this it would re-file.
        bugzilla_apply.models.Dossier.already_filed.return_value = {"bug": 5}
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(res["prior"], {"bug": 5})
        self.assertEqual(self.created, [])

    def test_daily_cap_stops_a_runaway(self):
        bugzilla_apply.models.Dossier.filed_bugs_since.return_value = 10
        self.assertFalse(self._file()["filed"])
        self.assertEqual(self.created, [])

    def test_no_token_does_not_file(self):
        bugzilla_apply.config.get_bugzilla_token.return_value = ""
        self.assertFalse(self._file()["filed"])
        self.assertEqual(self.created, [])

    def test_unresolved_component_does_not_file(self):
        # `resolve_product_component` is best-effort and empties on a Bugzilla read
        # failure. Filing then gets rejected outright ("Bad argument param sent to
        # Bugzilla::Product::new"), but the reason to check is that a HALF-resolved pair
        # would land the bug on a team with no idea why they got it.
        for pc in ({"product": "", "component": "DOM"}, {"product": "Core", "component": ""}):
            with self.subTest(**pc):
                with mock.patch("crashclouseau.report_bug.build_bug_preview",
                                return_value={**_PREVIEW, **pc}):
                    res = self._file()
                self.assertFalse(res["filed"])
                self.assertIn("wrong component", res["skipped"])
        self.assertEqual(self.created, [])

    def test_offstack_observe_only_is_not_filed(self):
        # `_apply_offstack_observe_only` empties `result.actions` to "SUPPRESS any outward
        # action" while the off-stack canary's calibration is watched. This filer builds its
        # own payload and never reads `result.actions`, so it walked straight through that
        # suppression — 14 of 66 rung-70 verdicts in 30 days carry the flag.
        res = bugzilla_apply.autofile_bug(
            "u-1", _INFO, {}, {"candidate": {"node": "n"},
                               "corroborations": {"offstack_observe_only": True}},
            "lead", 70)
        self.assertFalse(res["filed"])
        self.assertIn("observe-only", res["skipped"])
        self.assertEqual(self.created, [])

    def test_an_unsymbolicated_signature_is_not_filed(self):
        # "Crash in [@ @0xe2ba40f948]" matches nothing and dedupes against nothing — the
        # address differs per crash — and if no frame resolves to code there is nothing
        # tying the crash to the candidate.
        info = {**_INFO, "signature": "@0xe2ba40f948"}
        res = bugzilla_apply.autofile_bug("u-1", info, {}, {"candidate": {"node": "n"}},
                                          "lead", 70)
        self.assertFalse(res["filed"])
        self.assertIn("unsymbolicated", res["skipped"])
        self.assertEqual(self.created, [])

    def test_a_partly_symbolicated_signature_still_files(self):
        # The guard must require EVERY component to be a bare address: this real signature
        # carries "unknown" and a raw frame yet is perfectly actionable.
        info = {**_INFO,
                "signature": "OOM | unknown | memcpy_repmovs_Intel | RTCEncodedFrameBase"}
        self.assertTrue(self._file_with(info)["filed"])

    def _file_with(self, info):
        return bugzilla_apply.autofile_bug("u-1", info, {}, {"candidate": {"node": "n"}},
                                           "lead", 70)

    def test_unsymbolicated_predicate(self):
        for sig in ("@0xe2ba40f948", "0xdeadbeef", "@0x0 | @0x1"):
            self.assertTrue(bugzilla_apply._is_unsymbolicated(sig), sig)
        for sig in ("@0x0 | js::gc::TraceEdgeInternal", "mozilla::Foo::Bar", "", None):
            self.assertFalse(bugzilla_apply._is_unsymbolicated(sig), sig)

    def test_no_candidate_does_not_file(self):
        with mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=None):
            self.assertFalse(self._file()["filed"])
        self.assertEqual(self.created, [])


class TestLocalFilingGates(_Base):
    """`passes_local_filing_gates` is what decides whether a verdict earns a confirming pass
    (`orchestrator._confirm_before_publishing`), so it must refuse exactly where
    `autofile_bug`'s local gates refuse, and pass a verdict they let through."""

    def _both(self, verdict="lead", confidence=70, dossier=None, info=None):
        dossier = dossier or {"candidate": {"node": "n"}}
        info = info or _INFO
        return (bugzilla_apply.passes_local_filing_gates("u-1", info, dossier, verdict,
                                                         confidence),
                bugzilla_apply.autofile_bug("u-1", info, {}, dossier, verdict, confidence))

    def test_a_fileable_verdict_passes_and_files(self):
        ok, res = self._both()
        self.assertTrue(ok)
        self.assertTrue(res["filed"])

    def test_each_local_gate_refuses_in_both(self):
        cases = {
            "below the rung": dict(confidence=50),
            "abstain": dict(verdict="abstain", confidence=90),
            "observe-only": dict(dossier={"candidate": {"node": "n"},
                                          "corroborations": {"offstack_observe_only": True}}),
            "unsymbolicated": dict(info={**_INFO, "signature": "@0xe2ba40f948"}),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                ok, res = self._both(**kw)
                self.assertFalse(ok)
                self.assertFalse(res["filed"])

    def test_switches_and_records_refuse_in_both(self):
        setups = {
            "kill switch": lambda: setattr(bugzilla_apply.config.get_agent_autofile,
                                           "return_value", _cfg(enabled=False)),
            "already filed": lambda: setattr(bugzilla_apply.models.Dossier.already_filed,
                                             "return_value", {"bug": 5}),
            "daily cap": lambda: setattr(bugzilla_apply.models.Dossier.filed_bugs_since,
                                         "return_value", 10),
            "no token": lambda: setattr(bugzilla_apply.config.get_bugzilla_token,
                                        "return_value", ""),
        }
        for name, setup in setups.items():
            with self.subTest(name):
                bugzilla_apply.config.get_agent_autofile.return_value = _cfg()
                bugzilla_apply.models.Dossier.already_filed.return_value = None
                bugzilla_apply.models.Dossier.filed_bugs_since.return_value = 0
                bugzilla_apply.config.get_bugzilla_token.return_value = "tok"
                setup()
                ok, res = self._both()
                self.assertFalse(ok)
                self.assertFalse(res["filed"])

    def test_a_run_triggered_without_filing_refuses_in_both(self):
        with mock.patch.object(bugzilla_apply.models.Dossier, "run_options",
                               return_value={"autofile": False}):
            ok, res = self._both()
        self.assertFalse(ok)
        self.assertFalse(res["filed"])


class TestDryRun(_Base):
    """Exercise the dry-run stop in real write primitives, with mocked screening and I/O."""

    def setUp(self):
        super().setUp()
        self.writes = []

        def _http(*args, **kwargs):
            self.writes.append((args, kwargs))
            return mock.Mock(status_code=201, text="", json=lambda: {"id": 999},
                             raise_for_status=lambda: None)

        for p in [mock.patch.object(bugzilla_apply, n, real) for n, real in _REAL_WRITES.items()] + [
                mock.patch.object(bugzilla_apply.net, "post", side_effect=_http),
                mock.patch.object(bugzilla_apply.net, "put", side_effect=_http),
                mock.patch.object(bugzilla_apply, "_check_rendered_links"),
                mock.patch.object(bugzilla_apply.links, "screen_write",
                                  side_effect=lambda text, where: text),
                mock.patch.object(bugzilla_apply.links, "screen_fields",
                                  side_effect=lambda fields, where: fields),
                mock.patch.object(bugzilla_apply.disclosure, "check_public_write"),
                mock.patch.object(bugzilla_apply.models.Dossier, "record_filing_error")]:
            p.start()
            self.addCleanup(p.stop)

    def _dry(self):
        return bugzilla_apply.autofile_bug("u-1", _INFO, {}, {"candidate": {"node": "n"}},
                                           "lead", 70, dry_run=True)

    def test_a_new_bug_is_planned_not_created(self):
        res = self._dry()
        self.assertEqual((res["would_publish"], res["dry_run"]), ("new_bug", True))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.filed, [])
        # The stop must bypass the filer's write-error handler.
        bugzilla_apply.models.Dossier.record_filing_error.assert_not_called()

    def test_a_venue_is_planned_as_a_comment_on_it(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(4242)]
        res = self._dry()
        self.assertEqual((res["would_publish"], res["bug"]), ("comment", 4242))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.filed, [])

    def test_a_decline_comes_back_as_the_filer_returns_it(self):
        bugzilla_apply.config.get_agent_autofile.return_value = _cfg(enabled=False)
        res = self._dry()
        self.assertNotIn("would_publish", res)
        self.assertEqual((res["skipped"], res["dry_run"]), ("autofile disabled", True))

    def test_a_failed_venue_lookup_is_the_filers_decline(self):
        bugzilla_apply._open_bugs_for_signature.return_value = None
        res = self._dry()
        self.assertNotIn("would_publish", res)
        self.assertEqual(res["skipped"], "signature lookup failed; not risking a duplicate")
        self.assertEqual(self.writes, [])

    def test_every_write_primitive_stops_after_its_screening(self):
        token = bugzilla_apply._DRY_RUN.set(True)
        try:
            for call, action, bug, renders in (
                    (lambda: bugzilla_apply._create_bug({"summary": "s"}, "tok"),
                     "new_bug", None, True),
                    (lambda: bugzilla_apply._post_comment(7, "text", False, "tok"),
                     "comment", 7, True),
                    (lambda: bugzilla_apply._put_bug(8, {"comment": {"body": "b"}}, "tok"),
                     "comment", 8, True),
                    (lambda: bugzilla_apply._put_bug(9, {"flags": [{"name": "needinfo"}]}, "tok"),
                     "update", 9, False)):
                with self.subTest(action=action, bug=bug):
                    bugzilla_apply._check_rendered_links.reset_mock()
                    with self.assertRaises(bugzilla_apply._WouldPublish) as stop:
                        call()
                    self.assertEqual((stop.exception.action, stop.exception.bug), (action, bug))
                    # Rendering must be checked before the dry-run stop.
                    self.assertEqual(bugzilla_apply._check_rendered_links.called, renders)
            self.assertEqual(self.writes, [])
        finally:
            bugzilla_apply._DRY_RUN.reset(token)
        bugzilla_apply.links.screen_write.assert_called()
        bugzilla_apply.links.screen_fields.assert_called()

    def test_the_flag_is_cleared_however_the_dry_run_ends(self):
        # Both caught and escaping exceptions must leave subsequent real writes enabled.
        def _real_create_writes():
            bugzilla_apply._check_rendered_links.side_effect = None
            res = bugzilla_apply.autofile_bug("u-1", _INFO, {}, {"candidate": {"node": "n"}},
                                              "lead", 70)
            self.assertTrue(res["filed"])
            self.assertTrue(self.writes)
            self.writes.clear()

        bugzilla_apply._check_rendered_links.side_effect = \
            bugzilla_apply.links.LinkRefused("offsite link")
        res = self._dry()
        self.assertIn("bugzilla write failed", res["skipped"])
        self.assertNotIn("would_publish", res)
        # Return the error for later recording without changing the DB.
        bugzilla_apply.models.Dossier.record_filing_error.assert_not_called()
        self.assertIn("offsite link", res["filing_error"]["error"])
        self.assertFalse(bugzilla_apply._DRY_RUN.get())
        _real_create_writes()

        with mock.patch.object(bugzilla_apply.config, "autofile_product_held",
                               side_effect=RuntimeError("config broke")):
            with self.assertRaises(RuntimeError):
                self._dry()
        self.assertFalse(bugzilla_apply._DRY_RUN.get())
        _real_create_writes()

    def test_an_actionable_crash_below_the_floor_is_planned_pending_its_confirmation(self):
        dossier = {"candidate": {"node": "n"}}
        with mock.patch.object(report_bug, "fetch_signature_stats",
                               return_value=(True, {"count": 1, "installs": 1})):
            res = bugzilla_apply.autofile_bug("u-1", _INFO, {}, dossier, "actionable", 70,
                                              dry_run=True, floor_waiver="pending")
            self.assertEqual(res["would_publish"], "new_bug")
            res = bugzilla_apply.autofile_bug("u-1", _INFO, {}, dossier, "actionable", 70,
                                              dry_run=True)
            self.assertNotIn("would_publish", res)
            self.assertIn("below the actionable floor", res["skipped"])
        self.assertEqual(self.writes, [])

    def test_a_real_run_after_a_dry_run_writes(self):
        self._dry()
        res = bugzilla_apply.autofile_bug("u-1", _INFO, {}, {"candidate": {"node": "n"}},
                                          "lead", 70)
        self.assertTrue(res["filed"])
        self.assertTrue(self.writes)


class TestUnreachableState(_Base):
    def setUp(self):
        super().setUp()
        self.cfg = _cfg(
            unreachable_min_age_days=1095, unreachable_broken_cpu_rate=0.2,
            unreachable_broken_cpu_min_count=4, onset=cconfig.ONSET_DEFAULT)
        for name, value in (("fetch_signature_stats", (True, {"count": 50, "installs": 50})),
                            ("fetch_recent_channel_stats", {"release": {"installs": 50}}),
                            ("fetch_channel_onsets", {})):
            self.enterContext(mock.patch.object(report_bug, name, return_value=value))
        self.noise = self.enterContext(mock.patch.object(
            sigage, "hardware_noise", return_value=sigage.NO_HARDWARE_NOISE))

    @staticmethod
    def _dossier(origin="unreachable_unknown", age=1095, **corro):
        return {"candidate": {"node": "n"}, "verdict": {"state_origin": origin},
                "corroborations": {"signature_age_days_ever": age, **corro}}

    def _actionable(self, dossier, *, dry_run=False, planning=False, **overrides):
        bugzilla_apply.config.get_agent_autofile.return_value = self.cfg | overrides
        return bugzilla_apply.autofile_bug("u-1", _INFO, {}, dossier, "actionable", 70,
                                           dry_run=dry_run, planning=planning)

    def _set_cpu_reports(self, broken, reports):
        self.noise.return_value = {"broken_cpu_reports": broken, "reports": reports}

    def test_an_old_signature_without_a_suspect_declines(self):
        result = self._actionable(self._dossier())
        self.assertFalse(result["filed"])
        self.assertIn("1095 days ago", result["skipped"])
        self.assertEqual(self.created, [])
        self.noise.assert_not_called()

    def test_cpu_share_can_decline_either_unreachable_verdict(self):
        self._set_cpu_reports(4, 20)
        for origin, age in (("unreachable_unknown", 30), ("unreachable_suspect", None)):
            with self.subTest(origin=origin):
                result = self._actionable(self._dossier(origin, age))
                self.assertFalse(result["filed"])
                self.assertIn("4 (20%) of the signature's 20 reports", result["skipped"])
                self.assertIn("all channels", result["skipped"])
        self.assertEqual(self.created, [])
        self.noise.assert_called_with(_INFO["signature"], product=_INFO["product"],
                                      channel=None, days=182, include_bit_flips=False)

    def test_age_alone_requires_an_old_signature_and_no_suspect(self):
        for origin, age in (("unreachable_unknown", 1094), ("unreachable_unknown", None),
                            ("unreachable_suspect", 1095)):
            with self.subTest(origin=origin, age=age):
                self.assertTrue(self._actionable(self._dossier(origin, age))["filed"])

    def test_a_small_signature_mostly_on_raptor_lake_declines(self):
        self._set_cpu_reports(4, 5)
        result = self._actionable(self._dossier(age=54))
        self.assertFalse(result["filed"])
        self.assertIn("4 (80%) of the signature's 5 reports", result["skipped"])

    def test_cpu_evidence_requires_both_the_share_and_the_raptor_count(self):
        for broken, reports in ((3, 4), (99, 500), (None, None)):
            with self.subTest(broken=broken, reports=reports):
                self._set_cpu_reports(broken, reports)
                result = self._actionable(self._dossier(age=30))
                self.assertTrue(result["filed"], result)

    def test_ineligible_verdicts_and_disabled_rules_skip_the_lookup(self):
        for origin, overrides in (
                ("reachable", {}), (None, {}),
                ("unreachable_unknown", {"unreachable_min_age_days": None,
                                         "unreachable_broken_cpu_rate": None})):
            with self.subTest(origin=origin):
                result = self._actionable(self._dossier(origin), **overrides)
                self.assertTrue(result["filed"], result)
        self.noise.assert_not_called()

    def test_regression_evidence_spares_either_arm(self):
        for age in (1095, 30):
            for corro in ({"frequency_regression": True},
                          {"actionable_origin_age": {"days_before_build": 3,
                                                     "predates_signature": True}}):
                with self.subTest(age=age, corroborations=corro):
                    result = self._actionable(self._dossier(age=age, **corro))
                    self.assertTrue(result["filed"], result)
        self.noise.assert_not_called()

    def test_a_rise_or_unknown_population_spares_either_arm(self):
        self._set_cpu_reports(10, 40)
        rising = {"beta": {"reports": 20, "installs": 10, "busiest_day": 1}}
        for name, value in (("fetch_channel_onsets", rising),
                            ("fetch_channel_onsets", None),
                            ("fetch_recent_channel_stats", None)):
            with mock.patch.object(report_bug, name, return_value=value):
                for age in (1095, 30):
                    with self.subTest(age=age, lookup=name, result=value):
                        result = self._actionable(self._dossier(age=age))
                        self.assertTrue(result["filed"], result)

    def test_counts_below_the_onset_threshold_skip_the_onset_lookup(self):
        with mock.patch.object(report_bug, "fetch_recent_channel_stats",
                               return_value={"release": {"installs": 4}}):
            self.assertFalse(self._actionable(self._dossier())["filed"])
        report_bug.fetch_channel_onsets.assert_not_called()

    def test_confirmation_can_revisit_a_decline_and_final_dry_run_matches_filing(self):
        self._set_cpu_reports(10, 40)
        for age in (1095, 30):
            with self.subTest(age=age):
                dossier = self._dossier(age=age)
                with mock.patch.object(
                        bugzilla_apply, "_create_bug",
                        side_effect=lambda *_: bugzilla_apply._stop_if_dry_run("new_bug")):
                    plan = self._actionable(dossier, planning=True)
                    self.assertEqual(plan.get("would_publish"), "new_bug", plan)
                result = self._actionable(dossier)
                self.assertFalse(result["filed"])
                final = self._actionable(dossier, dry_run=True)
                self.assertEqual(final, dict(result, dry_run=True))
        self.assertEqual(self.created, [])


class TestDuplicates(_Base):
    def test_existing_open_bug_gets_a_comment_not_a_duplicate(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(12345)]
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual((res["bug"], res["mode"]), (12345, "comment_on_existing"))
        self.assertEqual(self.created, [])
        self.assertEqual(self.comments, [(12345, "the whole bug opener")])
        self.assertEqual(self.puts[0][0], 12345)

    def test_a_comment_gets_the_comment_footer_and_a_new_bug_keeps_its_own(self):
        opener = "the whole bug opener\n\n" + report_bug._provenance("nightly")
        report_bug.build_bug_preview.return_value = dict(_PREVIEW, comment=opener)
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(12345)]
        self._file()
        self.assertEqual(self.comments[0][1],
                         "the whole bug opener\n\n" + report_bug._comment_provenance("nightly"))
        bugzilla_apply._open_bugs_for_signature.return_value = []
        self._file()
        self.assertEqual(self.created[0]["description"], opener)

    def test_the_oldest_open_bug_is_preferred(self):
        # With several open bugs for one signature the earliest is the canonical one.
        # Newest-first would prefer a recent duplicate — possibly one we filed ourselves.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1990812), _bug(2060922)]
        res = self._file()
        self.assertEqual(res["bug"], 1990812)

    def test_a_failed_lookup_skips_rather_than_risking_a_duplicate(self):
        # `_open_bugs_for_signature` returns None on a network failure. A missed filing is
        # recoverable; a duplicate on BMO is not.
        bugzilla_apply._open_bugs_for_signature.return_value = None
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertIn("not risking a duplicate", res["skipped"])
        self.assertEqual(self.created, [])
        self.assertEqual(self.comments, [])

    def test_comment_on_existing_off_skips_it_does_not_file_anyway(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(12345)]
        res = self._file(comment_on_existing=False)
        self.assertFalse(res["filed"])
        self.assertEqual(self.created, [])
        self.assertEqual(self.comments, [])

    def test_comment_on_existing_off_still_skips_a_bug_that_predates_the_cause(self):
        # The kill-switch keeps its plain meaning — "an open bug exists, do not write" — even
        # once the age rule would have filed a new bug. Someone who turns it off is asking for
        # no writes, not for a different kind of write.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        res = self._file(comment_on_existing=False)
        self.assertFalse(res["filed"])
        self.assertEqual((self.created, self.comments), ([], []))


class TestNeverTwiceOnOneBug(_Base):
    """Bug 2062934 collected two identical analyses 80 seconds apart, from two crashes on the
    SAME machine whose stacks differed only by six frames of recursion depth. Three of the 31
    bugs we have commented on carry a second wall of text; in two of them the bug was one we
    had just filed ourselves."""

    def _prior(self, uuid="u-0"):
        bugzilla_apply.models.Dossier.already_commented.return_value = {"uuid": uuid}

    def test_a_bug_that_already_carries_our_analysis_gets_no_second_comment(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1234)]
        self._prior()
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertIn("already commented on bug 1234", res["skipped"])
        self.assertEqual(self.comments, [])

    def test_it_does_not_fall_through_to_filing_a_duplicate(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1234)]
        self._prior()
        self._file()
        self.assertEqual(self.created, [])
        self.assertEqual(self.filed, [])

    def test_the_bug_and_the_earlier_crash_are_reported_back(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1234)]
        self._prior("u-earlier")
        res = self._file()
        self.assertEqual(res["bug"], 1234)
        self.assertEqual(res["prior_comment"], {"uuid": "u-earlier"})

    def test_the_question_is_asked_about_the_chosen_venue_and_this_signature(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1234)]
        self._file()
        bugzilla_apply.models.Dossier.already_commented.assert_called_with(1234, "Foo::Bar")

    def test_a_lookup_failure_produces_silence_not_a_duplicate(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1234)]
        bugzilla_apply.models.Dossier.already_commented.return_value = {
            "skipped": "prior-comment lookup failed"}
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(self.comments, [])
        self.assertEqual(self.created, [])

    def test_a_new_bug_is_never_blocked_by_it(self):
        # No open bug -> no venue -> the gate has nothing to ask about, and must not fire.
        bugzilla_apply._open_bugs_for_signature.return_value = []
        self._prior()
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["mode"], "new_bug")

    def test_the_first_comment_on_a_bug_still_goes_through(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1234)]
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["mode"], "comment_on_existing")
        self.assertEqual(self.comments, [(1234, "the whole bug opener")])


class TestOtherApplications(_Base):
    """Every application built on mozilla-central shares our signatures; none of them shares
    our crashes.

    Crash 05381864 (Firefox nightly 155, `mozilla::ipc::FatalError | ... |
    nsDocShellLoadState::nsDocShellLoadState`) had exactly ONE open bug anywhere on BMO for its
    signature: 2057980, `MailNews Core :: Networking: Exchange`, a Thunderbird 153 crash
    triggered by a proprietary Exchange add-on, filed 16 days before the suspected regressor
    landed — so the age rule accepted it and the regression was reported into a Thunderbird bug,
    needinfo included."""

    def test_the_venue_search_receives_the_product_without_a_family(self):
        bugzilla_apply.autofile_bug("u-1", dict(_INFO, product="Fenix"), {}, {"candidate": {"node": "n"}},
                                    "lead", 70)
        self.assertEqual(bugzilla_apply._open_bugs_for_signature.call_args.kwargs["product"], "Fenix")

    def test_a_thunderbird_bug_is_not_a_venue_for_a_firefox_crash(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2057980, product="MailNews Core")]
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (999, "new_bug"))
        self.assertEqual(self.comments, [])
        self.assertEqual(res["other_app_bugs"], [2057980])

    def _one(self, bug):
        """One filing against a single open bug, from a clean slate."""
        for recorded in (self.created, self.comments, self.puts, self.filed):
            recorded.clear()
        bugzilla_apply._open_bugs_for_signature.return_value = [bug]
        return self._file()

    def test_every_other_gecko_application_is_excluded(self):
        for product in ("Thunderbird", "MailNews Core", "Calendar", "Chat Core", "SeaMonkey"):
            with self.subTest(product=product):
                self.assertEqual(self._one(_bug(2057980, product=product))["mode"], "new_bug")
                self.assertEqual(self.comments, [])

    def test_a_firefox_side_bug_still_gets_the_comment(self):
        # The whole Firefox side is defined by exclusion, so anything not named as another
        # application's remains a venue — Core here, but equally Toolkit, GeckoView, NSS.
        #
        # ``Firefox for Android`` is here because the ``Fenix`` subTest is VACUOUS: BMO has no
        # product of that name (2026-08-21, ``/rest/product?names=Fenix`` -> ``{"products":[]}``,
        # and absent from all 194 products ``?type=accessible`` returns —
        # spike/other_app_products/bmo_products.json). It is only a search alias: ``?product=
        # Fenix`` returned 21,891 bugs and every one of them reads ``product: "Firefox for
        # Android"``. So the string BMO can actually send was asserted nowhere, and "Fenix is
        # deliberately pinned to the Firefox side" was pinned by nothing.
        for product in ("Core", "Firefox", "Toolkit", "GeckoView", "Fenix",
                        "Firefox for Android"):
            with self.subTest(product=product):
                res = self._one(_bug(12345, product=product))
                self.assertEqual((res["bug"], res["mode"]), (12345, "comment_on_existing"))
                self.assertNotIn("other_app_bugs", res)

    def test_a_bug_with_no_product_is_still_a_venue(self):
        # Only a positively identified foreign product may cost a bug its venue: every default
        # in the filer is to comment, and an include_fields change must not silently start
        # filing duplicates.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(12345, product=None)]
        self.assertEqual(self._file()["mode"], "comment_on_existing")

    def test_the_new_bug_cross_references_what_it_filed_past(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2057980, product="MailNews Core")]
        with mock.patch("crashclouseau.report_bug.build_bug_preview",
                        side_effect=lambda *a, **kw: dict(_PREVIEW, other=kw["other_app_bugs"])
                        ) as preview:
            self._file()
        self.assertEqual([b["id"] for b in preview.call_args.kwargs["other_app_bugs"]],
                         [2057980])

    def test_a_comment_venue_needs_no_cross_reference(self):
        # Both an old Thunderbird bug and a usable Core one: we comment on ours and the filed
        # bug that would have explained itself does not exist.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2057980, product="MailNews Core"), _bug(12345, product="Core")]
        with mock.patch("crashclouseau.report_bug.build_bug_preview",
                        return_value=_PREVIEW) as preview:
            res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (12345, "comment_on_existing"))
        self.assertIsNone(preview.call_args.kwargs["other_app_bugs"])

    def test_comment_on_existing_off_is_not_tripped_by_another_application(self):
        # The kill-switch means "an open bug exists, do not write". Somebody else's open bug is
        # not one, and counting it would have turned this fix into a silently unfiled crash.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2057980, product="MailNews Core")]
        res = self._file(comment_on_existing=False)
        self.assertTrue(res["filed"])
        self.assertEqual(res["mode"], "new_bug")

    def test_the_split_is_keyed_on_the_crashing_application(self):
        # Symmetric by construction: a product is foreign to every application but its own.
        tb = _bug(2057980, product="MailNews Core")
        self.assertEqual(bugzilla_apply._split_by_application([tb], "Firefox"), ([], [tb]))
        self.assertEqual(bugzilla_apply._split_by_application([tb], "Thunderbird"), ([tb], []))
        # An unknown crash product exempts nobody — a missing product cannot switch this off.
        self.assertEqual(bugzilla_apply._split_by_application([tb], None), ([], [tb]))


# A dossier that can NAME its bucket: the model's own `verdict.title`. On a signature an open
# `[meta]` holds this is what turns "a second catch-all" into a bucket bug.
_TITLED = {"candidate": {"node": "n"},
           "verdict": {"title": "SuggestStore::ingest blocks BgIOThreadPool shutdown inside "
                                "viaduct::Client::send_sync"}}


class TestMetaBugsMakeBucketBugs(_Base):
    """A `[meta]` bug on the signature means the signature is a CATCH-ALL: every cause under one
    main-thread wait shares it, and the tracker exists so each cause gets its own bug, without
    the signature, blocking it (:jstutte, bugs 2073349 c1 and 2069191 c5, 2026-09-18). The filer
    used to call the tracker "not a venue" and file a signature-titled bug beside it -- 2073349
    and 2069191 are what that looks like. Now the tracker is not a venue AND the new bug is a
    BUCKET bug, or nothing. On the top 200 nightly signatures the oldest open same-application bug
    is a meta for 9/200 (four trackers: 1279293, 1472062, 858032, 1588498), all carrying the
    `meta` KEYWORD."""

    def test_a_meta_tracker_is_not_a_venue_and_the_new_bug_is_a_bucket(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1279293, "2016-06-09T00:00:00Z", keywords=["crash", "meta", "topcrash"])]
        res = self._file(dossier=_TITLED)
        self.assertEqual((res["bug"], res["mode"]), (999, "new_bug"))
        self.assertEqual(self.comments, [])
        self.assertEqual(res["meta_bugs"], [1279293])
        # The preview mock stands in for the bucket shape; the filer records the title it posts.
        self.assertEqual(res.get("bucket_title"), None)

    def test_without_a_bucket_to_name_nothing_is_filed(self):
        # THE 2073349 / 2069191 CASE. A verdict with no `title`, no awaited work and no mechanism
        # sentence can only be filed as `Crash in [@ sig]` beside the tracker -- so it is not.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1279293, keywords=["meta"])]
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(res["bug"], 1279293)
        self.assertEqual(res["meta_bugs"], [1279293])
        self.assertIn("held by [meta] bug 1279293", res["skipped"])
        self.assertIn("second catch-all", res["skipped"])
        self.assertEqual((self.created, self.comments), ([], []))

    def test_the_new_bug_is_built_with_the_tracker(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1279293, keywords=["meta"])]
        with mock.patch("crashclouseau.report_bug.build_bug_preview",
                        return_value=_PREVIEW) as preview:
            self._file(dossier=_TITLED)
        self.assertEqual([b["id"] for b in preview.call_args.kwargs["meta_bugs"]], [1279293])

    def test_a_normal_crash_bug_is_untouched(self):
        # The cost side: this must not cost a single ordinary venue. None of the 10 top-200
        # signatures where commenting is right, and none of the 6 venues we have accepted, is
        # a meta.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1798397, keywords=["crash", "topcrash"])]
        self.assertEqual(self._file()["mode"], "comment_on_existing")

    def test_a_usable_bug_beside_a_tracker_still_gets_the_comment(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1279293, keywords=["meta"]), _bug(2061999)]
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (2061999, "comment_on_existing"))
        self.assertEqual(self.created, [])

    def test_the_kill_switch_is_not_tripped_by_a_tracker(self):
        # Same reading as another application's bug: "an open bug exists, do not write" means
        # an open bug we could have written IN. A bucket bug is still filed under `skip`.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1279293, keywords=["meta"])]
        res = self._file(dossier=_TITLED, comment_on_existing=False)
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))

    def test_one_bug_per_bucket_not_per_signature(self):
        # Our earlier filing on this signature was bucket A (the awaited thread's key, recorded
        # on the filing). A crash in bucket B files; a crash in bucket A, or one whose bucket is
        # unknown, stops at "already filed" exactly as before.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1866944, keywords=["meta"])]
        bugzilla_apply.models.Dossier.already_filed_for_signature.return_value = {
            "bug": 2071528, "uuid": "u-0",
            "bucket": "CoCreateInstance | mozilla::widget::WinAudioSession::Start"}
        other = {**_TITLED, "corroborations": {"hang_awaited_work": {
            "bucket": "viaduct::client::Client::send_sync | viaduct::Request::send"}}}
        res = self._file(dossier=other, comment_on_existing=False)
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"), res)
        bugzilla_apply.models.Dossier.already_filed_for_signature.assert_any_call(
            _INFO["signature"],
            bucket="viaduct::client::Client::send_sync | viaduct::Request::send",
            bucket_title=_TITLED["verdict"]["title"],
        )
        same = {**_TITLED, "corroborations": {"hang_awaited_work": {
            "bucket": "CoCreateInstance | mozilla::widget::WinAudioSession::Start"}}}
        res = self._file(dossier=same, comment_on_existing=False)
        self.assertFalse(res["filed"])
        self.assertIn("already filed bug 2071528", res["skipped"])
        res = self._file(dossier=_TITLED, comment_on_existing=False)
        self.assertFalse(res["filed"], "an unknown bucket reads as the same bucket")
        # And with no tracker on the signature the bucket changes nothing: one bug per signature.
        bugzilla_apply._open_bugs_for_signature.return_value = []
        res = self._file(dossier=other, comment_on_existing=False)
        self.assertFalse(res["filed"])

    def test_the_split_reads_the_keyword_not_the_summary(self):
        # All four measured trackers carry the keyword; the "[meta]" prefix is a convention.
        meta = _bug(1, keywords=["crash", "meta"])
        plain = _bug(2, keywords=["crash"])
        self.assertEqual(bugzilla_apply._split_out_metas([meta, plain]), ([plain], [meta]))
        self.assertEqual(bugzilla_apply._split_out_metas([]), ([], []))
        self.assertEqual(bugzilla_apply._split_out_metas(None), ([], []))
        self.assertEqual(bugzilla_apply._split_out_metas([{"id": 3}]), ([{"id": 3}], []))


class TestTheLookupCarriesTheProduct(unittest.TestCase):
    """The venue filter is blind unless BMO is asked for the product, the keywords and the
    regressor, and that request is the one place they can be lost. A field the search does not
    request comes back absent and its rule becomes a silent no-op — which is how ``blocks`` and
    ``regressed_by`` were dead for weeks on the write side."""

    def test_the_search_asks_for_it_and_the_rows_carry_it(self):
        params = []

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"bugs": [{"id": 2057980, "product": "MailNews Core",
                                  "summary": "Crash in [@ mozilla::ipc::FatalError | Foo::Bar]",
                                  "keywords": ["crash", "meta"],
                                  "cf_crash_signature": "",
                                  "creation_time": "2026-07-27T07:40:41Z"}]}

        def fake_get(url, **kw):
            params.append(kw.get("params"))
            return _Resp()

        with mock.patch.object(bugzilla_apply.net, "get", side_effect=fake_get):
            rows = bugzilla_apply._open_bugs_for_signature("mozilla::ipc::FatalError | Foo::Bar")
        for field in ("product", "keywords", "cf_crash_signature", "regressed_by"):
            self.assertIn(field, params[0]["include_fields"])
        # `regressed_by` absent from the answer is an empty list, not a `None`: the gate reads
        # it as "nobody has named a cause", which is what an absent field means here.
        self.assertEqual(rows, [{"id": 2057980, "product": "MailNews Core",
                                 "keywords": ["crash", "meta"], "regressed_by": [],
                                 "creation_time": "2026-07-27T07:40:41Z",
                                 "summary_only": True}])

    def test_a_named_regressor_reaches_the_row(self):
        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"bugs": [{"id": 2068006, "product": "Core",
                                  "cf_crash_signature": "[@ sig]",
                                  "regressed_by": [2056841]}]}

        with mock.patch.object(bugzilla_apply.net, "get", side_effect=lambda u, **kw: _Resp()):
            rows = bugzilla_apply._open_bugs_for_signature("sig")
        self.assertEqual(rows[0]["regressed_by"], [2056841])

    def test_the_summary_clause_is_ungated_and_asks_for_the_bracketed_form(self):
        # No `_is_specific_signature` any more: `memcpy` gets a summary clause too, and it is
        # `[@ memcpy` rather than `memcpy`, which is 1 open bug today instead of 26.
        params = []

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"bugs": []}

        def fake_get(url, **kw):
            params.append(kw["params"])
            return _Resp()

        with mock.patch.object(bugzilla_apply.net, "get", side_effect=fake_get):
            bugzilla_apply._open_bugs_for_signature("memcpy")
        self.assertEqual(params[0]["f2"], "short_desc")
        self.assertEqual(params[0]["v2"], "[@ memcpy")
        self.assertEqual(params[0]["j_top"], "OR")

    def test_a_row_matched_only_by_the_summary_prefix_is_dropped(self):
        # BMO's substring is a prefix here, so the OR can return a bug whose summary carries a
        # LONGER signature. The summaries below are real (bug 1996736 and bug 2059617, both on
        # `mozilla::widget::WlLogHandler`); 1996736's EMPTY `cf_crash_signature` is NOT — the
        # real bug carries the longer signature there too, so the lookup keeps it through the
        # cf branch. That is the whole finding about this filter: on the 200-signature panel it
        # changes the keep-set for 0, and the row shape it drops is one the panel never
        # produced. Pinned here so a future prefix widening cannot pass unnoticed.
        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"bugs": [
                    {"id": 1996736, "product": "Core", "creation_time": "2025-10-28T00:41:07Z",
                     "keywords": [], "cf_crash_signature": "",
                     "summary": "Crash in [@ mozilla::widget::WlLogHandler_UnknownObject]"},
                    {"id": 2059617, "product": "Core", "creation_time": "2026-07-31T02:05:19Z",
                     "keywords": [], "cf_crash_signature": "",
                     "summary": "Crash in [@ mozilla::widget::WlLogHandler] (kde) "
                                "xdg_session_v1#76: error 1: the specified toplevel id is "
                                "already used"},
                ]}

        with mock.patch.object(bugzilla_apply.net, "get", return_value=_Resp()):
            rows = bugzilla_apply._open_bugs_for_signature("mozilla::widget::WlLogHandler")
        self.assertEqual([r["id"] for r in rows], [2059617])

    def test_a_row_without_the_signature_field_is_marked_summary_only(self):
        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"bugs": [
                    {"id": 1331366, "product": "Toolkit", "cf_crash_signature": "",
                     "summary": "telemetry/tests/unit/test_ChildScalars.js | application "
                                "crashed [@ mozilla::jni::GetEnvForThread]"},
                    {"id": 1345895, "product": "Core",
                     "cf_crash_signature": "[@ mozilla::jni::GetEnvForThread]",
                     "summary": "Crash in [@ mozilla::jni::GetEnvForThread]"},
                ]}

        with mock.patch.object(bugzilla_apply.net, "get", return_value=_Resp()):
            rows = bugzilla_apply._open_bugs_for_signature("mozilla::jni::GetEnvForThread")
        self.assertEqual([(r["id"], r.get("summary_only")) for r in rows],
                         [(1331366, True), (1345895, None)])

    def test_a_duplicate_into_the_bug_clears_the_mark(self):
        rows = bugzilla_apply._merge_duplicate_targets(
            [{"id": 7, "summary_only": True}], [{"id": 7, "via_duplicates": [8]}])
        self.assertEqual(rows, [{"id": 7, "via_duplicates": [8]}])


class TestSummaryOnlyVenue(_Base):
    """Skip summary-only venues unless they are the regressor bug."""

    def test_it_is_not_commented_on_and_nothing_is_filed(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            dict(_bug(1331366), summary_only=True)]
        res = self._file()
        self.assertEqual((res["filed"], res["bug"], res["summary_only"]),
                         (False, 1331366, True))
        self.assertIn("only in its summary", res["skipped"])
        self.assertEqual((self.comments, self.created, self.puts), ([], [], []))

    def test_a_bug_carrying_the_field_is_preferred(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            dict(_bug(1331366), summary_only=True), _bug(2061999)]
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (2061999, "comment_on_existing"))

    def test_the_regressor_bug_itself_still_gets_the_comment(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            dict(_bug(1331366), summary_only=True)]
        res = self._file(dossier={"candidate": {"node": "n", "bug": 1331366}})
        self.assertEqual((res["bug"], res["mode"]), (1331366, "comment_on_existing"))


def _judge(test, verdicts):
    """Mock verdicts by bug ID; return ``None`` for unlisted bugs."""
    from crashclouseau.agent import venue_judge

    def check(bug_id, draft, cfg):
        v = verdicts.get(bug_id)
        return {"verdict": v, "reason": "reason {}".format(bug_id), "cost_usd": 0.1} if v else None

    p = mock.patch.object(venue_judge, "check", side_effect=check)
    test.addCleanup(p.stop)
    return p.start()


class TestADifferentDefect(_Base):
    def test_the_only_venue_gets_a_new_bug_that_names_it(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2061999)]
        judge = _judge(self, {2061999: "different"})
        res = self._file()
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))
        self.assertEqual(res["different_defect"], [{"bug": 2061999, "reason": "reason 2061999"}])
        self.assertEqual((self.comments, len(self.created)), ([], 1))
        self.assertEqual(report_bug.build_bug_preview.call_args.kwargs["different_defect"],
                         res["different_defect"])
        judge.assert_called_once_with(2061999, "the whole bug opener", mock.ANY)

    def test_the_next_venue_gets_the_comment(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2061999, "2026-08-08T00:00:00Z"), _bug(2062000, "2026-08-09T00:00:00Z")]
        _judge(self, {2061999: "different", 2062000: "same"})
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (2062000, "comment_on_existing"))
        self.assertEqual([b for b, _ in self.comments], [2062000])
        self.assertEqual([d["bug"] for d in res["different_defect"]], [2061999])

    def test_no_verdict_keeps_the_comment(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2061999)]
        _judge(self, {})
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (2061999, "comment_on_existing"))
        self.assertNotIn("different_defect", res)

    def test_the_kill_switch(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2061999)]
        judge = _judge(self, {2061999: "different"})
        with mock.patch.object(bugzilla_apply.config, "get_agent_venue_judge",
                               return_value=dict(cconfig.get_agent_venue_judge(), enabled=False)):
            res = self._file()
        self.assertEqual(res["mode"], "comment_on_existing")
        judge.assert_not_called()

    def test_at_most_max_venues_are_rejected(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2061999, "2026-08-08T00:00:00Z"), _bug(2062000, "2026-08-09T00:00:00Z")]
        _judge(self, {2061999: "different", 2062000: "different"})
        with mock.patch.object(bugzilla_apply.config, "get_agent_venue_judge",
                               return_value=dict(cconfig.get_agent_venue_judge(), max_venues=1)):
            res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (2062000, "comment_on_existing"))

    def test_a_skip_channel_files_past_a_different_defect(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2061999)]
        _judge(self, {2061999: "different"})
        res = self._file(comment_on_existing="skip")
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))
        self.assertEqual([d["bug"] for d in res["different_defect"]], [2061999])

    def _incomplete_fix_without_a_candidate(self):
        fix = {"id": 2063678, "node": "bbdaf4e3b2c2", "pushdate": _LANDED, "product": "Core",
               "component": "General", "assigned_to": "", "resolved": "2026-08-19T21:27:05Z"}
        p = mock.patch.object(bugzilla_apply, "_incomplete_fix_bug", return_value=fix)
        p.start()
        self.addCleanup(p.stop)
        report_bug.build_bug_preview.side_effect = (
            lambda *a, **kw: dict(_PREVIEW) if kw.get("incomplete_fix") else None)
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2061999)]
        return _judge(self, {2061999: "different"})

    def test_an_incomplete_fix_on_a_skip_channel_is_judged(self):
        judge = self._incomplete_fix_without_a_candidate()
        res = self._file(verdict="abstain", confidence=25, dossier={"verdict": {}},
                         comment_on_existing="skip")
        judge.assert_called_once_with(2061999, "the whole bug opener", mock.ANY)
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))
        self.assertEqual([d["bug"] for d in res["different_defect"]], [2061999])

    def test_an_incomplete_fix_on_a_comment_channel_is_judged(self):
        judge = self._incomplete_fix_without_a_candidate()
        res = self._file(verdict="abstain", confidence=25, dossier={"verdict": {}})
        judge.assert_called_once_with(2061999, "the whole bug opener", mock.ANY)
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))
        self.assertEqual(self.comments, [])

    def test_a_skip_channel_still_skips_the_same_defect(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2061999), _bug(2062000)]
        _judge(self, {2061999: "different", 2062000: "same"})
        res = self._file(comment_on_existing="skip")
        self.assertEqual((res["filed"], res["bug"]), (False, 2062000))
        self.assertEqual(res["skipped"], "open bug 2062000 exists")
        self.assertEqual([d["bug"] for d in res["different_defect"]], [2061999])
        self.assertEqual(self.created, [])


class TestTheDifferentDefectNote(unittest.TestCase):
    def test_one_bug(self):
        self.assertEqual(
            report_bug.build_different_defect_note([{"bug": 7, "reason": "A test failure."}]),
            "Filed as a new bug rather than a comment on bug 7: it is open on this signature "
            "but appears to track a different defect.\n- Bug 7: A test failure.\n"
            "Please duplicate if that is wrong.")

    def test_two_bugs_and_a_dropped_reason(self):
        note = report_bug.build_different_defect_note(
            [{"bug": 7, "reason": ""}, {"bug": 8, "reason": "Another caller."}])
        self.assertTrue(note.startswith("Filed as a new bug rather than a comment on bug 7, "
                                        "bug 8: they are open on this signature but appear"))
        self.assertNotIn("- Bug 7", note)
        self.assertIn("- Bug 8: Another caller.", note)
        self.assertEqual(report_bug.build_different_defect_note(None), "")


class TestBugPredatesTheCause(_Base):
    def test_an_open_bug_older_than_the_regressor_gets_a_new_bug(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["mode"], "new_bug")
        self.assertEqual(res["predating_bugs"], [1798397])
        self.assertEqual(self.comments, [])
        self.assertEqual(len(self.created), 1)

    def test_the_new_bug_says_why_it_is_not_a_comment(self):
        # An unexplained second bug on a live signature reads as a broken deduplicator; the
        # triager who might duplicate it needs the reasoning in front of them.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        with mock.patch("crashclouseau.report_bug.build_bug_preview",
                        side_effect=lambda *a, **kw: dict(_PREVIEW, related=kw["related_bugs"])
                        ) as preview:
            self._file()
        self.assertEqual(preview.call_args.kwargs["related_bugs"], [1798397])

    def test_a_bug_filed_after_the_regressor_still_gets_the_comment(self):
        # The real counter-case: bug 2060924 was filed 2026-08-05 for a changeset that landed
        # 2026-07-27, and commenting there was right. A rule that flipped this one too would
        # be filing a duplicate every time a crash recurs.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2060924, "2026-08-05T16:09:09Z")]
        bugzilla_apply._candidate_landed.return_value = datetime(
            2026, 7, 27, 8, 17, 24, tzinfo=timezone.utc)
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (2060924, "comment_on_existing"))
        self.assertEqual(self.created, [])

    def test_a_bug_filed_just_before_the_regressor_is_within_the_slack(self):
        # 30 days of slack: a bug filed around the time the regressor landed is plausibly
        # about it, and a hair-trigger here trades a buried report for a duplicate.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(2060924, "2026-07-20T00:00:00Z")]
        bugzilla_apply._candidate_landed.return_value = _LANDED     # 18 days later
        self.assertEqual(self._file()["mode"], "comment_on_existing")

    def test_a_usable_recent_bug_beats_an_ancient_one_and_no_third_bug_is_filed(self):
        # Oldest-first is only a tie-break among bugs that could be about this crash. With a
        # 2022 bug and one we filed last week both open, the answer is last week's.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1798397, _OLD), _bug(2061999, "2026-08-08T00:00:00Z")]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (2061999, "comment_on_existing"))
        self.assertNotIn("predating_bugs", res)
        self.assertEqual(self.created, [])

    def test_an_unresolved_landing_date_refuses_every_venue(self):
        # hg unreachable — in practice `sigage.json_rev`'s NEGATIVE cache serving a `{}` that a
        # single earlier 406 put there. This used to comment on the oldest open bug. Measured
        # over the top 200 nightly signatures, that lands somewhere DIFFERENT from the dated
        # answer for 96 of the 102 signatures with an open bug (94.1%), median venue age 1022
        # days; on the 52 real filings it produced 5 hg-blind comments of which 4 were wrong.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = None
        res = self._file()
        self.assertEqual(res["mode"], "new_bug")
        self.assertEqual(self.comments, [])

    def test_an_unresolved_landing_date_files_past_a_bug_it_could_have_commented_on(self):
        # The COST side, named: bug 2061546 and nine others on the 200-signature panel are open
        # bugs a two-day-old regressor SHOULD have commented on (10/102 = 9.8%, CI 5.4-17.1).
        # Blind, we file a new bug there instead — a duplicate that names what it duplicated,
        # which is the 9.6x cheaper of the two errors, not a free one.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2061546, _RECENT)]
        bugzilla_apply._candidate_landed.return_value = None
        res = self._file()
        self.assertEqual((res["mode"], res["predating_bugs"]), ("new_bug", [2061546]))
        self.assertTrue(res["venue_landing_unresolved"])

    def test_it_never_skips_silently_when_the_date_is_unknown(self):
        # Fail-closed must route into the file-new path, not into the "do not risk a duplicate"
        # skip: the analysis is already paid for and a hg blip is not evidence about the crash.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = None
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(len(self.created), 1)

    def test_the_new_bug_says_the_date_was_unknown_not_that_the_bug_predates(self):
        # The jstutte/2065373 defect exactly: the ordinary wording asserts the open bugs "were
        # filed before the changeset above landed", which is the one thing this run could not
        # check. The preview gets told which sentence to write.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = None
        with mock.patch("crashclouseau.report_bug.build_bug_preview",
                        return_value=_PREVIEW) as preview:
            self._file()
        self.assertEqual(preview.call_args.kwargs["related_bugs"], [1798397])
        self.assertTrue(preview.call_args.kwargs["landing_unresolved"])

    def test_a_dated_filing_does_not_claim_the_date_was_unknown(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        with mock.patch("crashclouseau.report_bug.build_bug_preview",
                        return_value=_PREVIEW) as preview:
            res = self._file()
        self.assertFalse(preview.call_args.kwargs["landing_unresolved"])
        self.assertNotIn("venue_landing_unresolved", res)

    def test_the_regressors_own_bug_still_wins_with_no_date_at_all(self):
        # THE COUNTER-EXAMPLE. Filing 2060922 / bug 1990812: the candidate `e6335c6fffd3` is
        # "Bug 1990812 - handle the case where switching the decoder state machine fails due to
        # shutdown". The shortcut is above the date logic, so fail-closed must not reach it —
        # replayed at that filing's reconstructed BMO state, shipped and repaired both answer
        # 1990812 with the date AND without it.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1990812, "2025-09-25T13:46:32Z")]
        bugzilla_apply._candidate_landed.return_value = None
        res = bugzilla_apply.autofile_bug(
            "u-1", _INFO, {}, {"candidate": {"node": "e6335c6fffd3", "bug": 1990812}},
            "lead", 70)
        self.assertEqual((res["bug"], res["mode"]), (1990812, "comment_on_existing"))
        self.assertEqual(self.created, [])

    def test_a_bug_filed_long_before_the_cause_is_still_a_venue(self):
        # THE KILL. Bug 1830323, `Crash in [@ mozilla::EbmlComposer::WriteSimpleBlock]`,
        # ASSIGNED, created 2023-04-27; we commented there on 2026-08-20 with candidate
        # 7dfc286be921, which landed 2021-02-11 — 805 days BEFORE the bug existed. Same
        # signature, still open and owned: the right venue. Every two-sided bound tried
        # (+/-30, +/-90, +/-180, +/-365) eats it, and n=1 is no panel to fit one on.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1830323, "2023-04-27T14:42:50Z")]
        bugzilla_apply._candidate_landed.return_value = datetime(
            2021, 2, 11, tzinfo=timezone.utc)
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (1830323, "comment_on_existing"))

    def test_an_unusable_creation_time_changes_nothing(self):
        # BMO did not return the field, or returned something unparseable. Same rule: fail
        # toward commenting.
        for created in (None, "", "not a date"):
            with self.subTest(created=created):
                self.setUp()
                bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, created)]
                bugzilla_apply._candidate_landed.return_value = _LANDED
                self.assertEqual(self._file()["mode"], "comment_on_existing")

    def test_the_regressors_own_bug_is_the_venue_whatever_the_dates_say(self):
        # Crash b66819b5: the candidate `e6335c6fffd3` is literally "Bug 1990812 - handle the
        # case where switching the decoder state machine fails due to shutdown", and 1990812
        # was open for this signature. On creation time alone (filed 2025-09-25, candidate
        # landed 2025-10-26) it missed the window by ONE day and we would have filed the
        # near-duplicate that `_open_bugs_for_signature` was fixed to prevent.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1990812, "2025-09-25T13:46:32Z")]
        bugzilla_apply._candidate_landed.return_value = datetime(
            2025, 10, 26, 20, 42, 57, tzinfo=timezone.utc)
        res = bugzilla_apply.autofile_bug(
            "u-1", _INFO, {}, {"candidate": {"node": "e6335c6fffd3", "bug": 1990812}},
            "lead", 70)
        self.assertEqual((res["bug"], res["mode"]), (1990812, "comment_on_existing"))
        self.assertEqual(self.created, [])

    def test_a_reopen_after_the_cause_landed_rescues_the_bug(self):
        # Same bug, the other way round: 1990812 was reopened 2025-11-14 because the crash came
        # back. A bug reopened AFTER the candidate landed is live for a crash the candidate
        # could have caused, whatever year it was originally filed in.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        bugzilla_apply._last_reopened.return_value = datetime(
            2026, 8, 1, tzinfo=timezone.utc)
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (1798397, "comment_on_existing"))
        self.assertEqual(self.created, [])

    def test_a_reopen_that_also_predates_the_cause_rescues_nothing(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        bugzilla_apply._last_reopened.return_value = datetime(
            2024, 5, 22, tzinfo=timezone.utc)
        self.assertEqual(self._file()["mode"], "new_bug")

    def test_an_unreachable_history_leaves_the_age_verdict_standing(self):
        # The reopen check is a RESCUE, not a gate: it can only ever save a bug the age test
        # already rejected, so a BMO blip must not resurrect the burying behaviour.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1798397, _OLD)]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        bugzilla_apply._last_reopened.return_value = None
        self.assertEqual(self._file()["mode"], "new_bug")

    def test_every_open_bug_predating_the_cause_is_recorded(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1798397, _OLD), _bug(1900000, "2023-01-01T00:00:00Z")]
        bugzilla_apply._candidate_landed.return_value = _LANDED
        self.assertEqual(self._file()["predating_bugs"], [1798397, 1900000])


class TestBugForThisRegression(unittest.TestCase):
    """The predicate on its own."""

    def setUp(self):
        p = mock.patch.object(bugzilla_apply, "_last_reopened", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def test_the_regressors_own_bug_wins_even_when_a_plausible_older_one_exists(self):
        # Oldest-first would otherwise hand the crash to 1500000 and never reach the bug the
        # changeset was actually written for.
        got = bugzilla_apply._bug_for_this_regression(
            [_bug(1500000, "2026-08-01T00:00:00Z"), _bug(1990812, "2022-01-01T00:00:00Z")],
            _LANDED, 30, candidate_bug=1990812)
        self.assertEqual(got, (1990812, []))

    def test_a_regressor_bug_that_is_not_open_for_this_signature_decides_nothing(self):
        got = bugzilla_apply._bug_for_this_regression(
            [_bug(1798397, _OLD)], _LANDED, 30, candidate_bug=2043000)
        self.assertEqual(got, (None, [1798397]))

    def test_no_landing_date_returns_every_open_bug_as_unadjudicated(self):
        # Not "(None, [])": the caller needs the ids to cross-reference them in the new bug.
        got = bugzilla_apply._bug_for_this_regression(
            [_bug(1798397, _OLD), _bug(2061999, "2026-08-08T00:00:00Z")], None, 30)
        self.assertEqual(got, (None, [1798397, 2061999]))

    def test_no_landing_date_and_no_open_bugs_is_not_a_finding(self):
        self.assertEqual(bugzilla_apply._bug_for_this_regression([], None, 30), (None, []))

    def test_no_open_bugs_means_no_venue_and_nothing_skipped(self):
        self.assertEqual(
            bugzilla_apply._bug_for_this_regression([], _LANDED, 30), (None, []))
        self.assertEqual(
            bugzilla_apply._bug_for_this_regression(None, _LANDED, 30), (None, []))

    def test_the_boundary_is_inclusive(self):
        created = "2026-07-08T00:00:00Z"                      # exactly 30 days before
        self.assertEqual(
            bugzilla_apply._bug_for_this_regression([_bug(1, created)], _LANDED, 30)[0], 1)
        self.assertIsNone(
            bugzilla_apply._bug_for_this_regression([_bug(1, created)], _LANDED, 29)[0])

    def test_a_naive_creation_time_is_read_as_utc(self):
        # BMO returns "2022-10-31T19:44:56Z", but nothing guarantees the Z survives every
        # round-trip. A tz-naive value must not blow up on the subtraction.
        got = bugzilla_apply._bug_for_this_regression(
            [_bug(1, "2022-10-31T19:44:56")], _LANDED, 30)
        self.assertEqual(got, (None, [1]))


# The crash whose build POSTDATES nothing: our bug 2064537 (build 20260816083833) against bug
# 2063862, RESOLVED FIXED 2026-08-17T08:07:20 — the single firing case among the 52 filings, and
# the only one of the 33 FIXED bugs on that panel with a positive margin (+1.0 d; the next
# closest is -22.4 d).
_BUILT = dict(_INFO, buildid=datetime(2026, 8, 16, 8, 38, 33, tzinfo=timezone.utc))
_REAL_FIXED_LOOKUP = bugzilla_apply._fixed_after_build_bug


class _FakeBMO:
    """One canned BMO search response that also records the params it was asked with."""

    status_code = 200

    def __init__(self, *bugs):
        self.bugs = list(bugs)
        self.params = []

    def get(self, url, **kw):
        self.params.append(kw.get("params"))
        return self

    def raise_for_status(self):
        pass

    def json(self):
        return {"bugs": self.bugs}


_SIG_DEFAULT = "mozilla::net::DiagnosticRWLock::CrashWithHolder"
_IPC_SIG = "mozilla::ipc::FatalError | mozilla::ipc::IProtocol::HandleFatalError"


def _closed(bid, resolution, resolved, product="Core", signature=None):
    """One CLOSED bug as BMO returns it to the resolution-agnostic query.

    Carries `cf_crash_signature`, because the row goes back through `_row_is_about` — the OR
    query can match on either clause and the response does not say which, so a fixture without
    it is not a row BMO would ever send for this signature."""
    return {"id": bid, "product": product, "status": "RESOLVED",
            "resolution": resolution, "cf_last_resolved": resolved,
            "summary": "Crash in [@ {}]".format(signature or _SIG_DEFAULT),
            "cf_crash_signature": "[@ {}]".format(signature or _SIG_DEFAULT)}


def _on_train(bid, resolution, flag, product="Core", signature=None, major=155):
    """One RESOLVED bug as BMO returns it when asked for the crash train's status flag."""
    row = _closed(bid, resolution, "2026-09-01T04:16:13Z", product=product, signature=signature)
    if flag is not None:
        row["cf_status_firefox{}".format(major)] = flag
    return row


class TestABugThatTracksTheSignatureOnThisTrain(unittest.TestCase):
    """`_known_on_train_bug`: bug 2016440 for our 2070489 (2026-09-09). The exact signature,
    RESOLVED FIXED on 09-01 with `cf_status_firefox155 = wontfix` and 156/157 = fixed; the venue
    lookup is open-only, the fixed-after-build gate read the resolution date (09-01) as older than
    the build (09-03), and the incomplete-fix gate wants the bug to own the signature (filed
    within a week of it, not 206 days later). The per-train flag is the field that answers."""

    SIG = "mozilla::net::DiagnosticRWLock::CrashWithHolder"

    def _ask(self, *bugs, **kw):
        bugzilla_apply._FIXED_BUGS_CACHE.clear()
        bmo = _FakeBMO(*bugs)
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=bmo.get):
            got = bugzilla_apply._known_on_train_bug(
                kw.get("signature", self.SIG), kw.get("product", "Firefox"), kw.get("major", 155))
        return got, bmo

    def test_wontfix_on_the_crashs_train_is_the_venue(self):
        got, _ = self._ask(_on_train(2016440, "FIXED", "wontfix"))
        self.assertEqual((got["id"], got["field"], got["flag"], got["resolution"]),
                         (2016440, "cf_status_firefox155", "wontfix", "FIXED"))

    def test_every_flag_that_says_this_train_has_the_bug(self):
        for flag in ("affected", "wontfix", "fix-optional", "disabled", "Affected"):
            got, _ = self._ask(_on_train(2016440, "FIXED", flag))
            self.assertEqual(got["id"], 2016440, flag)

    def test_fixed_verified_unaffected_or_unset_decide_nothing(self):
        # `fixed`/`verified` on this train is the incomplete-fix question; `---`, `unaffected`
        # and an absent field say nothing, and both fall through to the ordinary rules.
        for flag in ("fixed", "verified", "unaffected", "---", "", None):
            got, _ = self._ask(_on_train(2016440, "FIXED", flag))
            self.assertIsNone(got, flag)

    def test_a_wontfix_resolution_counts_but_unconfirmed_resolutions_do_not(self):
        got, _ = self._ask(_on_train(2016440, "WONTFIX", "wontfix"))
        self.assertEqual(got["id"], 2016440)
        for resolution in ("INVALID", "WORKSFORME", "INCOMPLETE", "DUPLICATE", ""):
            got, _ = self._ask(_on_train(2016440, resolution, "affected"))
            self.assertIsNone(got, resolution)

    def test_another_applications_bug_and_a_longer_signature_are_not_ours(self):
        got, _ = self._ask(_on_train(2011814, "FIXED", "wontfix", product="Thunderbird"))
        self.assertIsNone(got)
        got, _ = self._ask(_on_train(1996736, "FIXED", "wontfix",
                                     signature=self.SIG + "_UnknownObject"))
        self.assertIsNone(got)

    def test_no_major_means_no_request(self):
        with mock.patch.object(bugzilla_apply.net, "get") as get:
            self.assertIsNone(bugzilla_apply._known_on_train_bug(self.SIG, "Firefox", None))
        get.assert_not_called()
        self.assertEqual(bugzilla_apply._major_version("155.0.1"), 155)
        self.assertEqual(bugzilla_apply._major_version("156.0b3"), 156)
        self.assertIsNone(bugzilla_apply._major_version(None))
        self.assertIsNone(bugzilla_apply._major_version("Trunk"))

    def test_the_query_asks_for_the_trains_flag(self):
        _, bmo = self._ask(_on_train(2016440, "FIXED", "wontfix"))
        self.assertIn("cf_status_firefox155", bmo.params[0]["include_fields"])
        self.assertEqual((bmo.params[0]["f1"], bmo.params[0]["v1"]),
                         ("cf_crash_signature", self.SIG))

    def test_the_lowest_bug_id_wins(self):
        got, _ = self._ask(_on_train(2020000, "FIXED", "affected"),
                           _on_train(2016440, "FIXED", "wontfix"))
        self.assertEqual(got["id"], 2016440)


class TestTheFilerStopsOnABugKnownOnThisTrain(_Base):
    def test_a_known_bug_stops_the_new_bug(self):
        known = {"id": 2016440, "field": "cf_status_firefox155", "flag": "wontfix",
                 "resolution": "FIXED"}
        with mock.patch.object(bugzilla_apply, "_known_on_train_bug", return_value=known) as k:
            res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(res["bug"], 2016440)
        self.assertIn("already tracks this signature on this train", res["skipped"])
        self.assertIn("cf_status_firefox155 = wontfix", res["skipped"])
        self.assertEqual(res["known_on_train"], known)
        self.assertEqual(self.created, [])
        self.assertEqual(self.comments, [])
        # Asked with the crash's own product and major (from `uuid_info["version"]`).
        k.assert_called_once()
        self.assertEqual(k.call_args.args[1], "Firefox")

    def test_without_one_the_filing_proceeds(self):
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(len(self.created), 1)


class TestAFixThatPostdatesTheBuild(unittest.TestCase):
    """`_fixed_after_build_bug`: the crash is a pre-fix report of an already-fixed defect.
    Every number below is from the 52-filing panel in the function's own docstring."""

    SIG = "mozilla::net::DiagnosticRWLock::CrashWithHolder"
    BUILD = datetime(2026, 8, 16, 8, 38, 33, tzinfo=timezone.utc)

    def _ask(self, *bugs, **kw):
        bmo = _FakeBMO(*bugs)
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=bmo.get):
            got = bugzilla_apply._fixed_after_build_bug(
                kw.get("signature", self.SIG), kw.get("buildid", self.BUILD),
                kw.get("product", "Firefox"))
        return got, bmo

    def test_a_fix_after_the_build_is_this_crashs_fix(self):
        got, _ = self._ask(_closed(2063862, "FIXED", "2026-08-17T08:07:20Z"))
        self.assertEqual(got, 2063862)

    def test_a_fix_that_predates_the_build_is_a_reused_signature(self):
        # THE COUNTER-EXAMPLE. Our 2064066, build 20260812202037: bug 2054485 was RESOLVED FIXED
        # 22.4 days BEFORE that build, 2048851 43.9 days before, 1823765 and 1809003 years
        # before. A post-fix crash on a reused signature MUST still file.
        got, _ = self._ask(
            _closed(2054485, "FIXED", "2026-07-21T10:20:37Z", signature=_IPC_SIG),
            _closed(2048851, "FIXED", "2026-06-29T21:53:17Z", signature=_IPC_SIG),
            _closed(1823765, "FIXED", "2023-03-23T17:09:43Z", signature=_IPC_SIG),
            _closed(1809003, "FIXED", "2023-01-10T16:33:10Z", signature=_IPC_SIG),
            signature=_IPC_SIG,
            buildid=datetime(2026, 8, 12, 20, 20, 37, tzinfo=timezone.utc))
        self.assertIsNone(got)

    def test_only_FIXED_counts(self):
        # 16 of the 49 closed bugs the agnostic query adds are INCOMPLETE (9), DUPLICATE (4) or
        # WORKSFORME (3). Bug 1861423 is the WORKSFORME the naive repair would have commented
        # into: "nobody could reproduce it" is not "it is fixed".
        for resolution in ("WORKSFORME", "INCOMPLETE", "DUPLICATE", "INVALID", "WONTFIX", ""):
            got, _ = self._ask(_closed(1861423, resolution, "2026-08-17T08:07:20Z"))
            self.assertIsNone(got, resolution)

    def test_another_applications_fix_never_suppresses_a_firefox_filing(self):
        # 3 of the 49 are Thunderbird bugs (2011814, 2001729, 1954381). Gecko's signatures are
        # shared; the crash is not.
        got, _ = self._ask(_closed(2011814, "FIXED", "2026-08-17T08:07:20Z",
                                   product="Thunderbird"))
        self.assertIsNone(got)

    def test_but_a_thunderbird_crash_is_deduped_against_a_thunderbird_fix(self):
        got, _ = self._ask(_closed(2011814, "FIXED", "2026-08-17T08:07:20Z",
                                   product="Thunderbird"), product="Thunderbird")
        self.assertEqual(got, 2011814)

    def test_a_fix_with_no_usable_date_decides_nothing(self):
        got, _ = self._ask(_closed(2063862, "FIXED", None),
                           _closed(2063863, "FIXED", "not-a-date"))
        self.assertIsNone(got)

    def test_an_over_matched_row_does_not_suppress_a_filing(self):
        # The query is one OR over `cf_crash_signature` (bare substring) and `short_desc`
        # (`[@ sig` prefix), and the response does not say which clause matched — so a bug about
        # a LONGER signature that merely starts with ours comes back too. `_row_is_about` is what
        # rejects it; without that re-check this row would silently stop a real filing, which is
        # the expensive direction (a missed filing is recoverable, a wrong suppression is
        # invisible). Same shape `_open_bugs_for_signature` guards against on the venue side.
        row = _closed(1996736, "FIXED", "2026-08-17T08:07:20Z")
        row["cf_crash_signature"] = ""
        row["summary"] = "Crash in [@ {}_UnknownObject]".format(self.SIG)
        got, _ = self._ask(row)
        self.assertIsNone(got)

    def test_a_longer_signature_in_the_cf_field_is_not_ours_either(self):
        # The cf side is an EXACT `[@ sig]` entry, so `[@ Foo_UnknownObject]` is a different
        # signature and a FIXED bug about it does not suppress a filing on `Foo`. Until
        # 2026-09-07 this test asserted the opposite ("a bare substring, so the row survives"),
        # and that same substring took bug 2067456 — a two-blocker AsyncShutdownTimeout
        # signature — as the venue for a release crash on its one-blocker prefix.
        got, _ = self._ask(_closed(1996736, "FIXED", "2026-08-17T08:07:20Z",
                                   signature=self.SIG + "_UnknownObject"))
        self.assertIsNone(got)

    def test_the_lowest_bug_id_wins_when_several_qualify(self):
        # A tie-break only: 0 of the 52 filings surfaced more than one.
        got, _ = self._ask(_closed(2063999, "FIXED", "2026-08-17T08:07:20Z"),
                           _closed(2063862, "FIXED", "2026-08-19T21:27:05Z"))
        self.assertEqual(got, 2063862)

    def test_the_query_drops_the_resolution_filter_and_asks_for_the_clock(self):
        _, bmo = self._ask(_closed(2063862, "FIXED", "2026-08-17T08:07:20Z"))
        params = bmo.params[0]
        self.assertNotIn("resolution", params)
        self.assertIn("cf_last_resolved", params["include_fields"])
        # Without the product the split is blind, and a Thunderbird fix would suppress us.
        self.assertIn("product", params["include_fields"])
        self.assertEqual((params["f1"], params["v1"]), ("cf_crash_signature", self.SIG))
        # A specific signature searches summaries too, exactly like the sibling — same
        # reason, see `_open_bugs_for_signature` (bug 1990812's trailing space).
        self.assertEqual((params["j_top"], params["f2"]), ("OR", "short_desc"))

    def test_the_venue_query_still_only_sees_open_bugs(self):
        # The two queries stay separate. Removing the filter from `_open_bugs_for_signature`
        # moves 4 of the 52 venues and 3 are WRONG: 2062119 -> 1861423 (filed 2023, closed
        # WORKSFORME 2025), 2063234 -> 1816975 (FIXED in 2023), 2064066 -> 2054485.
        bmo = _FakeBMO()
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=bmo.get):
            bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual(bmo.params[0]["resolution"], "---")

    def test_a_build_it_cannot_read_asks_bugzilla_nothing(self):
        for buildid in (None, "", "not-a-build"):
            bmo = _FakeBMO(_closed(2063862, "FIXED", "2026-08-17T08:07:20Z"))
            with mock.patch.object(bugzilla_apply.net, "get", side_effect=bmo.get):
                got = bugzilla_apply._fixed_after_build_bug(self.SIG, buildid, "Firefox")
            self.assertIsNone(got, repr(buildid))
            self.assertEqual(bmo.params, [], repr(buildid))

    def test_a_buildid_string_is_read_as_utc(self):
        # `uuid_info["buildid"]` is a tz-aware datetime in prod (UUID.get_bid_chan_by_uuid) and
        # a YYYYMMDDHHMMSS string everywhere a crash is described by hand.
        got, _ = self._ask(_closed(2063862, "FIXED", "2026-08-17T08:07:20Z"),
                           buildid="20260816083833")
        self.assertEqual(got, 2063862)
        got, _ = self._ask(_closed(2063862, "FIXED", "2026-08-15T08:07:20Z"),
                           buildid="20260816083833")
        self.assertIsNone(got)

    def test_a_bugzilla_failure_returns_nothing_rather_than_suppressing(self):
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=RuntimeError("BMO 503")):
            got = bugzilla_apply._fixed_after_build_bug(self.SIG, self.BUILD, "Firefox")
        self.assertIsNone(got)

    def _dup(self, bid, target, signature=None):
        return dict(_closed(bid, "DUPLICATE", "2026-08-19T00:00:00Z", signature=signature),
                    dupe_of=target)

    def _ask_with_targets(self, rows, targets, **kw):
        by_id = {t["id"]: t for t in targets}

        def lookup(ids, timeout=None):
            return [by_id[i] for i in ids if i in by_id]
        with mock.patch.object(bugzilla_apply, "_bugs_by_id", side_effect=lookup) as hops:
            got, _ = self._ask(*rows, **kw)
        return got, hops

    def test_a_duplicate_into_a_later_fix_is_this_crashs_fix(self):
        # The FIXED target need not carry the source duplicate's signature.
        got, hops = self._ask_with_targets(
            [self._dup(2082807, 2082546)],
            [{"id": 2082546, "resolution": "FIXED", "cf_last_resolved": "2026-08-17T13:31:26Z",
              "product": "Application Services"}])
        self.assertEqual(got, 2082546)
        hops.assert_called_once_with([2082546])

    def test_a_chain_of_duplicates_is_followed_to_its_end(self):
        got, _ = self._ask_with_targets(
            [self._dup(10, 11)],
            [{"id": 11, "resolution": "DUPLICATE", "dupe_of": 12, "product": "Core"},
             {"id": 12, "resolution": "FIXED", "cf_last_resolved": "2026-08-17T00:00:00Z",
              "product": "Core"}])
        self.assertEqual(got, 12)

    def test_a_duplicate_suppresses_only_what_a_fix_would(self):
        for target in (
                {"id": 11, "resolution": "FIXED", "cf_last_resolved": "2026-08-01T00:00:00Z",
                 "product": "Core"},
                {"id": 11, "resolution": "", "product": "Core"},
                {"id": 11, "resolution": "WORKSFORME", "cf_last_resolved": "2026-08-17T00:00:00Z",
                 "product": "Core"},
                {"id": 11, "resolution": "FIXED", "cf_last_resolved": "2026-08-17T00:00:00Z",
                 "product": "Thunderbird"}):
            got, _ = self._ask_with_targets([self._dup(10, 11)], [target])
            self.assertIsNone(got, target)
        # Reject prefix matches before fetching their duplicate targets.
        got, hops = self._ask_with_targets([self._dup(10, 11, signature=self.SIG + "_X")], [])
        self.assertIsNone(got)
        hops.assert_not_called()

    def test_an_unreadable_or_restricted_target_suppresses_nothing(self):
        with mock.patch.object(bugzilla_apply, "_bugs_by_id", return_value=None):
            got, _ = self._ask(self._dup(10, 11))
        self.assertIsNone(got)
        got, _ = self._ask_with_targets([self._dup(10, 11)], [])
        self.assertIsNone(got)
        bmo = _FakeBMO(self._dup(10, 11))
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=bmo.get), \
                mock.patch.object(bugzilla_apply, "_bugs_by_id", return_value=None):
            with self.assertRaises(bugzilla_apply.LookupFailed):
                bugzilla_apply._fixed_bugs_about(self.SIG, "Firefox", strict=True,
                                                 follow_duplicates=True)

    def test_only_the_suppressing_lookups_follow_duplicates(self):
        # `_incomplete_fix_bug` requires a direct signature match to report a failed fix.
        bmo = _FakeBMO(self._dup(10, 11))
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=bmo.get), \
                mock.patch.object(bugzilla_apply, "_bugs_by_id") as hops:
            self.assertEqual(bugzilla_apply._fixed_bugs_about(self.SIG, "Firefox"), [])
        hops.assert_not_called()
        self.assertIn("dupe_of", bmo.params[0]["include_fields"])


class TestAlreadyFixedIsNotFiledAgain(_Base):
    """The gate inside `autofile_bug`. It is the file-a-NEW-bug branch only."""

    def _file_built(self, **cfg_over):
        if cfg_over:
            bugzilla_apply.config.get_agent_autofile.return_value = _cfg(**cfg_over)
        return bugzilla_apply.autofile_bug("u-1", _BUILT, {}, {"candidate": {"node": "n"}},
                                           "lead", 70)

    def test_it_stops_the_filing_and_names_the_bug(self):
        bugzilla_apply._fixed_after_build_bug.return_value = 2063862
        res = self._file_built()
        self.assertFalse(res["filed"])
        self.assertEqual(res["bug"], 2063862)
        self.assertIn("already fixed by bug 2063862", res["skipped"])
        # The buildid rides along, because the whole claim is about that date.
        self.assertIn("20260816083833", res["skipped"])
        self.assertEqual(self.created, [])
        # Nothing was written, so nothing is recorded: the next crash on this signature asks
        # BMO again rather than inheriting a stale verdict.
        self.assertEqual(self.filed, [])

    def test_it_is_asked_with_this_crashs_signature_build_and_product(self):
        self._file_built()
        bugzilla_apply._fixed_after_build_bug.assert_called_once_with(
            "Foo::Bar", _BUILT["buildid"], "Firefox")

    def test_an_open_venue_is_never_second_guessed(self):
        # A bug somebody is working on still wants to hear the crash is still arriving, and
        # `_bug_for_this_regression` has already decided this one can be about this cause.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2063862)]
        res = self._file_built()
        self.assertEqual((res["filed"], res["mode"]), (True, "comment_on_existing"))
        self.assertFalse(bugzilla_apply._fixed_after_build_bug.called)

    def test_nothing_fixed_files_exactly_as_before(self):
        res = self._file_built()
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))
        self.assertEqual(len(self.created), 1)

    def test_a_bugzilla_outage_must_not_stop_every_filing(self):
        # THE REASON THIS ONE GATE FAILS OPEN. The venue lookup at the top of `autofile_bug`
        # already fails CLOSED for the whole path; a second fail-closed request would let one
        # flaky BMO call become a silent global filing stop, for a rule that fires on 1 filing
        # in 52 — and an ingestion stall in this product has no alarm.
        with mock.patch.object(bugzilla_apply, "_fixed_after_build_bug", _REAL_FIXED_LOOKUP), \
             mock.patch.object(bugzilla_apply.net, "get", side_effect=RuntimeError("BMO 503")):
            res = self._file_built()
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))


class TestPayload(_Base):
    def test_needinfo_flag_is_on_the_created_bug(self):
        self._file()
        self.assertEqual(self.created[0]["flags"],
                         [{"name": "needinfo", "status": "?", "requestee": "dev@moz.example"}])

    def test_the_last_change_author_is_ccd_on_the_created_bug(self):
        preview = dict(_PREVIEW, cc=["author@moz.example"])
        with mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=preview):
            self._file()
        self.assertEqual(self.created[0]["cc"], ["author@moz.example"])

    def test_needinfo_can_be_turned_off_without_stopping_filing(self):
        res = self._file(needinfo=False)
        self.assertTrue(res["filed"])
        self.assertNotIn("flags", self.created[0])
        self.assertIsNone(res["needinfo"])

    def test_the_relations_ride_the_create(self):
        res = self._file()
        self.assertEqual(self.created[0]["blocks"], ["clouseau"])
        self.assertEqual(self.created[0]["regressed_by"], [42])
        self.assertEqual([c for _, c in self.puts if "blocks" in c or "regressed_by" in c], [])
        self.assertEqual((res["blocks"], res["regressed_by"]), (["clouseau"], [42]))


class TestBlockerLinking(_Base):
    """``blocks`` uses the create request, with a PUT fallback after a 4xx."""

    def _refuse_while(self, key, status=400):
        """Reject the create while *key* is present."""
        def create(payload, token):
            self.created.append(payload)
            if key in payload:
                raise bugzilla_apply.BugzillaRejected(
                    "bugzilla create failed ({}): code 102, You are not authorized to access "
                    "bug 42".format(status), status=status)
            return 999
        bugzilla_apply._create_bug.side_effect = create

    def test_blockers_ride_the_create(self):
        res = self._file()
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.created[0]["blocks"], ["clouseau"])
        self.assertEqual([c for _, c in self.puts if "blocks" in c], [])
        self.assertEqual(res["blocks"], ["clouseau"])

    def test_a_blocker_bmo_refuses_on_the_create_is_linked_by_a_follow_up_put(self):
        report_bug.build_bug_preview.return_value = dict(_PREVIEW, regressed_by=[])
        self._refuse_while("blocks")
        res = self._file()
        self.assertEqual(len(self.created), 2)                 # with blocks, then without
        self.assertNotIn("blocks", self.created[1])
        self.assertIn("flags", self.created[1])                # the needinfo stayed aboard
        self.assertEqual(self.puts[0], (999, {"blocks": {"add": ["clouseau"]}}))
        self.assertEqual(res["blocks"], ["clouseau"])

    def test_an_unknown_bug_in_the_list_does_not_cost_the_meta_link(self):
        # The PUT rejects the WHOLE list on one bad id (code 101). The filer no longer sends a
        # bug id here at all — the regressor is `regressed_by` — so this guard is dormant; it is
        # kept, and tested, because the failure it prevents is silent and the list is a parameter.
        calls = []

        def put(bug, changes, token):
            if "blocks" not in changes:
                return bug
            calls.append(changes)
            if 42 in changes["blocks"]["add"]:
                raise RuntimeError("Bug 42 does not exist.")
            return bug

        report_bug.build_bug_preview.return_value = dict(_PREVIEW, blocked=["clouseau", 42],
                                                         regressed_by=[])
        self._refuse_while("blocks")
        bugzilla_apply._put_bug.side_effect = put
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["blocks"], ["clouseau"])
        self.assertEqual([c["blocks"]["add"] for c in calls], [["clouseau", 42], ["clouseau"]])

    def test_a_failing_alias_only_list_is_not_posted_twice(self):
        # With the regressor gone from `blocked` the retry list is identical to the first attempt,
        # and a "recovery" that re-sends exactly what just failed is not a recovery.
        calls = []

        def put(bug, changes, token):
            if "blocks" in changes:
                calls.append(changes)
                raise RuntimeError("bugzilla 500")
            return bug

        report_bug.build_bug_preview.return_value = dict(_PREVIEW, regressed_by=[])
        self._refuse_while("blocks")
        bugzilla_apply._put_bug.side_effect = put
        res = self._file()
        self.assertEqual(res["blocks"], [])
        self.assertEqual(len(calls), 1)

    def test_a_failed_link_never_unfiles_the_bug(self):
        report_bug.build_bug_preview.return_value = dict(_PREVIEW, regressed_by=[])
        self._refuse_while("blocks")
        bugzilla_apply._put_bug.side_effect = RuntimeError("bugzilla 500")
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["bug"], 999)
        self.assertEqual(res["blocks"], [])

    def test_what_failed_to_link_is_recorded(self):
        # A restricted bug (BMO answers 102) silently cost 2 of the first 3 real filings their
        # regressor link. Whatever drops out of the list has to be auditable.
        def put(bug, changes, token):
            if 42 in changes.get("blocks", {}).get("add", []):
                raise RuntimeError("Bug 42 does not exist.")
            return bug
        report_bug.build_bug_preview.return_value = dict(_PREVIEW, blocked=["clouseau", 42],
                                                         regressed_by=[])
        self._refuse_while("blocks")
        bugzilla_apply._put_bug.side_effect = put
        res = self._file()
        self.assertEqual(res["blocks"], ["clouseau"])
        self.assertEqual(res["blocks_unlinked"], [42])

    def test_nothing_unlinked_records_nothing(self):
        res = self._file()
        self.assertNotIn("blocks_unlinked", res)


class TestWithoutEditbugsRelationshipsGoByPut(_Base):
    """Without ``editbugs``, relationships bypass create and use the PUT fallback."""

    def test_the_relations_leave_the_create_and_go_by_put(self):
        bugzilla_apply._can_create_relationships.return_value = False
        report_bug.build_bug_preview.return_value = dict(
            _PREVIEW, status_flags={"cf_status_firefox158": "affected"})
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(len(self.created), 1)                 # one POST, accepted as it is
        body = self.created[0]
        for key in ("blocks", "regressed_by"):
            self.assertNotIn(key, body)
        self.assertEqual(body["cf_status_firefox158"], "affected")
        self.assertEqual(body["flags"][0]["requestee"], "dev@moz.example")   # needinfo stays
        self.assertEqual(self.puts, [(999, {"blocks": {"add": ["clouseau"]}}),
                                     (999, {"regressed_by": {"add": [42]}})])
        self.assertEqual((res["blocks"], res["regressed_by"]), (["clouseau"], [42]))
        self.assertEqual(res["status_flags"], {"cf_status_firefox158": "affected"})

    def test_a_refused_put_is_then_recorded_as_it_always_was(self):
        bugzilla_apply._can_create_relationships.return_value = False

        def put(bug, changes, token):
            if "regressed_by" in changes:
                raise RuntimeError("Bug 42 does not exist.")
            self.puts.append((bug, changes))
            return bug
        bugzilla_apply._put_bug.side_effect = put
        res = self._file()
        self.assertEqual(res["blocks"], ["clouseau"])
        self.assertEqual(res["regressed_by"], [])
        self.assertEqual(res["regressed_by_unlinked"], [42])

    def test_a_4xx_with_only_the_needinfo_aboard_still_drops_it(self):
        bugzilla_apply._can_create_relationships.return_value = False
        calls = []

        def create(payload, token):
            calls.append(payload)
            if payload.get("flags"):
                raise bugzilla_apply.BugzillaRejected("code 51, no user named X", status=404)
            return 999
        bugzilla_apply._create_bug.side_effect = create
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(len(calls), 2)                        # nothing else left to take off
        self.assertEqual(res["needinfo_dropped"], "dev@moz.example")

    def test_a_cc_bugzilla_refuses_never_loses_the_bug(self):
        bugzilla_apply._can_create_relationships.return_value = False
        calls = []

        def create(payload, token):
            calls.append(payload)
            if payload.get("cc"):
                raise bugzilla_apply.BugzillaRejected("code 51, no user named X", status=404)
            return 999
        bugzilla_apply._create_bug.side_effect = create
        preview = dict(_PREVIEW, cc=["author@moz.example"])
        with mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=preview):
            res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual([("cc" in c, "flags" in c) for c in calls],
                         [(True, True), (True, False), (False, False)])
        self.assertEqual(res["cc_dropped"], ["author@moz.example"])


class TestTheEditbugsRead(unittest.TestCase):
    """The authenticated ``editbugs`` lookup is cached only after a successful response."""

    def setUp(self):
        bugzilla_apply._EDITBUGS_BY_TOKEN.clear()
        self.addCleanup(bugzilla_apply._EDITBUGS_BY_TOKEN.clear)

    @staticmethod
    def _resp(payload):
        r = mock.MagicMock()
        r.json.return_value = payload
        return r

    def test_membership_is_read_once_and_cached(self):
        answer = self._resp({"id": 793736, "groups": ["editbugs", "canconfirm"]})
        with mock.patch.object(bugzilla_apply.net, "get", return_value=answer) as get:
            self.assertTrue(bugzilla_apply._can_create_relationships("tok"))
            self.assertTrue(bugzilla_apply._can_create_relationships("tok"))
        get.assert_called_once()
        self.assertIn("/whoami", get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs["headers"], {"X-Bugzilla-API-Key": "tok"})

    def test_without_the_group_the_answer_is_no_and_cached(self):
        with mock.patch.object(bugzilla_apply.net, "get",
                               return_value=self._resp({"groups": ["canconfirm"]})) as get:
            self.assertFalse(bugzilla_apply._can_create_relationships("tok"))
            self.assertFalse(bugzilla_apply._can_create_relationships("tok"))
        get.assert_called_once()

    def test_an_unreadable_answer_is_no_and_asked_again_next_time(self):
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=RuntimeError("BMO 503")) as get:
            self.assertFalse(bugzilla_apply._can_create_relationships("tok"))
            self.assertFalse(bugzilla_apply._can_create_relationships("tok"))
        self.assertEqual(get.call_count, 2)
        self.assertNotIn("tok", bugzilla_apply._EDITBUGS_BY_TOKEN)


class TestRegressedBy(_Base):
    """``regressed_by`` uses the create request, with a PUT fallback after a 4xx."""

    def _refuse_while(self, key):
        def create(payload, token):
            self.created.append(payload)
            if key in payload:
                raise bugzilla_apply.BugzillaRejected(
                    "bugzilla create failed (401): code 102, You are not authorized to access "
                    "bug 42", status=401)
            return 999
        bugzilla_apply._create_bug.side_effect = create

    def test_it_rides_the_create_with_the_blockers(self):
        res = self._file()
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.created[0]["regressed_by"], [42])
        self.assertEqual(self.created[0]["blocks"], ["clouseau"])
        self.assertEqual([c for _, c in self.puts if "regressed_by" in c or "blocks" in c], [])
        self.assertEqual(res["regressed_by"], [42])
        # ...and the regressor is claimed ONCE, not also as a blocker.
        self.assertEqual(res["blocks"], ["clouseau"])

    def test_a_restricted_regressor_comes_off_the_create_first_and_lands_by_put(self):
        self._refuse_while("regressed_by")
        res = self._file()
        self.assertEqual(len(self.created), 2)                 # with the claim, then without
        self.assertNotIn("regressed_by", self.created[1])
        self.assertEqual(self.created[1]["blocks"], ["clouseau"])   # the blockers stayed aboard
        self.assertIn("flags", self.created[1])                     # and so did the needinfo
        self.assertEqual(self.puts, [(999, {"regressed_by": {"add": [42]}})])
        self.assertEqual((res["regressed_by"], res["blocks"]), ([42], ["clouseau"]))
        self.assertNotIn("regressed_by_unlinked", res)

    def test_a_rejected_regressed_by_does_not_cost_the_blocker_link(self):
        # Separate PUTs keep one rejected relation from rejecting the other.
        def put(bug, changes, token):
            if "regressed_by" in changes:
                raise RuntimeError("Bug 42 does not exist.")
            return bug
        self._refuse_while("regressed_by")
        bugzilla_apply._put_bug.side_effect = put
        res = self._file()
        self.assertEqual(res["blocks"], ["clouseau"])
        self.assertEqual(res["regressed_by"], [])
        self.assertEqual(res["regressed_by_unlinked"], [42])

    def test_a_rejected_blocker_link_still_sets_regressed_by(self):
        # A create refused over blocks has removed both relations, so each gets its own PUT.
        def put(bug, changes, token):
            if "blocks" in changes:
                raise RuntimeError("bugzilla 500")
            return bug
        self._refuse_while("blocks")
        bugzilla_apply._put_bug.side_effect = put
        res = self._file()
        self.assertEqual(len(self.created), 3)      # whole, without the claim, without both
        self.assertEqual(res["blocks"], [])
        self.assertEqual(res["regressed_by"], [42])

    def test_a_failed_claim_never_unfiles_the_bug(self):
        self._refuse_while("regressed_by")
        bugzilla_apply._put_bug.side_effect = RuntimeError("bugzilla 500")
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["regressed_by"], [])

    def test_an_ungated_candidate_claims_nothing(self):
        # `build_bug_preview` returns [] for a candidate outside the build's pushlog window (and
        # for one with no bug at all). Nothing to add means no key, not a key with an empty list.
        report_bug.build_bug_preview.return_value = dict(_PREVIEW, regressed_by=[])
        res = self._file()
        self.assertNotIn("regressed_by", self.created[0])
        self.assertEqual([c for _, c in self.puts if "regressed_by" in c], [])
        self.assertEqual(res["regressed_by"], [])
        self.assertNotIn("regressed_by_unlinked", res)

    def test_commenting_on_an_existing_bug_never_touches_the_field(self):
        # Somebody else's open bug often has a curated regressed_by already: 2 of the 6 filings
        # that commented on an existing bug found one, and on bug 2057980 ours would have
        # contradicted it.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1234, "2026-08-01T00:00:00Z")]
        res = self._file()
        self.assertEqual((res["mode"], res["bug"]), ("comment_on_existing", 1234))
        # The needinfo flag is a PUT too, so it is the FIELD that must never appear.
        self.assertEqual([c for _, c in self.puts if "regressed_by" in c], [])
        self.assertNotIn("regressed_by", res)

    def test_what_we_claimed_is_recorded_for_the_feedback_loop(self):
        # `models.Feedback.classify` needs it: our own write agreeing with us is `unconfirmed`,
        # not a reviewer confirming the attribution.
        self._file()
        uuid, info = self.filed[0]
        self.assertEqual(info["regressed_by"], [42])


class TestCrashSignatureFieldMatching(unittest.TestCase):
    """The cf half of the lookup: `_row_is_about` over `cf_crash_signature`. BMO is asked for a
    SUBSTRING (the fetch); the row is kept only for an EXACT `[@ sig]` entry (the test). Found on
    release crash 0027161c (2026-09-06): the one-blocker cookie signature took bug 2067456, our
    own nightly filing on the two-blocker signature, as its venue — and on a `skip` channel that
    is a full stop. 1 of the 17 comment venues ever chosen was substring-only (2068006, same
    family, same direction)."""

    COOKIE = ("AsyncShutdownTimeout | profile-before-change | "
              "CookiePersistentStorage: cookies.sqlite closing")

    @staticmethod
    def _row(cf, summary="Crash in [@ something else entirely]"):
        return {"id": 1, "cf_crash_signature": cf, "summary": summary}

    def test_a_longer_blocker_list_is_a_different_signature(self):
        # Bug 2067456's real field and summary against the release crash's signature.
        two = self.COOKIE + ",ServiceWorkerRegistrar: Flushing data"
        row = self._row("[@ {}]".format(two), "Crash in [@ {}]".format(two))
        self.assertFalse(bugzilla_apply._row_is_about(row, self.COOKIE))
        # ...while the two-blocker crash still finds its own bug.
        self.assertTrue(bugzilla_apply._row_is_about(row, two))

    def test_the_exact_entry_matches_in_every_layout_bmo_uses(self):
        for cf in ("[@ {}]", "[@ {} ]", "[@ other]\n[@ {}]", "[@ other]\r\n[@ {}]\r\n",
                   "[@ other] [@ {}]", "[@ {}]\n[@ other]", "[@{}]"):
            row = self._row(cf.format(self.COOKIE))
            self.assertTrue(bugzilla_apply._row_is_about(row, self.COOKIE), repr(cf))

    def test_the_trailing_space_form_still_matches(self):
        # Bug 1990812, `[@ mozilla::MediaDecoder::SetCDMProxy ]` — the case that made the QUERY
        # a bare substring in the first place. The exact test must keep it.
        row = self._row("[@ mozilla::MediaDecoder::SetCDMProxy ]")
        self.assertTrue(bugzilla_apply._row_is_about(row, "mozilla::MediaDecoder::SetCDMProxy"))

    def test_a_signature_ending_in_a_bracket_is_read_whole(self):
        # The shape of bug 1996583's real field: two entries, each with `operator[]` inside. A
        # parse that stops at the first `]` reads `operator[` and matches nothing.
        sig = ("mozilla::detail::InvalidArrayIndex_CRASH | mozilla::Array<T>::operator[] | "
               "mozilla::BitSet<T>::Reference::operator= | js::gc::ArenaChunk::findFreeArena")
        other = sig.replace("findFreeArena", "commitArena")
        cf = "[@ {}]\n[@ {}]".format(sig, other)
        self.assertEqual(bugzilla_apply._signature_field_entries(cf), [sig, other])
        self.assertTrue(bugzilla_apply._row_is_about(self._row(cf), sig))
        self.assertTrue(bugzilla_apply._row_is_about(self._row(cf), other))
        self.assertTrue(bugzilla_apply._row_is_about(
            self._row("[@ mozilla::Array<T>::operator[]]"), "mozilla::Array<T>::operator[]"))

    def test_case_is_ignored_like_the_bmo_operator(self):
        self.assertTrue(bugzilla_apply._row_is_about(self._row("[@ OOM | SMALL]"), "oom | small"))

    def test_a_bare_field_without_brackets_still_matches_exactly(self):
        self.assertTrue(bugzilla_apply._row_is_about(self._row(self.COOKIE), self.COOKIE))
        self.assertFalse(bugzilla_apply._row_is_about(
            self._row(self.COOKIE + ",ServiceWorkerRegistrar: Flushing data"), self.COOKIE))

    def test_an_empty_field_falls_back_to_the_summary_form(self):
        summary = "Crash in [@ {}]".format(self.COOKIE)
        self.assertTrue(bugzilla_apply._row_is_about(self._row("", summary), self.COOKIE))
        self.assertFalse(bugzilla_apply._row_is_about(self._row("", summary), "nothing like it"))
        self.assertFalse(bugzilla_apply._row_is_about(self._row(None, None), self.COOKIE))
        self.assertFalse(bugzilla_apply._row_is_about(self._row("[@ x]"), ""))
        self.assertFalse(bugzilla_apply._row_is_about(self._row("[@ x]"), None))


class TestSignatureMatching(_Base):
    """The summary half of the lookup. The old gate was `len(sig) >= 16 and ("::" in sig or
    "|" in sig)`; on the top 200 nightly signatures the length decided 2 of the 200 and
    `nsAtom::IsStatic` — the case the venue rule exists for — is exactly 16."""

    def test_the_bracketed_crash_bug_form_matches(self):
        for summary in ("Crash in [@ OOM | small]",
                        "A Firefox 137 tab crashed on YouTube [@ OOM | small ]",
                        "crash in [@ oom | SMALL] on shutdown"):
            self.assertTrue(
                bugzilla_apply._summary_is_about(summary, "OOM | small"), summary)

    def test_the_trailing_space_variant_matches(self):
        # Bug 1990812, `[Intermittent] Crash on canalplus.com ... [@ mozilla::MediaDecoder::
        # SetCDMProxy ]`. Filing 2060922 went out as a near-duplicate of it once already.
        self.assertTrue(bugzilla_apply._summary_is_about(
            "[Intermittent] Crash on canalplus.com after short playback of specific titles "
            "[@ mozilla::MediaDecoder::SetCDMProxy ]", "mozilla::MediaDecoder::SetCDMProxy"))

    def test_a_prose_mention_does_not(self):
        # The two the length test was really buying, both real BMO summaries: bug 1891138
        # (Core::Gecko Profiler) and bug 2009859 (a performance bug). Neither is a crash bug.
        self.assertFalse(bugzilla_apply._summary_is_about(
            "Crash in js::gc::HeaderWord::get when doing native allocation profiling of "
            "www.itemkey.co.uk/workerTests/workerTest.html", "js::gc::HeaderWord::get"))
        self.assertFalse(bugzilla_apply._summary_is_about(
            "3% of doxbee-promise is nsCycleCollectingAutoRefCnt::incr from CallSetup and "
            "xpc::NativeGlobal", "nsCycleCollectingAutoRefCnt::incr"))

    def test_a_longer_signature_in_the_brackets_does_not(self):
        # BMO is asked for the PREFIX `[@ sig`, which over-matched a LONGER signature for 3 of
        # the 200. This is bug 1996736's REAL summary against the signature
        # `mozilla::widget::WlLogHandler`. Note what the panel says about it: all three
        # over-matches also carry the longer signature in `cf_crash_signature`, so the lookup
        # keeps them anyway and the exact form changes nothing there (0/200). This predicate
        # test is the only place the rule is pinned, and it is insurance, not a measured save.
        self.assertFalse(bugzilla_apply._summary_is_about(
            "Crash in [@ mozilla::widget::WlLogHandler_UnknownObject]",
            "mozilla::widget::WlLogHandler"))
        # And the shape the retired bare-substring rule picked up, which has no `[@` at all:
        # bug 1695119's real summary, one of the two venues filing 2064274 landed on. The
        # bracketed QUERY never returns it; this is what that drop looks like at the predicate.
        self.assertFalse(bugzilla_apply._summary_is_about(
            "Crash @ mozilla::detail::MutexImpl::mutexLock() | mozilla::dom::"
            "`anonymous namespace'::WebProgressListener::OnStateChange",
            "mozilla::detail::MutexImpl::mutexLock"))

    def test_nothing_matches_nothing(self):
        for summary, sig in (("", "Foo::Bar"), (None, "Foo::Bar"),
                             ("Crash in [@ Foo::Bar]", ""), ("Crash in [@ Foo::Bar]", None)):
            self.assertFalse(bugzilla_apply._summary_is_about(summary, sig))

    def test_a_generic_signature_is_searched_too(self):
        # `OOM | small` is 11 characters, so the retired gate refused to search summaries for
        # it at all and never found bug 2016952, "Crash in [@ OOM | small]".
        self.assertTrue(bugzilla_apply._summary_is_about(
            "Crash in [@ OOM | small]", "OOM | small"))

    def test_payload_carries_what_bmo_requires(self):
        self._file()
        p = self.created[0]
        self.assertEqual(p["summary"], "Crash in [@ Foo::Bar]")
        self.assertEqual(p["description"], "the whole bug opener")
        for required in ("product", "component", "version", "type"):
            self.assertTrue(p.get(required), "BMO rejects a create without " + required)
        # `title`/`comment`/`needinfo*` are preview-only keys and must not be posted.
        for leaked in ("title", "comment", "needinfo", "needinfo_email"):
            self.assertNotIn(leaked, p)

    def test_a_filed_bug_is_created_confirmed(self):
        # `clouseau-bot` is in `canconfirm` (2026-09-17). Bugzilla derives "Ever confirmed"
        # from the status, so `status: NEW` on the create is the whole change; bug 2071727
        # comment 1 is the BugBot confirmation it replaces, 10 h after the filing.
        self._file()
        self.assertEqual(self.created[0]["status"], "NEW")

    def test_the_outcome_is_recorded_for_audit_and_idempotence(self):
        candidate = {"node": "51d06fef08b9", "bug": 42}
        self._file(dossier={"candidate": candidate})
        uuid, info = self.filed[0]
        self.assertEqual(uuid, "u-1")
        self.assertEqual((info["bug"], info["mode"], info["filed"]), (999, "new_bug", True))
        self.assertTrue(info["at"])
        self.assertEqual(info["candidate"], candidate)


class TestFailuresAreContained(_Base):
    def test_a_bugzilla_error_never_raises(self):
        bugzilla_apply._create_bug.side_effect = RuntimeError("bugzilla 500")
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertIn("bugzilla write failed", res["skipped"])
        self.assertEqual(self.filed, [])          # nothing recorded, so a retry may re-file

    def test_a_preview_error_never_raises(self):
        with mock.patch("crashclouseau.report_bug.build_bug_preview",
                        side_effect=ValueError("boom")):
            res = self._file()
        self.assertFalse(res["filed"])
        self.assertIn("preview failed", res["skipped"])


class TestTheNeedinfoNeverCostsTheBug(_Base):
    """BMO validates the needinfo requestee while CREATING the bug and rejects the WHOLE
    post if it cannot resolve them. Crash f6fe186b got no bug at all because its hg author
    `farre@mozilla.com` is not an account (`code 51`). `report_bug` now resolves a verified
    account, so these paths should not fire — but the filing must survive them anyway, and
    the failure is silent otherwise: it reads as `skipped: bugzilla write failed`."""

    def test_a_rejected_needinfo_is_dropped_and_the_bug_still_files(self):
        calls = []

        def create(payload, token):
            calls.append(payload)
            if payload.get("flags"):
                raise bugzilla_apply.BugzillaRejected(
                    "bugzilla create failed (404): code 51, no user named X", status=404)
            return 999

        bugzilla_apply._create_bug.side_effect = create
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["bug"], 999)
        self.assertIsNone(res["needinfo"])                    # not claimed
        self.assertEqual(res["needinfo_dropped"], "dev@moz.example")
        # This payload has no CC, so dropping needinfo is the final retry.
        self.assertEqual(len(calls), 4)
        self.assertNotIn("flags", calls[-1])
        self.assertEqual((res["blocks"], res["regressed_by"]), (["clouseau"], [42]))
        # everything else about the bug is unchanged by the retry
        self.assertEqual(calls[-1]["summary"], calls[0]["summary"])
        self.assertEqual(self.filed[0][1]["bug"], 999)        # recorded, so no re-file

    def test_a_create_that_fails_for_its_own_reasons_is_not_masked(self):
        # Refused twice: the retry proves the flags were not the problem, so the ORIGINAL
        # rejection must surface (not the retry's), and nothing may be recorded as filed.
        calls = []

        def create(payload, token):
            calls.append(payload)
            raise bugzilla_apply.BugzillaRejected(
                "component is invalid" if payload.get("flags") else "second, less useful",
                status=400)

        bugzilla_apply._create_bug.side_effect = create
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(len(calls), 4)                       # every rung, then the FIRST error
        self.assertIn("component is invalid", res["skipped"])
        self.assertNotIn("less useful", res["skipped"])
        self.assertEqual(self.filed, [])

    def test_a_server_error_is_never_retried(self):
        """A 5xx is not a verdict on the payload. Retrying without the flag during a BMO
        deploy would throw away a perfectly good needinfo — and, since a 5xx may have
        half-run, could file the bug twice. Only a 4xx says "nothing was created, and what
        you sent is why"."""
        calls = []

        def create(payload, token):
            calls.append(payload)
            raise bugzilla_apply.BugzillaRejected("bugzilla create failed (503): "
                                                  "<html>gateway</html>", status=503)

        bugzilla_apply._create_bug.side_effect = create
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(len(calls), 1)                 # posted once, never twice
        self.assertNotIn("needinfo_dropped", res)
        self.assertEqual(self.filed, [])

    def test_a_systemic_second_rejection_is_logged_not_swallowed(self):
        # The first rejection is the one returned (it names what BMO objected to), but if
        # the flag-less retry fails for a DIFFERENT reason, that one is systemic — it would
        # block every filing — and it must not vanish.
        def create(payload, token):
            raise bugzilla_apply.BugzillaRejected(
                "code 51, no user named X" if payload.get("flags")
                else "code 50, you must select a version", status=400)

        bugzilla_apply._create_bug.side_effect = create
        with self.assertLogs(level="ERROR") as logs:
            res = self._file()
        self.assertIn("code 51", res["skipped"])                     # returned: the first
        self.assertTrue(any("must select a version" in m for m in logs.output))  # logged

    def test_a_timeout_is_never_retried(self):
        """The retry exists for a REFUSAL, where BMO told us it did not create the bug. A
        timeout says nothing about whether the POST landed, and re-posting it would file the
        same crash twice — the one outcome ``already_filed``/``record_filed_bug`` exist to
        prevent. Hence ``BugzillaRejected`` is a distinct type and not a message match."""
        calls = []

        def create(payload, token):
            calls.append(payload)
            raise requests.exceptions.ReadTimeout("timed out waiting for BMO")

        bugzilla_apply._create_bug.side_effect = create
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(len(calls), 1)                 # posted once, never twice
        self.assertIn("timed out", res["skipped"])
        self.assertEqual(self.filed, [])

    def test_a_create_with_nothing_optional_aboard_is_never_retried(self):
        # A 4xx is retried only when an optional category can be removed.
        calls = []

        def create(payload, token):
            calls.append(payload)
            raise bugzilla_apply.BugzillaRejected("boom", status=400)

        bugzilla_apply._create_bug.side_effect = create
        report_bug.build_bug_preview.return_value = dict(_PREVIEW, blocked=[], regressed_by=[])
        self.assertFalse(self._file(needinfo=False)["filed"])
        self.assertEqual(len(calls), 1)

    def test_a_failed_needinfo_never_loses_an_already_posted_comment(self):
        # The comment-on-existing path posts FIRST. If the needinfo PUT then raised, the
        # filing went unrecorded and the next run commented on the same bug a second time.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(4242)]
        bugzilla_apply._put_bug.side_effect = RuntimeError("code 51, no user named X")
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual((res["bug"], res["mode"]), (4242, "comment_on_existing"))
        self.assertIsNone(res["needinfo"])
        self.assertEqual(res["needinfo_failed"], "dev@moz.example")
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(len(self.filed), 1)                  # recorded => no second comment


class TestABugThatAlreadyNamesItsRegressor(_Base):
    """Bug 2068006, 2026-09-01. `regressed_by = 2056841` was set at 09:19 off a three-thread
    ABBA deadlock cycle read from the stacks; we commented at 10:27 naming a different bug at
    72%. The venue had already answered the only question our comment asks."""

    def test_no_comment_when_the_venue_already_has_a_regressor(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(4242, regressed_by=[2056841])]
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(res["bug"], 4242)
        self.assertEqual(res["regressor_already_named"], [2056841])
        self.assertIn("already names its regressor (bug 2056841)", res["skipped"])
        self.assertEqual((self.comments, self.puts, self.created), ([], [], []))

    def test_it_does_not_fall_through_to_a_NEW_bug(self):
        # The gate has to SKIP, not decline the venue. Dropping 4242 from the venue list would
        # send this straight down the file-a-new-bug branch and put a duplicate on BMO -- the
        # one outcome the whole venue search exists to avoid.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(4242, regressed_by=[2056841])]
        self.assertEqual(self.created, [])
        self.assertEqual(self.filed, [])
        self._file()
        self.assertEqual(self.created, [])
        self.assertEqual(self.filed, [])

    def test_an_empty_regressed_by_still_comments(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(4242, regressed_by=[])]
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (4242, "comment_on_existing"))
        self.assertEqual(len(self.comments), 1)

    def test_the_regression_KEYWORD_alone_is_not_an_answer(self):
        # "A regression happened" is the question we answer; `regressed_by` is the answer.
        # Gating on the keyword would silence us on every bug bugbot has ever touched.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(4242, keywords=["crash", "regression"])]
        self.assertEqual(self._file()["mode"], "comment_on_existing")

    def test_a_NEW_bug_is_unaffected(self):
        # No venue, no gate: `regressed_by` on some bug we are not writing in decides nothing.
        bugzilla_apply._open_bugs_for_signature.return_value = []
        self.assertEqual(self._file()["mode"], "new_bug")

    def test_an_incomplete_fix_still_comments(self):
        """That comment makes no causal claim — it says a shipped fix did not hold and the
        crash is still arriving, which is news to whoever named the original cause. Reached on
        an ABSTAIN, i.e. the branch where the verdict could not file at all."""
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(4242, regressed_by=[2056841])]
        # A COPY of the preview: this branch asserts "no regression claim" by writing through
        # the dict it was handed, and `_PREVIEW` is shared by every test in this module.
        with mock.patch.object(bugzilla_apply, "_incomplete_fix_bug",
                               return_value={"id": 2063862, "node": "abc",
                                             "pushdate": _RECENT, "predates_days": 3}), \
             mock.patch("crashclouseau.report_bug.build_bug_preview",
                        return_value=dict(_PREVIEW)):
            res = self._file(verdict="abstain", confidence=25)
        self.assertEqual((res["bug"], res["mode"]), (4242, "comment_on_existing"))
        self.assertEqual(len(self.comments), 1)


class TestTheNeedinfoNeverTakesSomebodyElses(_Base):
    """Bug 2068006, 2026-09-01. release-mgmt-account-bot needinfo'd jjalkanen at 09:43 to review
    the regressor and set severity; our comment-on-existing PUT at 10:27 sent
    ``{"name": "needinfo", "requestee": jstutte}`` and BMO, matching by flag TYPE, MOVED the
    existing flag — jjalkanen's question vanished and jstutte cleared ours 50 minutes later.

    Two rules come out of it: never overwrite (``new: true``), and never ask the same person
    twice (read the flags first)."""

    def setUp(self):
        super().setUp()
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(4242)]

    def test_the_flag_is_added_not_reassigned(self):
        res = self._file()
        self.assertEqual(res["needinfo"], "dev@moz.example")
        self.assertEqual(self.puts, [(4242, {"flags": [{"name": "needinfo", "status": "?",
                                                        "requestee": "dev@moz.example",
                                                        "new": True}]})])

    def test_somebody_elses_pending_needinfo_does_not_stop_ours(self):
        # The rule is per-PERSON, not per-bug: a triage question already asked of someone else
        # is exactly the case `new: true` exists for, and it must not silence our ask.
        bugzilla_apply._existing_needinfos.return_value = {"someone@moz.example"}
        res = self._file()
        self.assertEqual(res["needinfo"], "dev@moz.example")
        self.assertEqual(len(self.puts), 1)
        self.assertNotIn("needinfo_already_set", res)

    def test_a_pending_needinfo_on_our_own_requestee_is_not_asked_twice(self):
        bugzilla_apply._existing_needinfos.return_value = {"dev@moz.example"}
        res = self._file()
        self.assertEqual(self.puts, [])                        # no flag write at all
        self.assertEqual(res["needinfo_already_set"], "dev@moz.example")
        self.assertEqual(res["needinfo"], "dev@moz.example")   # they are still on the hook
        self.assertNotIn("needinfo_failed", res)
        self.assertEqual(len(self.comments), 1)                # the analysis is posted anyway
        self.assertEqual(len(self.filed), 1)

    def test_the_last_change_author_is_ccd_when_the_triage_owner_is_asked(self):
        preview = dict(_PREVIEW, cc=["author@moz.example"])
        with mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=preview):
            res = self._file()
        self.assertEqual(self.puts[-1], (4242, {"cc": {"add": ["author@moz.example"]}}))
        self.assertEqual(res["cc_added"], "author@moz.example")
        self.assertEqual(res["needinfo"], "dev@moz.example")

    def test_a_failed_cc_keeps_the_comment_and_the_needinfo(self):
        preview = dict(_PREVIEW, cc=["author@moz.example"])
        puts = self.puts

        def put(bug_id, changes, token):
            if "cc" in changes:
                raise RuntimeError("boom")
            puts.append((bug_id, changes))
            return bug_id
        with mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=preview), \
                mock.patch.object(bugzilla_apply, "_put_bug", side_effect=put):
            res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(res["cc_failed"], "author@moz.example")
        self.assertEqual(res["needinfo"], "dev@moz.example")
        self.assertEqual(len(self.comments), 1)

    def test_the_match_ignores_address_case(self):
        bugzilla_apply._existing_needinfos.return_value = {"dev@moz.example"}
        preview = dict(_PREVIEW, needinfo_email="Dev@Moz.Example")
        with mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=preview):
            res = self._file()
        self.assertEqual(res["needinfo_already_set"], "Dev@Moz.Example")
        self.assertEqual(self.puts, [])

    def test_an_unreadable_flag_list_skips_the_needinfo_and_keeps_the_comment(self):
        # Fail CLOSED: with no flag list there is no evidence the person is not already
        # needinfo'd. The comment is already posted, so this must be recorded, not raised.
        bugzilla_apply._existing_needinfos.return_value = None
        res = self._file()
        self.assertTrue(res["filed"])
        self.assertEqual(self.puts, [])
        self.assertIsNone(res["needinfo"])
        self.assertEqual(res["needinfo_failed"], "dev@moz.example")
        self.assertEqual(len(self.filed), 1)

    def test_a_new_bug_is_never_flag_checked(self):
        # A bug that does not exist yet has no flags to collide with, and `new` is not a
        # create-time key. One request, and the created payload keeps its plain flag.
        bugzilla_apply._open_bugs_for_signature.return_value = []
        res = self._file()
        self.assertEqual(res["mode"], "new_bug")
        bugzilla_apply._existing_needinfos.assert_not_called()
        self.assertEqual(self.created[0]["flags"],
                         [{"name": "needinfo", "status": "?", "requestee": "dev@moz.example"}])


class TestTheFlagLookup(unittest.TestCase):
    """``_existing_needinfos`` itself — the read the duplicate rule rests on."""

    def _flags(self, flags, status=200):
        class _Resp:
            status_code = status

            def raise_for_status(self):
                if status >= 400:
                    raise RuntimeError("boom")

            def json(self):
                return {"bugs": [{"id": 4242, "flags": flags}]}

        self.calls = []

        def fake_get(url, **kw):
            self.calls.append((url, kw))
            return _Resp()

        with mock.patch.object(bugzilla_apply.net, "get", side_effect=fake_get):
            return bugzilla_apply._existing_needinfos(4242, "tok")

    def test_only_pending_needinfos_count(self):
        # A granted/denied needinfo and another flag type are not pending questions: `+`/`-`
        # is an ANSWERED one, and re-asking is the whole point of the comment.
        got = self._flags([
            {"name": "needinfo", "status": "?", "requestee": "Pending@moz.example"},
            {"name": "needinfo", "status": "+", "requestee": "answered@moz.example"},
            {"name": "needinfo", "status": "?"},                       # no requestee
            {"name": "in-testsuite", "status": "?", "requestee": "other@moz.example"},
        ])
        self.assertEqual(got, {"pending@moz.example"})

    def test_the_read_is_authenticated(self):
        # Logged out, BMO masks the requestee login, and a masked address matches nobody --
        # every needinfo would read as somebody else's and we would ask again.
        self._flags([])
        self.assertEqual(self.calls[0][1]["headers"]["X-Bugzilla-API-Key"], "tok")

    def test_a_failure_is_none_not_an_empty_set(self):
        # `set()` means "nobody is needinfo'd" and would let the PUT through; the caller has
        # to be able to tell that apart from "BMO did not answer".
        self.assertIsNone(self._flags([], status=500))


_UNSAFE = {"candidate": {"node": "n"},
           "corroborations": {"memory_unsafe": True,
                              "memory_unsafe_signals": ["fault address 0xe5e5e5e5e5e5e5e8 is "
                                                        "allocator poison"]}}


class TestTheSecurityVenue(_Base):
    """:mccr8 on bug 2065051: "Bugs on poison crashes like that should always be filed initially
    a security issue." We filed it public, at lead/70, holding a poison fault address."""

    def _restricted_preview(self, **over):
        pv = dict(_PREVIEW, groups=["core-security"], cc=["dev@moz.example"])
        pv.update(over)
        return pv

    def _file_unsafe(self, preview=None, dossier=None, **cfg_over):
        if cfg_over:
            bugzilla_apply.config.get_agent_autofile.return_value = _cfg(**cfg_over)
        # `report_bug` is imported lazily inside `autofile_bug`, so patch the module the
        # base class patched, not an attribute of `bugzilla_apply`.
        report_bug.build_bug_preview.return_value = (
            preview if preview is not None else self._restricted_preview())
        return bugzilla_apply.autofile_bug("u-1", _INFO, {}, dossier or _UNSAFE, "lead", 70)

    def test_groups_reaches_the_POSTED_BODY(self):
        """THE test. A key the preview sets and the payload filter drops is a silent no-op --
        that is how `blocks` and `regressed_by` were dead for weeks -- and for `groups` the
        silent no-op publishes a use-after-free. So this asserts the POST body, not the
        preview."""
        res = self._file_unsafe()
        self.assertTrue(res["filed"])
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.created[0]["groups"], ["core-security"])

    def test_cc_reaches_it_too_so_the_needinfo_ask_stays_reachable(self):
        # A requestee who cannot see a restricted bug makes Bugzilla reject the whole create,
        # and our retry strips `flags` -- so the bug would be filed restricted with no ask.
        self._file_unsafe()
        self.assertEqual(self.created[0]["cc"], ["dev@moz.example"])

    def test_an_ordinary_filing_carries_NEITHER_KEY(self):
        # Not `groups: []` -- absent. An ordinary payload must be byte-identical to what it was
        # before the security venue existed.
        self._file()
        self.assertNotIn("groups", self.created[0])
        self.assertNotIn("cc", self.created[0])

    def test_no_resolvable_security_group_means_NO_FILING(self):
        """The fail-safe. A lost lead is recoverable -- the next crash on this signature files
        again -- and a public use-after-free is not. Treeherder makes the same call, answering
        HTTP 400 rather than falling through."""
        res = self._file_unsafe(preview=dict(_PREVIEW))       # no `groups` key at all
        self.assertFalse(res["filed"])
        self.assertIn("security group", res["skipped"])
        self.assertEqual(self.created, [])
        self.assertEqual(self.comments, [])

    def test_a_named_regressor_on_the_public_bug_does_not_swallow_the_restricted_filing(self):
        """The regressor gate must not fire ahead of this branch. Skipping there would produce
        NOTHING for a memory-safety crash — no restricted bug, no comment, no record — which is
        the regression the `mode == "skip"` carve-out above it was written to stop."""
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature",
                               return_value=[{"id": 2064600, "creation_time": _RECENT,
                                              "product": "Core", "keywords": [],
                                              "regressed_by": [2056841]}]):
            res = self._file_unsafe()
        self.assertEqual(self.comments, [], "must not comment on the public bug")
        self.assertTrue(res["filed"])
        self.assertEqual(res["mode"], "new_bug")
        self.assertEqual(res["public_venue_declined"], 2064600)
        self.assertEqual(self.created[0]["groups"], ["core-security"])

    def test_the_public_venue_is_declined_and_a_restricted_bug_filed_instead(self):
        """Restricted analysis gets a new bug rather than a comment on the public venue."""
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature",
                               return_value=[{"id": 2064600, "creation_time": _RECENT,
                                              "product": "Core", "keywords": []}]):
            res = self._file_unsafe()
        self.assertEqual(self.comments, [], "must not comment on the public bug")
        self.assertTrue(res["filed"])
        self.assertEqual(res["mode"], "new_bug")
        self.assertEqual(res["public_venue_declined"], 2064600)
        self.assertEqual(self.created[0]["groups"], ["core-security"])
        # Reference the public venue in restricted text, without a see_also link.
        self.assertNotIn("see_also", self.created[0])
        created = self.created[0]
        self.assertTrue(created["description"].startswith("Bug 2064600 tracks this crash."))
        self.assertTrue(created["summary"].startswith("Restricted analysis of bug 2064600: "))

    def test_an_ordinary_crash_still_comments_on_the_public_bug(self):
        with mock.patch.object(bugzilla_apply, "_open_bugs_for_signature",
                               return_value=[{"id": 2064600, "creation_time": _RECENT,
                                              "product": "Core", "keywords": []}]):
            res = self._file()
        self.assertEqual(res["mode"], "comment_on_existing")
        self.assertEqual(len(self.comments), 1)

    def test_the_decision_is_recorded_on_the_dossier(self):
        res = self._file_unsafe()
        self.assertEqual(res["security_groups"], ["core-security"])
        self.assertTrue(res["memory_unsafe_signals"])
        self.assertNotIn("candidate", self.filed[0][1])

    def test_the_needinfo_retry_does_not_strip_the_restriction(self):
        """`_create_bug_keeping_the_bug` retries by stripping `flags`. If a future "retry
        without whatever BMO objected to" generalisation ever strips `groups` too, it would
        silently invert this feature into the worst possible bug."""
        calls = []

        def refuse_once(payload, token):
            calls.append(payload)
            if "flags" in payload:
                # `status=400` because only a 4xx is retried: on a 5xx we cannot tell whether
                # the POST landed, so re-posting could file the bug twice.
                raise bugzilla_apply.BugzillaRejected("code 51, no user named X", status=400)
            return 999

        with mock.patch.object(bugzilla_apply, "_create_bug", side_effect=refuse_once):
            res = self._file_unsafe()
        self.assertTrue(res["filed"])
        self.assertGreaterEqual(len(calls), 2)
        for body in calls:                       # every rung of the ladder keeps the group
            self.assertEqual(body["groups"], ["core-security"])
        self.assertNotIn("flags", calls[-1])


class TestTheSecurityGroupIsReadFromBMO(unittest.TestCase):
    """Production BMO's `default_security_group` is per product: Core is `core-security` while
    Firefox, Toolkit and DevTools are `firefox-core-security` (measured 2026-08-24). A hardcoded
    `core-security` looks right -- it is accepted in every product on the allizom clone, whose
    group configuration is not production's -- and would make BMO refuse the create outright
    (401, code 120, no bug) for every non-Core filing."""

    def setUp(self):
        report_bug._SEC_GROUP_CACHE.clear()
        self.addCleanup(report_bug._SEC_GROUP_CACHE.clear)

    @staticmethod
    def _resp(payload):
        r = mock.MagicMock()
        r.json.return_value = payload
        return r

    def test_it_reads_the_products_own_group(self):
        with mock.patch.object(report_bug.net, "get", return_value=self._resp(
                {"products": [{"name": "Firefox",
                               "default_security_group": "firefox-core-security"}]})) as g:
            self.assertEqual(report_bug.security_group("Firefox"), "firefox-core-security")
        self.assertIn("/product/Firefox", g.call_args[0][0])
        # The BUG endpoint trimmed off: `_bz_rest()` is ".../rest/bug", and leaving it on gets
        # 404 code 32614, which the except-clause would turn into "no group" and hence "no bug".
        self.assertNotIn("/bug/product", g.call_args[0][0])

    def test_a_product_with_no_group_answers_None_so_the_filer_refuses(self):
        with mock.patch.object(report_bug.net, "get",
                               return_value=self._resp({"products": []})):
            self.assertIsNone(report_bug.security_group("Fenix"))

    def test_a_read_failure_is_NOT_cached(self):
        """Unlike an unreadable bug, this is stable configuration read over a flaky network.
        Caching the failure would let one blip disable security filing for the dyno's life."""
        with mock.patch.object(report_bug.net, "get", side_effect=RuntimeError("BMO 503")):
            self.assertIsNone(report_bug.security_group("Core"))
        self.assertEqual(report_bug._SEC_GROUP_CACHE, {})
        with mock.patch.object(report_bug.net, "get", return_value=self._resp(
                {"products": [{"name": "Core", "default_security_group": "core-security"}]})):
            self.assertEqual(report_bug.security_group("Core"), "core-security")

    def test_a_successful_read_is_cached(self):
        with mock.patch.object(report_bug.net, "get", return_value=self._resp(
                {"products": [{"name": "Core", "default_security_group": "core-security"}]})) as g:
            report_bug.security_group("Core")
            report_bug.security_group("Core")
        self.assertEqual(g.call_count, 1)


class TestTokenResolution(unittest.TestCase):
    """Where the write token comes from.

    The reason this class exists: ``AUTOFILE_BUGS`` was armed on 08-05 with the key in
    ``LIBMOZDATA_CFG_BUGZILLA_TOKEN``, and every crash for the next day skipped with "no
    Bugzilla API token configured" — 13 rung-70 verdicts, 0 filings. libmozdata installs
    ``ConfigIni`` as its global provider and never calls ``set_config``, so the
    ``LIBMOZDATA_CFG_*`` variables its ``ConfigEnv`` class documents are read by nobody.
    Nothing about that failure was visible from either end: the variable was set, and
    ``libmozdata.config.get`` returned "" without complaint."""

    def _resolve(self, env, ini=""):
        with mock.patch.dict(os.environ, env, clear=False):
            for k in ("BUGZILLA_TOKEN", "LIBMOZDATA_CFG_BUGZILLA_TOKEN"):
                if k not in env:
                    os.environ.pop(k, None)
            with mock.patch.object(cconfig.libmozdata.config, "get", return_value=ini):
                return cconfig.get_bugzilla_token()

    def test_the_libmozdata_env_var_is_honoured(self):
        # The name libmozdata WOULD read if it read the environment at all.
        self.assertEqual(
            self._resolve({"LIBMOZDATA_CFG_BUGZILLA_TOKEN": "from-lmd-env"}),
            "from-lmd-env")

    def test_our_own_env_var_is_honoured(self):
        # Mirrors SOCORRO_TOKEN, the convention crashclouseau/__init__.py already uses.
        self.assertEqual(self._resolve({"BUGZILLA_TOKEN": "from-env"}), "from-env")

    def test_our_own_env_var_wins(self):
        self.assertEqual(
            self._resolve({"BUGZILLA_TOKEN": "ours",
                           "LIBMOZDATA_CFG_BUGZILLA_TOKEN": "theirs"}), "ours")

    def test_the_ini_still_works(self):
        # Unset environment -> ~/.mozdata.ini, which is how this runs locally.
        self.assertEqual(self._resolve({}, ini="from-ini"), "from-ini")

    def test_nothing_configured_is_empty_not_none(self):
        # `autofile_bug` tests `if not token`, and apply puts it in a header; None there
        # would be a TypeError deep in requests instead of a clean skip.
        self.assertEqual(self._resolve({}, ini=None), "")

    def test_the_writers_go_through_the_resolver(self):
        # The bug was one call site reading the token a way that could not work. Assert
        # no writer has drifted back to libmozdata's config directly.
        for mod in (bugzilla_apply, report_bug):
            src = inspect.getsource(mod)
            self.assertNotIn('"Bugzilla", "token"', src, mod.__name__)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(_is_postgres(), "the filed_bug JSONB query needs a disposable Postgres")
class TestAlreadyCommentedRoundTrip(unittest.TestCase):
    """``Dossier.already_commented`` against a real backend — the gate above is only as good as
    this query, and a JSONB path predicate cannot be exercised on sqlite."""

    SIG = "Autofile::Commented"
    OTHER = "Autofile::Other"
    BUILDID = datetime(2026, 8, 18, 9, 20, tzinfo=timezone.utc)
    VERSION = "9.9.9afc"

    def setUp(self):
        models.create()
        self._clean()
        self.sig = models.Signature.get_id(self.SIG)
        self.other_sig = models.Signature.get_id(self.OTHER)
        self.build = models.Build(self.BUILDID, "Firefox", "nightly", self.VERSION, None)
        db.session.add(self.build)
        db.session.commit()

    def _clean(self):
        db.session.rollback()
        db.session.query(models.Build).filter(
            models.Build.buildid == self.BUILDID,
            models.Build.product == "Firefox",
            models.Build.channel == "nightly",
        ).delete(synchronize_session=False)
        db.session.commit()

    def tearDown(self):
        self._clean()

    def _filed(self, name, info, sigid=None, proto=None):
        """A done dossier carrying ``filed_bug``, exactly as ``record_filed_bug`` writes it."""
        u = models.UUID(name, sigid or self.sig, proto or name, self.build.id)
        db.session.add(u)
        db.session.commit()
        models.Dossier.upsert(name, payload={"dossier": {}}, status="done")
        models.Dossier.record_filed_bug(name, info)
        return name

    @staticmethod
    def _info(bug, signature, filed=True, mode="comment_on_existing"):
        return {"filed": filed, "bug": bug, "signature": signature, "mode": mode}

    def test_analysis_history_matches_the_build_and_preserves_the_published_candidate(self):
        bug = 2062934
        buildid = self.BUILDID.strftime("%Y%m%d%H%M%S")
        filing = dict(self._info(bug, self.SIG), buildid=buildid, channel="nightly",
                      product="Firefox", at="2026-08-19T10:00:00+00:00")
        candidate = {"node": "51d06fef08b9", "bug": 42}
        published = self._filed("afc-published", dict(filing, candidate=candidate))
        legacy = self._filed("afc-legacy", filing)
        for uuid, overrides in (
                ("afc-signature", {"signature": self.OTHER}), ("afc-mode", {"mode": "same_defect"}),
                ("afc-build", {"buildid": "20260818194200"}), ("afc-channel", {"channel": "beta"}),
                ("afc-product", {"product": "Fenix"}), ("afc-skip", {"filed": False}),
                ("afc-bug", {"bug": bug + 1})):
            self._filed(uuid, dict(filing, **overrides))
        models.Dossier.upsert(published, payload={"dossier": {"candidate": {"node": "rerun"}}},
                              status="done")
        self.assertEqual(models.Dossier.filings_on_bug_for_build(
            bug, self.SIG, buildid, "nightly", "Firefox"), [
            {"uuid": published, "at": "2026-08-19", **candidate},
            {"uuid": legacy, "at": "2026-08-19", "node": "", "bug": None},
        ])

    def test_a_comment_we_posted_is_found(self):
        self._filed("afc-0001-aaaa-bbbb-ccccddddeeee", self._info(2062934, self.SIG))
        found = models.Dossier.already_commented(2062934, self.SIG)
        self.assertEqual(found, {"uuid": "afc-0001-aaaa-bbbb-ccccddddeeee"})

    def test_a_bug_we_FILED_ourselves_counts_too(self):
        # Two of the three real double-comments were a second cluster commenting on a bug the
        # first cluster had just created.
        self._filed("afc-0002-aaaa-bbbb-ccccddddeeee",
                    self._info(2064537, self.SIG, mode="new_bug"))
        self.assertTrue(models.Dossier.already_commented(2064537, self.SIG))

    def test_another_bug_is_not_a_match(self):
        self._filed("afc-0003-aaaa-bbbb-ccccddddeeee", self._info(2062934, self.SIG))
        self.assertIsNone(models.Dossier.already_commented(2063003, self.SIG))

    def test_a_successful_RERUN_does_not_forget_that_it_filed(self):
        """THE BUG THAT PUT A SECOND COMMENT ON BUG 2065072.

        `Dossier.upsert` replaces the payload wholesale, so when a retriggered run FINISHED it
        dropped `payload["filed_bug"]` -- and with it both idempotence keys, since
        `already_filed` reads that key on this row and `already_commented` scans the same key
        across rows. On 2026-08-24 the retrigger of `a4ac8c69-...` re-posted its analysis onto
        the bug we had filed from that very crash four days earlier, and the component owner
        replied "No need for it to post again".

        The asymmetry that hid it: the REAPER path was always safe, because a crashed run never
        reaches this write, so `filed_bug` survived exactly the case the guard was built for.
        Only a re-run that SUCCEEDS destroyed it."""
        uuid = "afc-0009-aaaa-bbbb-ccccddddeeee"
        self._filed(uuid, self._info(2065072, self.SIG, mode="new_bug"))
        self.assertTrue(models.Dossier.already_filed(uuid))

        # The re-run completes and writes a fresh payload that knows nothing about Bugzilla.
        models.Dossier.upsert(uuid, payload={"dossier": {"verdict": {}}}, status="done")
        db.session.expire_all()

        self.assertEqual(models.Dossier.already_filed(uuid)["bug"], 2065072)
        self.assertEqual(models.Dossier.already_commented(2065072, self.SIG), {"uuid": uuid})
        # The new payload still landed.
        row = models.Dossier.get_by_uuid(uuid)
        self.assertEqual(row.payload["dossier"], {"verdict": {}})

    def test_a_caller_that_supplies_a_new_filed_bug_still_wins(self):
        """Sticky must not mean frozen: the proposed payload is on the RIGHT of `||`."""
        uuid = "afc-0010-aaaa-bbbb-ccccddddeeee"
        self._filed(uuid, self._info(2065072, self.SIG, mode="new_bug"))
        models.Dossier.upsert(uuid, payload={"filed_bug": self._info(2066051, self.SIG)},
                              status="done")
        db.session.expire_all()
        self.assertEqual(models.Dossier.already_filed(uuid)["bug"], 2066051)

    def test_a_run_that_never_filed_gets_no_null_filed_bug_key(self):
        """`jsonb_strip_nulls` is load-bearing. Without it every upsert would store
        `{"filed_bug": null}`, and `payload ? 'filed_bug'` -- the predicate behind
        `filed_bugs_since` and `filed_bug_rows` -- would start matching every dossier ever
        written, i.e. the autofile audit trail would report the whole table."""
        uuid = "afc-0011-aaaa-bbbb-ccccddddeeee"
        u = models.UUID(uuid, self.sig, uuid, self.build.id)
        db.session.add(u)
        db.session.commit()
        models.Dossier.upsert(uuid, payload={"dossier": {}}, status="done")
        models.Dossier.upsert(uuid, payload={"dossier": {"again": True}}, status="done")
        db.session.expire_all()
        row = models.Dossier.get_by_uuid(uuid)
        self.assertNotIn("filed_bug", row.payload)
        self.assertNotIn(uuid, [r["uuid"] for r in models.Dossier.filed_bug_rows()])

    def test_the_sticky_set_is_exactly_the_two_decided_keys(self):
        """`reset_for_retrigger` deliberately POPS `reap_attempts` ("an operator retrigger earns
        a fresh give-up budget"), `error` and `run_started`. Making any of those sticky would
        silently undo a deliberate clear, so widening this set is a decision, not a tidy-up.
        `run_options` (2026-09-08) is the second decision: the operator's instruction for a
        crash's runs must outlive the run it instructs (tests/test_trigger_api.py)."""
        self.assertEqual(models.Dossier._STICKY_PAYLOAD_KEYS, ("filed_bug", "run_options"))

    def test_another_signature_on_the_same_bug_is_not_a_match(self):
        # One defect, several signatures: a second signature arriving on the same bug is real
        # information, and only happens once the bug already lists it.
        self._filed("afc-0004-aaaa-bbbb-ccccddddeeee", self._info(2062934, self.SIG))
        self.assertIsNone(models.Dossier.already_commented(2062934, self.OTHER))

    def test_a_SKIPPED_filing_does_not_block_the_comment_it_declined(self):
        self._filed("afc-0005-aaaa-bbbb-ccccddddeeee",
                    {"filed": False, "skipped": "daily cap 3 reached",
                     "bug": 2062934, "signature": self.SIG})
        self.assertIsNone(models.Dossier.already_commented(2062934, self.SIG))

    def test_a_dossier_with_no_filed_bug_at_all_is_ignored(self):
        u = "afc-0006-aaaa-bbbb-ccccddddeeee"
        db.session.add(models.UUID(u, self.sig, u, self.build.id))
        db.session.commit()
        models.Dossier.upsert(u, payload={"dossier": {}}, status="done")
        self.assertIsNone(models.Dossier.already_commented(2062934, self.SIG))

    def test_the_bug_id_is_matched_as_a_number_not_a_prefix(self):
        self._filed("afc-0007-aaaa-bbbb-ccccddddeeee", self._info(206293, self.SIG))
        self.assertIsNone(models.Dossier.already_commented(2062934, self.SIG))

    def test_no_venue_and_no_signature_ask_nothing(self):
        self.assertIsNone(models.Dossier.already_commented(None, self.SIG))
        self.assertIsNone(models.Dossier.already_commented(2062934, ""))


# ---------------------------------------------------------------------------------------------
# Bug 2070711 (2026-09-09): filed past our own 2069647, which :teoxoy had resolved DUPLICATE of
# 1976766 two days earlier, and past 1976766 itself, which had carried the signature since the
# same minute. Comment 3 there: "the bot is not checking / tracking previous issues that have
# been closed as duplicates or other bugs that contain the signature already".

_DUP_LANDED = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)   # 36b14b9bf5f9, bug 2066780


def _target(bid=1976766, created="2025-07-10T21:17:31Z", since="2026-09-07T11:37:42Z",
            via=(2069647,)):
    row = _bug(bid, created)
    if since:
        row["venue_since"] = since
    row["via_duplicates"] = list(via)
    return row


class TestADuplicateOnTheSignatureIsTheHumansVerdict(_Base):
    """A bug on this signature that a human resolved DUPLICATE of bug N ties the signature to
    N, and the tie is dated by the dup — not by N's own filing."""

    def setUp(self):
        super().setUp()
        bugzilla_apply._candidate_landed.return_value = _DUP_LANDED

    def test_a_dup_resolved_after_the_cause_landed_makes_its_target_the_venue(self):
        # 1976766: filed 2025-07-10, fourteen months before the cause. Rejected on creation
        # time; accepted because our 2069647 was duped into it on 2026-09-07, after the cause.
        bugzilla_apply._open_bugs_for_signature.return_value = [_target()]
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (1976766, "comment_on_existing"))
        self.assertEqual(res["venue_via_duplicates"], [2069647])
        self.assertEqual(self.created, [])
        self.assertEqual([b for b, _ in self.comments], [1976766])

    def test_a_dup_resolved_long_before_the_cause_rescues_nothing(self):
        # A 2023 signature duped into a 2023 bug still predates a 2026 regressor: the clock
        # moved from the bug's filing to the dup, and both are old.
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _target(since="2023-03-01T00:00:00Z")]
        res = self._file()
        self.assertEqual(res["mode"], "new_bug")
        self.assertEqual(res["predating_bugs"], [1976766])
        self.assertNotIn("venue_via_duplicates", res)

    def test_a_target_without_a_dated_tie_is_judged_on_its_own_clock(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_target(since=None)]
        self.assertEqual(self._file()["mode"], "new_bug")

    def test_our_own_duped_filing_is_our_analysis_on_the_target(self):
        # 2069647 is OURS (`already_commented(2069647, sig)` is truthy), so the venue already
        # carries the analysis through its duplicate list: no second comment, no second bug.
        bugzilla_apply._open_bugs_for_signature.return_value = [_target()]
        bugzilla_apply.models.Dossier.already_commented.side_effect = (
            lambda bug, sig: {"uuid": "u-0"} if bug == 2069647 else None)
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual((res["bug"], res["via_duplicate"]), (1976766, 2069647))
        self.assertIn("duplicate of bug 1976766", res["skipped"])
        self.assertEqual((self.created, self.comments), ([], []))

    def test_somebody_elses_dup_does_not_count_as_our_comment(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_target(via=(2059377,))]
        bugzilla_apply.models.Dossier.already_commented.side_effect = (
            lambda bug, sig: {"uuid": "u-0"} if bug == 2069647 else None)
        self.assertEqual(self._file()["mode"], "comment_on_existing")

    def test_the_skip_policy_sees_the_target_as_the_open_bug(self):
        # `skip` means "an open bug exists, write nothing", and a bug the signature was duped
        # into exists as much as one carrying the signature itself.
        bugzilla_apply._open_bugs_for_signature.return_value = [_target()]
        res = self._file(comment_on_existing="skip")
        self.assertEqual((res["filed"], res["bug"]), (False, 1976766))
        self.assertEqual((self.created, self.comments), ([], []))


def _bmo(bugs, faults=None):
    resp = mock.Mock()
    resp.raise_for_status = lambda: None
    resp.json.return_value = {"bugs": bugs, "faults": faults or []}
    return resp


class TestTheDuplicateLookup(unittest.TestCase):
    """`_open_bugs_for_signature` with the network faked: the direct open search, then the
    DUPLICATE search, then the targets by id."""

    SIG = "wgpu_bindings::server::wgpu_server_buffer_get_mapped_range"

    def _serve(self, open_rows, dup_rows, by_id, fail_dups=False):
        def get(url, params=None, **kw):
            self.calls.append(dict(params or {}))
            if "id" in (params or {}):
                ids = [int(x) for x in params["id"].split(",")]
                return _bmo([by_id[i] for i in ids if i in by_id],
                            faults=[{"id": i} for i in ids if i not in by_id])
            if (params or {}).get("resolution") == "DUPLICATE":
                if fail_dups:
                    raise requests.ConnectionError("bmo down")
                return _bmo(dup_rows)
            return _bmo(open_rows)
        self.calls = []
        return mock.patch.object(bugzilla_apply.net, "get", side_effect=get)

    def _dup(self, bid, dupe_of, resolved, sig=None):
        return {"id": bid, "dupe_of": dupe_of, "cf_last_resolved": resolved,
                "cf_crash_signature": "[@ {}]".format(sig or self.SIG),
                "summary": "Crash in [@ {}]".format(sig or self.SIG)}

    def _open(self, bid, created, product="Core", **more):
        row = {"id": bid, "creation_time": created, "product": product, "keywords": [],
               "regressed_by": [], "status": "NEW", "resolution": "", "summary": "x",
               "cf_crash_signature": "[@ {}]".format(self.SIG)}
        row.update(more)
        return row

    def test_a_target_the_direct_search_also_found_gains_the_dated_tie(self):
        # The real 2070711 state: 1976766 carried the signature AND was 2069647's dup target.
        t = self._open(1976766, "2025-07-10T21:31:00Z", keywords=["topcrash"])
        with self._serve([t], [self._dup(2069647, 1976766, "2026-09-07T11:37:42Z")],
                         {1976766: t}):
            rows = bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual([r["id"] for r in rows], [1976766])
        self.assertEqual(rows[0]["via_duplicates"], [2069647])
        self.assertEqual(sigage.to_datetime(rows[0]["venue_since"]),
                         datetime(2026, 9, 7, 11, 37, 42, tzinfo=timezone.utc))
        self.assertEqual(rows[0]["keywords"], ["topcrash"])

    def test_a_target_the_direct_search_missed_is_added_in_id_order(self):
        # The hygiene failure this is for: the duper never copied the signature onto N.
        t = self._open(1900000, "2025-01-01T00:00:00Z", cf_crash_signature="[@ Other]")
        other = self._open(2000000, "2026-09-01T00:00:00Z")
        with self._serve([other], [self._dup(2050000, 1900000, "2026-09-06T00:00:00Z")],
                         {1900000: t}):
            rows = bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual([r["id"] for r in rows], [1900000, 2000000])
        self.assertEqual(rows[0]["via_duplicates"], [2050000])
        self.assertNotIn("via_duplicates", rows[1])
        self.assertEqual(set(rows[0]) - set(rows[1]), {"venue_since", "via_duplicates"})

    def test_several_dups_into_one_target_date_the_tie_by_the_latest(self):
        t = self._open(1900000, "2025-01-01T00:00:00Z")
        dups = [self._dup(2050000, 1900000, "2026-05-01T00:00:00Z"),
                self._dup(2060000, 1900000, "2026-09-06T00:00:00Z")]
        with self._serve([], dups, {1900000: t}):
            rows = bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual(rows[0]["via_duplicates"], [2050000, 2060000])
        self.assertEqual(sigage.to_datetime(rows[0]["venue_since"]),
                         datetime(2026, 9, 6, tzinfo=timezone.utc))

    def test_a_chain_of_dups_is_followed_to_the_open_bug(self):
        middle = self._open(1950000, "2026-01-01T00:00:00Z", status="RESOLVED",
                            resolution="DUPLICATE", dupe_of=1900000,
                            cf_last_resolved="2026-09-08T00:00:00Z")
        end = self._open(1900000, "2025-01-01T00:00:00Z")
        with self._serve([], [self._dup(2050000, 1950000, "2026-09-06T00:00:00Z")],
                         {1950000: middle, 1900000: end}):
            rows = bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual([r["id"] for r in rows], [1900000])
        self.assertEqual(rows[0]["via_duplicates"], [1950000, 2050000])
        self.assertEqual(sigage.to_datetime(rows[0]["venue_since"]),
                         datetime(2026, 9, 8, tzinfo=timezone.utc))
        self.assertEqual(len([c for c in self.calls if "id" in c]), 2)

    def test_a_target_reached_twice_merges_both_ties(self):
        # Today's real state: 2070711 -> 2069647 -> 1976766 beside 2069647 -> 1976766.
        end = self._open(1976766, "2025-07-10T21:17:31Z")
        mid = self._open(2069647, "2026-09-05T19:20:14Z", status="RESOLVED",
                         resolution="DUPLICATE", dupe_of=1976766,
                         cf_last_resolved="2026-09-07T11:37:42Z")
        dups = [self._dup(2069647, 1976766, "2026-09-07T11:37:42Z"),
                self._dup(2070711, 2069647, "2026-09-10T09:27:31Z")]
        with self._serve([], dups, {1976766: end, 2069647: mid}):
            rows = bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual([r["id"] for r in rows], [1976766])
        self.assertEqual(rows[0]["via_duplicates"], [2069647, 2070711])
        self.assertEqual(sigage.to_datetime(rows[0]["venue_since"]),
                         datetime(2026, 9, 10, 9, 27, 31, tzinfo=timezone.utc))

    def test_a_dup_cycle_terminates(self):
        a = self._open(1, "2026-01-01T00:00:00Z", status="RESOLVED", resolution="DUPLICATE",
                       dupe_of=2, cf_last_resolved="2026-09-01T00:00:00Z")
        b = self._open(2, "2026-01-01T00:00:00Z", status="RESOLVED", resolution="DUPLICATE",
                       dupe_of=1, cf_last_resolved="2026-09-01T00:00:00Z")
        with self._serve([], [self._dup(3, 1, "2026-09-06T00:00:00Z")], {1: a, 2: b}):
            self.assertEqual(bugzilla_apply._open_bugs_for_signature(self.SIG), [])

    def test_a_closed_target_is_not_a_venue(self):
        # FIXED (or INVALID, WORKSFORME...) is a closed bug; the fixed-after-build question
        # belongs to `_fixed_after_build_bug`, and a restricted target is a fault, not a row.
        fixed = self._open(1900000, "2025-01-01T00:00:00Z", status="RESOLVED",
                           resolution="FIXED", cf_last_resolved="2026-09-08T00:00:00Z")
        dups = [self._dup(2050000, 1900000, "2026-09-06T00:00:00Z"),
                self._dup(2050001, 1234567, "2026-09-06T00:00:00Z")]   # 1234567 restricted
        with self._serve([], dups, {1900000: fixed}):
            self.assertEqual(bugzilla_apply._open_bugs_for_signature(self.SIG), [])

    def test_a_dup_that_only_substring_matches_is_not_about_this_signature(self):
        t = self._open(1900000, "2025-01-01T00:00:00Z")
        longer = self._dup(2050000, 1900000, "2026-09-06T00:00:00Z",
                           sig=self.SIG + " | mozilla::webgpu::WebGPUParent::MapCallback")
        with self._serve([], [longer], {1900000: t}):
            self.assertEqual(bugzilla_apply._open_bugs_for_signature(self.SIG), [])

    def test_the_dup_lookup_fails_open_to_the_direct_rows(self):
        direct = self._open(2000000, "2026-09-01T00:00:00Z")
        with self._serve([direct], [], {}, fail_dups=True):
            rows = bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual([r["id"] for r in rows], [2000000])

    def test_no_dups_costs_no_extra_request(self):
        direct = self._open(2000000, "2026-09-01T00:00:00Z")
        with self._serve([direct], [], {}):
            bugzilla_apply._open_bugs_for_signature(self.SIG)
        self.assertEqual([c.get("resolution") for c in self.calls], ["---", "DUPLICATE"])


class TestASignatureAttachedAfterTheCauseLanded(_Base):
    """The other half of comment 3: 1976766 "contained the signature already" — added by hand on
    2026-09-07 11:39, after the cause landed. The attachment dates the bug's relationship to the
    signature the way a reopen dates its life."""

    def setUp(self):
        super().setUp()
        bugzilla_apply._candidate_landed.return_value = _DUP_LANDED
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1976766, "2025-07-10T21:17:31Z")]

    def test_a_signature_attached_after_the_cause_rescues_the_bug(self):
        bugzilla_apply._signature_attached.return_value = datetime(
            2026, 9, 7, 11, 39, 5, tzinfo=timezone.utc)
        res = self._file()
        self.assertEqual((res["bug"], res["mode"]), (1976766, "comment_on_existing"))
        bugzilla_apply._signature_attached.assert_called_once_with(1976766, "Foo::Bar")

    def test_a_signature_attached_long_before_the_cause_rescues_nothing(self):
        bugzilla_apply._signature_attached.return_value = datetime(
            2025, 12, 1, tzinfo=timezone.utc)
        self.assertEqual(self._file()["mode"], "new_bug")

    def test_the_rescue_is_only_asked_about_a_bug_the_age_test_rejected(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2069000, "2026-09-01T00:00:00Z")]
        self.assertEqual(self._file()["mode"], "comment_on_existing")
        self.assertFalse(bugzilla_apply._signature_attached.called)

    def test_the_chooser_does_not_ask_without_a_signature(self):
        # Direct callers that pass no signature (spike escalation's tests, the beta pushdate
        # study) keep their exact behaviour and their exact request count.
        got = bugzilla_apply._bug_for_this_regression(
            [_bug(1976766, "2025-07-10T21:17:31Z")], _DUP_LANDED, 30)
        self.assertEqual(got, (None, [1976766]))
        self.assertFalse(bugzilla_apply._signature_attached.called)


class TestReadingTheAttachmentOffTheHistory(unittest.TestCase):
    SIG = "wgpu_bindings::server::wgpu_server_buffer_get_mapped_range"

    @staticmethod
    def _change(when, removed, added, field="cf_crash_signature"):
        return {"when": when, "who": "t@example",
                "changes": [{"field_name": field, "removed": removed, "added": added}]}

    def _attached(self, history):
        with mock.patch.object(bugzilla_apply, "_bug_history", return_value=history):
            return bugzilla_apply._signature_attached(1976766, self.SIG)

    def test_the_real_1976766_history(self):
        # BMO records the WHOLE old and new field, CRLF-joined.
        history = [
            self._change("2025-07-11T02:15:24Z", "",
                         "[@ mozilla::webgpu::WebGPUParent::MapCallback ]"),
            self._change("2026-09-07T11:34:43Z", "NEW", "ASSIGNED", field="status"),
            self._change("2026-09-07T11:39:05Z",
                         "[@ mozilla::webgpu::WebGPUParent::MapCallback ]",
                         "[@ mozilla::webgpu::WebGPUParent::MapCallback ]\r\n[@ {}]".format(
                             self.SIG)),
        ]
        self.assertEqual(self._attached(history),
                         datetime(2026, 9, 7, 11, 39, 5, tzinfo=timezone.utc))

    def test_a_signature_there_from_the_start_has_no_attachment(self):
        history = [self._change("2026-09-07T11:34:43Z", "NEW", "ASSIGNED", field="status"),
                   self._change("2026-09-08T00:00:00Z", "[@ {}]".format(self.SIG),
                                "[@ {}]\r\n[@ Other]".format(self.SIG))]
        self.assertIsNone(self._attached(history))
        self.assertIsNone(self._attached([]))

    def test_a_removal_is_not_an_attachment_and_the_latest_add_wins(self):
        history = [
            self._change("2026-01-01T00:00:00Z", "", "[@ {}]".format(self.SIG)),
            self._change("2026-02-01T00:00:00Z", "[@ {}]".format(self.SIG), ""),
            self._change("2026-09-07T00:00:00Z", "[@ Other]",
                         "[@ Other]\r\n[@ {} ]".format(self.SIG)),        # trailing space form
        ]
        self.assertEqual(self._attached(history), datetime(2026, 9, 7, tzinfo=timezone.utc))

    def test_a_longer_signature_is_not_this_one(self):
        history = [self._change("2026-09-07T00:00:00Z", "",
                                "[@ {} | mozilla::webgpu::WebGPUParent::MapCallback]".format(
                                    self.SIG))]
        self.assertIsNone(self._attached(history))

    def test_an_unreadable_history_is_no_attachment(self):
        self.assertIsNone(self._attached(None))
        self.assertIsNone(bugzilla_apply._signature_attached(1976766, ""))


_OURS = {"uuid": "u-0", "bug": "2072488"}


class TestOurOwnBugOutOfSight(_Base):
    """THE FIVE RESTRICTED BUGS OF 2026-09-16. 2072488 was filed at 03:02Z for a poison-address
    crash on `core::ptr::drop_in_place | ... | style_traits::owned_slice::impl$1::drop`,
    restricted to core-security; 2072492, 2072493, 2072502 and 2072521 followed by 08:01Z, one
    per proto-signature cluster of the same nightly build, each needinfo'ing the same developer.
    `_open_bugs_for_signature` is unauthenticated by design and so saw none of them, and
    `already_filed_for_signature` -- whose docstring names this very case -- was consulted only
    on a `skip` channel. Nightly comments, so nightly never asked."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(bugzilla_apply, "_bugs_by_id", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        bugzilla_apply.models.Dossier.already_filed_for_signature.return_value = dict(_OURS)

    def _ours_reads(self, resolution):
        bugzilla_apply._bugs_by_id.return_value = [
            {"id": 2072488, "status": "RESOLVED" if resolution else "NEW",
             "resolution": resolution}]

    def test_a_restricted_bug_of_ours_stops_the_second_bug(self):
        # `_bugs_by_id` OMITS an id anonymous BMO may not read (live probe 2026-09-16:
        # `id=2072488,1976766` returned one row and an EMPTY `faults`), so "absent" is the
        # restricted signal. Both the withheld re-crash (the incident) and an ordinary one
        # (the disclosure case: a PUBLIC bug on a restricted signature) stop here.
        for dossier in ({"candidate": {"node": "n"}}, _UNSAFE):
            with self.subTest(withheld=dossier is _UNSAFE):
                res = bugzilla_apply.autofile_bug("u-1", _INFO, {}, dossier, "lead", 70)
                self.assertFalse(res["filed"])
                self.assertEqual((res["bug"], res["own_bug_state"]), (2072488, "restricted"))
                self.assertIn("already filed bug 2072488", res["skipped"])
                self.assertIn("restricted", res["skipped"])
        self.assertEqual((self.created, self.comments), ([], []))
        bugzilla_apply._bugs_by_id.assert_called_with([2072488])

    def test_our_open_bug_is_the_venue_and_costs_no_second_lookup(self):
        # The search sees it: the ordinary comment path, on which `already_commented` (mocked
        # to None here) owns the second analysis. No BMO request is spent on the guard.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(2072488)]
        res = self._file()
        self.assertTrue(res["filed"], res.get("skipped"))
        self.assertEqual((res["bug"], res["mode"]), (2072488, "comment_on_existing"))
        bugzilla_apply._bugs_by_id.assert_not_called()

    def test_our_bug_duped_into_the_venue_is_not_out_of_sight(self):
        # 2069647 -> 1976766: the target row carries our bug in `via_duplicates`, and the
        # via-duplicate `already_commented` check owns that case.
        bugzilla_apply.models.Dossier.already_filed_for_signature.return_value = {
            "uuid": "u-0", "bug": "2069647"}
        bugzilla_apply._open_bugs_for_signature.return_value = [
            {**_bug(1976766), "via_duplicates": [2069647], "venue_since": _RECENT}]
        res = self._file()
        self.assertTrue(res["filed"], res.get("skipped"))
        self.assertEqual(res["bug"], 1976766)
        bugzilla_apply._bugs_by_id.assert_not_called()

    def test_fixed_and_duplicate_leave_room_for_a_new_bug(self):
        # FIXED passes this guard, directly or via a duplicate. The later
        # _fixed_after_build_bug and _known_on_train_bug gates are mocked to None.
        for resolution in ("FIXED", "DUPLICATE"):
            with self.subTest(resolution=resolution):
                self.created.clear()
                self._dup_chain(resolution, "FIXED")
                res = self._file()
                self.assertTrue(res["filed"], res.get("skipped"))
                self.assertEqual(res["mode"], "new_bug")
                self.assertEqual(len(self.created), 1)

    def _dup_chain(self, ours, target):
        """Mock a prior bug and its target; target=None simulates a restricted target."""
        rows = {2072488: {"id": 2072488, "status": "RESOLVED", "resolution": ours,
                          "dupe_of": 2074892 if ours == "DUPLICATE" else None}}
        if target is not None:
            rows[2074892] = {"id": 2074892, "status": "RESOLVED" if target else "NEW",
                             "resolution": target}
        bugzilla_apply._bugs_by_id.side_effect = lambda ids: [rows[i] for i in ids if i in rows]

    def test_a_duplicate_of_a_restricted_bug_stops_the_second_bug(self):
        self._dup_chain("DUPLICATE", None)
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual((res["bug"], res["own_bug_state"]), (2072488, "duplicate_restricted"))
        self.assertIn("duplicate of a bug that is restricted", res["skipped"])
        self.assertNotIn("2074892", res["skipped"])
        self.assertEqual((self.created, self.comments), ([], []))

    def test_a_duplicate_is_judged_by_its_target(self):
        for target, state in (("INVALID", "duplicate_INVALID"), ("", "duplicate_open")):
            with self.subTest(target=target):
                self._dup_chain("DUPLICATE", target)
                res = self._file()
                self.assertFalse(res["filed"])
                self.assertEqual(res["own_bug_state"], state)
                self.assertIn("duplicate of bug 2074892", res["skipped"])
        self.assertEqual(self.created, [])

    def test_a_chain_not_followed_to_its_end_stops_the_second_bug(self):
        def dup(bid, to):
            return {"id": bid, "status": "RESOLVED", "resolution": "DUPLICATE", "dupe_of": to}
        # Six links to an omitted target, a cycle, and a missing dupe_of.
        long_chain = {2072488: dup(2072488, 1)}
        long_chain.update({i: dup(i, i + 1) for i in range(1, 6)})
        cycle = {2072488: dup(2072488, 1), 1: dup(1, 2), 2: dup(2, 1)}
        no_target = {2072488: dup(2072488, None)}
        for name, rows in (("long", long_chain), ("cycle", cycle), ("no target", no_target)):
            with self.subTest(chain=name):
                bugzilla_apply._bugs_by_id.side_effect = (
                    lambda ids, rows=rows: [rows[i] for i in ids if i in rows])
                res = self._file()
                self.assertFalse(res["filed"])
                self.assertIn(res["own_bug_state"], ("unresolved", "duplicate_unresolved"))
                self.assertIn("not followed to its end", res["skipped"])
        self.assertEqual(self.created, [])

    def test_an_unreadable_duplicate_target_fails_closed(self):
        self._dup_chain("DUPLICATE", "FIXED")
        rows = bugzilla_apply._bugs_by_id.side_effect
        bugzilla_apply._bugs_by_id.side_effect = (
            lambda ids: None if ids == [2074892] else rows(ids))
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(res["own_bug_state"], "duplicate_unreadable")
        self.assertEqual(self.created, [])

    def test_a_bug_of_ours_closed_as_unwanted_stops_the_second_bug(self):
        for resolution in ("INVALID", "WORKSFORME", "INCOMPLETE", "WONTFIX"):
            with self.subTest(resolution=resolution):
                self._ours_reads(resolution)
                res = self._file()
                self.assertFalse(res["filed"])
                self.assertEqual((res["bug"], res["own_bug_state"]), (2072488, resolution))
                self.assertIn(resolution, res["skipped"])
        self.assertEqual(self.created, [])

    def test_our_open_bug_the_search_no_longer_returns_stops_the_second_bug(self):
        # It carried the exact `[@ sig]` entry and title the day we filed it, so a human edited
        # both off it. Which way to be wrong: a duplicate is the worse noise.
        self._ours_reads("")
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(res["own_bug_state"], "open")
        self.assertEqual(self.created, [])

    def test_an_unreadable_bmo_fails_closed(self):
        bugzilla_apply._bugs_by_id.return_value = None
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual(res["own_bug_state"], "unreadable")
        self.assertEqual(self.created, [])

    def test_the_fail_closed_sentinel_is_silence_not_a_duplicate(self):
        bugzilla_apply.models.Dossier.already_filed_for_signature.return_value = {
            "skipped": "prior-filing lookup failed"}
        res = self._file()
        self.assertFalse(res["filed"])
        self.assertEqual((self.created, self.comments), ([], []))
        bugzilla_apply._bugs_by_id.assert_not_called()

    def test_no_prior_filing_files_as_before(self):
        bugzilla_apply.models.Dossier.already_filed_for_signature.return_value = None
        res = self._file()
        self.assertTrue(res["filed"], res.get("skipped"))
        bugzilla_apply._bugs_by_id.assert_not_called()


class TestExcludedRegressors(_Base):
    """`agent.autofile.skip_regressor_bugs`: a named regressor nobody is to be filed against."""

    def test_a_crash_blaming_an_excluded_regressor_is_neither_filed_nor_commented(self):
        with mock.patch.object(bugzilla_apply.config, "autofile_skip_regressor_bugs",
                               return_value=frozenset({2067007})):
            res = self._file(dossier={"candidate": {"node": "n", "bug": 2067007}})
            self.assertEqual(res["skipped"], "regressor bug 2067007 is excluded from filing "
                                             "(agent.autofile.skip_regressor_bugs)")
            bugzilla_apply._open_bugs_for_signature.return_value = [_bug(5)]
            res = self._file(dossier={"candidate": {"node": "n", "bug": "2067007"}})
            self.assertFalse(res["filed"])
            self.assertTrue(self._file(dossier={"candidate": {"node": "n", "bug": 42}})["filed"])
        self.assertEqual(len(self.created) + len(self.comments), 1)

    def test_the_list_reads_json_and_the_environment(self):
        agent = {"autofile": {"skip_regressor_bugs": [2067007, "#12", "junk"]}}
        with mock.patch.object(bugzilla_apply.config, "get_agent", return_value=agent), \
                mock.patch.dict(os.environ, {"AUTOFILE_SKIP_REGRESSOR_BUGS": " 7, ,x"}):
            self.assertEqual(bugzilla_apply.config.autofile_skip_regressor_bugs(),
                             frozenset({2067007, 12, 7}))

    def test_the_shipped_list_names_bug_2067007(self):
        self.assertIn(2067007, bugzilla_apply.config.autofile_skip_regressor_bugs())
