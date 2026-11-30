# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Stale-bug eligibility, preview, writes, and recording for actionable crashes."""

import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

import unittest  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from crashclouseau import bugzilla_apply, config, report_bug  # noqa: E402
from crashclouseau.agent import comment_novelty  # noqa: E402
from tests.test_autofile import _INFO, _PREVIEW, _Base, _bug, _judge  # noqa: E402

_DECLINE = "open bug 1961865 exists; an actionable crash is filed only where no bug is"
_OWNER = {"nick": "segun", "name": "", "email": "owner@moz.example",
          "account": "owner@moz.example", "account_name": "Segun"}
_REAL_PERSON_FOR_ACCOUNT = report_bug._person_for_account
_REAL_BUGZILLA_USER = report_bug._bugzilla_user
_STALE_PREVIEW = dict(_PREVIEW, comment="the stale-bug comment",
                      needinfo=":segun, as triage owner, can you have a look please?",
                      needinfo_email="owner@moz.example")
_OWNERS = {"triage_owner": "owner@moz.example", "assigned_to": "nobody@mozilla.org",
           "product": "Core", "component": "DOM"}
_NEW = {"new_information": True, "reason": "It names a second caller.", "cost_usd": 0.02}


def _ago(days):
    return datetime.now(timezone.utc) - timedelta(days=days)


class _WakeBase(_Base):
    def setUp(self):
        super().setUp()
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1961865)]
        self.activity = {1961865: {"last_human": _ago(529), "ours": False, "discussion": 0}}
        self.our_dups = {}
        for p in (
            mock.patch.object(report_bug, "fetch_signature_stats",
                              return_value=(True, {"count": 160, "installs": 22})),
            mock.patch.object(bugzilla_apply, "_bug_activity",
                              side_effect=lambda b: self.activity.get(b)),
            mock.patch.object(bugzilla_apply, "_our_duplicates",
                              side_effect=lambda b: self.our_dups.get(b, [])),
            mock.patch.object(bugzilla_apply, "_bug_owners", return_value=dict(_OWNERS)),
            mock.patch.object(report_bug, "_needinfo_person", return_value={}),
            mock.patch.object(report_bug, "_bugzilla_user", return_value={
                "exists": True, "nick": "segun", "real": "Segun", "askable": True}),
            mock.patch.object(report_bug, "_person_for_account", return_value=dict(_OWNER)),
            mock.patch.object(comment_novelty, "check", return_value=dict(_NEW)),
            mock.patch.object(bugzilla_apply, "_crash_spike", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)
        report_bug.build_bug_preview.return_value = _STALE_PREVIEW

    def _wake(self, mode="shadow", dossier=None, origin_age=None, **over):
        over = {"wake_stale": mode, "wake_author_days": 90, **over}
        dossier = {"candidate": {"node": "c065adeeac27", "bug": 1},
                   "corroborations": {"origin_days_before_build": origin_age}, **(dossier or {})}
        return self._file(verdict="actionable", confidence=70, dossier=dossier, **over)


class TestTheModes(_WakeBase):
    def test_off_declines_without_reading_the_bug(self):
        res = self._wake(mode="off")
        self.assertEqual((res["filed"], res["skipped"]), (False, _DECLINE))
        self.assertNotIn("wake_stale", res)
        bugzilla_apply._bug_activity.assert_not_called()

    def test_a_config_without_the_key_is_off(self):
        res = self._file(verdict="actionable", confidence=70,
                         dossier={"candidate": {"node": "n", "bug": 1}})
        self.assertNotIn("wake_stale", res)
        self.assertEqual(self.comments, [])

    def test_shadow_records_the_comment_and_writes_nothing(self):
        res = self._wake()
        self.assertEqual((res["filed"], res["bug"], res["skipped"]), (False, 1961865, _DECLINE))
        wake = res["wake_stale"]
        self.assertEqual((wake["mode"], wake["bug"], wake["triage_owner"], wake["needinfo"]),
                         ("shadow", 1961865, "owner@moz.example", "owner@moz.example"))
        self.assertEqual(wake["since"], _ago(529).date().isoformat())
        self.assertEqual(wake["comment"], "the stale-bug comment")
        self.assertEqual((self.comments, self.puts, self.created, self.filed), ([], [], [], []))
        stale = report_bug.build_bug_preview.call_args.kwargs["stale"]
        self.assertEqual(stale, {"since": wake["since"], "person": _OWNER, "bug": 1961865,
                                 "role": "triage owner"})
        self.assertEqual((wake["asked"], wake["asked_as"]), ("owner@moz.example", "triage owner"))

    def test_comment_and_needinfo_are_one_update(self):
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["bug"], res["mode"], res["needinfo"]),
                         (True, 1961865, "comment_on_existing", "owner@moz.example"))
        self.assertEqual(res["wake_stale"]["since"], _ago(529).date().isoformat())
        self.assertEqual(self.puts, [(1961865, dict(
            {"comment": {"body": "the stale-bug comment"}},
            **bugzilla_apply._needinfo_changes("owner@moz.example")))])
        self.assertEqual((self.comments, self.created), ([], []))
        self.assertEqual([u for u, _ in self.filed], ["u-1"])

    def test_a_triage_owner_already_asked_is_not_asked_twice(self):
        bugzilla_apply._existing_needinfos.return_value = {"owner@moz.example"}
        res = self._wake(mode="comment")
        self.assertEqual(res["needinfo_already_set"], "owner@moz.example")
        self.assertEqual(self.puts, [(1961865, {"comment": {"body": "the stale-bug comment"}})])
        self.assertEqual(res["wake_stale"]["novelty"], _NEW)
        comment_novelty.check.assert_called_once_with(1961865, "the stale-bug comment")

    def test_a_new_needinfo_is_checked_too(self):
        res = self._wake(mode="comment")
        self.assertEqual(res["needinfo"], "owner@moz.example")
        self.assertEqual(res["wake_stale"]["novelty"], _NEW)
        comment_novelty.check.assert_called_once_with(1961865, "the stale-bug comment")

    def test_nothing_new_is_not_posted_with_a_new_needinfo(self):
        comment_novelty.check.return_value = {
            "new_information": False, "reason": "Comments 6, 12 and 13 give both causes.",
            "cost_usd": 0.09}
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["skipped"]), (False, _DECLINE))
        self.assertEqual(res["wake_stale"]["skipped"],
                         "the comment adds nothing to bug 1961865: Comments 6, 12 and 13 give "
                         "both causes")
        self.assertEqual((self.puts, self.comments, self.filed), ([], [], []))

    def test_a_spike_needs_no_novelty_check(self):
        spike = {"kind": "build_day", "count": 2116, "baseline": [360]}
        bugzilla_apply._crash_spike.return_value = spike
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["wake_stale"]["spike"]), (True, spike))
        self.assertNotIn("novelty", res["wake_stale"])
        comment_novelty.check.assert_not_called()
        bugzilla_apply._crash_spike.assert_called_once_with(_INFO)

    def test_without_a_new_needinfo_nothing_new_is_not_posted(self):
        bugzilla_apply._existing_needinfos.return_value = {"owner@moz.example"}
        comment_novelty.check.return_value = {
            "new_information": False, "reason": "Comment 2 already gives the cause.",
            "cost_usd": 0.02}
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["skipped"]), (False, _DECLINE))
        self.assertEqual(res["wake_stale"]["skipped"],
                         "the comment adds nothing to bug 1961865: Comment 2 already gives "
                         "the cause")
        self.assertFalse(res["wake_stale"]["novelty"]["new_information"])
        self.assertEqual((self.puts, self.comments, self.filed), ([], [], []))

    def test_needinfo_disabled_is_checked_too(self):
        comment_novelty.check.return_value = None
        res = self._wake(mode="comment", needinfo=False)
        self.assertEqual(res["wake_stale"]["skipped"],
                         "could not check whether the comment adds to bug 1961865")
        self.assertEqual((self.puts, self.filed), ([], []))

    def test_unreadable_flags_write_nothing(self):
        bugzilla_apply._existing_needinfos.return_value = None
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["wake_stale"]["skipped"]),
                         (False, "could not read the flags on bug 1961865"))
        self.assertEqual((self.puts, self.comments, self.filed), ([], [], []))

    def test_a_refused_update_is_recorded_and_not_filed(self):
        bugzilla_apply._put_bug.side_effect = RuntimeError("400 needinfo refused")
        with mock.patch.object(bugzilla_apply.models.Dossier, "record_filing_error") as err:
            res = self._wake(mode="comment")
        self.assertFalse(res["filed"])
        self.assertIn("bugzilla write failed", res["skipped"])
        self.assertEqual(err.call_args.args[1]["mode"], "wake_stale")
        self.assertEqual((self.comments, self.filed), ([], []))

    def test_lead_verdicts_do_not_reach_it(self):
        res = self._file(verdict="lead", confidence=70, comment_on_existing="skip",
                         wake_stale="comment")
        self.assertEqual(res["skipped"], "open bug 1961865 exists")
        bugzilla_apply._bug_activity.assert_not_called()


class TestTheConditions(_WakeBase):
    def _reason(self, res):
        self.assertEqual((res["filed"], res["skipped"]), (False, _DECLINE))
        self.assertNotIn("comment", res["wake_stale"])
        return res["wake_stale"]["skipped"]

    def test_a_recent_human_comment(self):
        self.activity[1961865]["last_human"] = _ago(12)
        self.assertEqual(self._reason(self._wake()), "bug 1961865 has a human comment from "
                         "{}".format(_ago(12).date().isoformat()))

    def test_the_threshold_is_the_configured_days(self):
        self.activity[1961865]["last_human"] = _ago(12)
        self.assertIn("comment", self._wake(wake_stale_days=10)["wake_stale"])

    def test_every_open_bug_must_be_stale(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1961865), _bug(2000000)]
        self.activity[2000000] = {"last_human": _ago(3), "ours": False, "discussion": 0}
        self.assertIn("bug 2000000 has a human comment", self._reason(self._wake()))

    def test_a_bug_with_our_comment(self):
        self.activity[1961865]["ours"] = True
        self.assertEqual(self._reason(self._wake()),
                         "bug 1961865 already has a Clouseau comment")

    def test_a_bug_with_our_duplicate(self):
        # Regression: https://bugzilla.mozilla.org/show_bug.cgi?id=2001346#c34
        self.our_dups[1961865] = [2069457]
        self.assertEqual(self._reason(self._wake()),
                         "bug 1961865 has a duplicate filed by Clouseau (bug 2069457)")

    def test_a_failed_duplicate_read(self):
        self.our_dups[1961865] = None
        self.assertEqual(self._reason(self._wake()),
                         "could not read the duplicates of bug 1961865")

    def test_a_failed_comment_read(self):
        self.activity.clear()
        self.assertEqual(self._reason(self._wake()),
                         "could not read the comments on bug 1961865")

    def test_a_memory_safety_signal(self):
        with mock.patch.object(bugzilla_apply.sensitive, "is_withheld", return_value=True):
            reason = self._reason(self._wake())
        self.assertEqual(reason, "the crash report shows a memory-safety signal")

    def test_a_nonpublic_origin_bug(self):
        with mock.patch("crashclouseau.disclosure.public_bugs", return_value=set()):
            self.assertEqual(self._reason(self._wake()), "the origin bug is not public")

    def test_no_askable_triage_owner(self):
        report_bug._person_for_account.return_value = {}
        self.assertEqual(self._reason(self._wake()),
                         "bug 1961865 has no triage owner who can be asked")

    def test_a_failed_owner_read(self):
        bugzilla_apply._bug_owners.return_value = None
        self.assertEqual(self._reason(self._wake()),
                         "could not read the owners of bug 1961865")

    def test_a_comment_naming_a_nonpublic_bug(self):
        with mock.patch("crashclouseau.disclosure.screen",
                        return_value={"text": "x", "withdrawn": [], "left": [7]}):
            self.assertEqual(self._reason(self._wake()),
                             "the analysis names a bug that is not public")


class TestTheVenue(_WakeBase):
    """Bug 1854901 c2: the bare crash-stats bug was chosen over its discussed duplicate."""

    def setUp(self):
        super().setUp()
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1961865), _bug(2000000)]
        self.activity[2000000] = {"last_human": _ago(300), "ours": False, "discussion": 8}

    def test_the_most_discussed_bug_is_the_venue(self):
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["bug"]), (True, 2000000))
        self.assertEqual(res["wake_stale"]["since"], _ago(300).date().isoformat())
        self.assertEqual([b for b, _ in self.puts], [2000000])
        bugzilla_apply._bug_owners.assert_called_once_with(2000000)
        bugzilla_apply._existing_needinfos.assert_called_once_with(2000000, mock.ANY)

    def test_a_tie_keeps_the_oldest(self):
        self.activity[1961865]["discussion"] = 8
        res = self._wake()
        self.assertEqual(res["wake_stale"]["bug"], 1961865)
        self.assertEqual(res["wake_stale"]["since"], _ago(529).date().isoformat())

    def test_the_decline_names_the_venue(self):
        _DECLINE_VENUE = _DECLINE.replace("1961865", "2000000")
        res = self._wake()
        self.assertEqual((res["bug"], res["skipped"], res["wake_stale"]["bug"]),
                         (2000000, _DECLINE_VENUE, 2000000))
        bugzilla_apply._bug_owners.return_value = None
        res = self._wake()
        self.assertEqual((res["bug"], res["skipped"]), (2000000, _DECLINE_VENUE))
        self.assertEqual(res["wake_stale"]["skipped"],
                         "could not read the owners of bug 2000000")

    def test_a_summary_only_bug_is_never_the_venue(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            _bug(1961865), dict(_bug(2000000), summary_only=True)]
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["bug"]), (True, 1961865))
        self.assertEqual([b for b, _ in self.puts], [1961865])

    def test_only_summary_only_bugs_decline(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            dict(_bug(1961865), summary_only=True)]
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["skipped"]), (False, _DECLINE))
        self.assertEqual(res["wake_stale"]["skipped"],
                         "bug 1961865 names the signature only in its summary, not in its "
                         "crash signature field")
        self.assertEqual((self.puts, self.comments, self.created), ([], [], []))

    def test_the_selected_venue_is_the_judged_one(self):
        judge = _judge(self, {2000000: "different", 1961865: "same"})
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["bug"]), (True, 1961865))
        self.assertEqual([b for b, _ in self.puts], [1961865])
        self.assertEqual([c.args[0] for c in judge.call_args_list], [2000000, 1961865])
        self.assertEqual([d["bug"] for d in res["different_defect"]], [2000000])

    def test_an_active_different_defect_does_not_block(self):
        self.activity[2000000]["last_human"] = _ago(3)
        _judge(self, {2000000: "different", 1961865: "same"})
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["bug"]), (True, 1961865))

    def test_an_active_unjudged_bug_still_blocks(self):
        self.activity[1961865]["last_human"] = _ago(3)
        _judge(self, {2000000: "same"})
        res = self._wake(mode="comment")
        self.assertEqual(res["wake_stale"]["skipped"], "bug 1961865 has a human comment from "
                         "{}".format(_ago(3).date().isoformat()))

    def test_only_different_defects_file_a_new_bug(self):
        _judge(self, {1961865: "different", 2000000: "different"})
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.puts, [])
        self.assertEqual([d["bug"] for d in res["different_defect"]], [2000000, 1961865])
        self.assertEqual(
            [d["bug"] for d in report_bug.build_bug_preview.call_args.kwargs["different_defect"]],
            [2000000, 1961865])

    def test_shadow_does_not_file_past_different_defects(self):
        _judge(self, {1961865: "different", 2000000: "different"})
        res = self._wake(mode="shadow")
        self.assertFalse(res["filed"])
        self.assertEqual(res["wake_stale"]["skipped"],
                         "every open bug on this signature tracks a different defect")
        self.assertEqual(self.created, [])

    def test_a_summary_only_different_defect_files_a_new_bug(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [
            dict(_bug(1961865), summary_only=True)]
        _judge(self, {1961865: "different"})
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))

    def test_a_venue_reached_by_another_name_says_so(self):
        sibling = dict(_bug(2000000), via_signature="Foo::Bar", via_relation="sibling")
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1961865), sibling]
        bugzilla_apply._bug_owners.return_value = None
        res = self._wake()
        self.assertEqual(res["skipped"], "open bug 2000000 (on this crash's sibling spelling "
                         "`Foo::Bar`) exists; an actionable crash is filed only where no bug is")
        self.assertEqual((res["venue_via_signature"], res["venue_via_relation"]),
                         ("Foo::Bar", "sibling"))


_ASSIGNEE = {"nick": "karlt", "name": "", "email": "karlt@moz.example",
             "account": "karlt@moz.example", "account_name": "Karl"}
_AUTHOR = {"nick": "nika", "name": "Nika", "email": "nika@moz.example",
           "account": "nika@moz.example", "account_name": "Nika"}


class TestTheRequestee(_WakeBase):
    def setUp(self):
        super().setUp()
        self.users = {}
        people = {"karlt@moz.example": _ASSIGNEE, "owner@moz.example": _OWNER}
        report_bug._person_for_account.side_effect = lambda a: dict(people.get(a, {}))
        report_bug._bugzilla_user.side_effect = (
            lambda a: self.users.get(a, {"exists": True, "nick": "", "askable": True}))

    def _asked(self, res):
        stale = report_bug.build_bug_preview.call_args.kwargs["stale"]
        return res["wake_stale"]["asked_as"], res["needinfo"], stale["role"]

    def test_the_assignee_comes_first(self):
        bugzilla_apply._bug_owners.return_value = dict(_OWNERS, assigned_to="karlt@moz.example")
        res = self._wake(mode="comment", origin_age=120)
        self.assertEqual(self._asked(res), ("assignee", "karlt@moz.example", ""))
        self.assertEqual(res["wake_stale"]["triage_owner"], "owner@moz.example")
        self.assertEqual(self.puts[0][1], dict({"comment": {"body": "the stale-bug comment"}},
                                               **bugzilla_apply._needinfo_changes(
                                                   "karlt@moz.example")))

    def test_an_assignee_needs_no_triage_owner(self):
        bugzilla_apply._bug_owners.return_value = dict(_OWNERS, triage_owner="",
                                                       assigned_to="karlt@moz.example")
        res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["needinfo"]), (True, "karlt@moz.example"))

    def test_an_active_author_of_a_recent_origin_comes_next(self):
        report_bug._needinfo_person.return_value = dict(_AUTHOR)
        with mock.patch.object(report_bug, "_component_activity", return_value=True) as activity:
            res = self._wake(mode="comment", origin_age=90, author_active_days=365)
        self.assertEqual(self._asked(res), ("author", "nika@moz.example", ""))
        activity.assert_called_once_with("nika@moz.example", "Core", "DOM", 365)

    def test_legacy_origin_timing_can_still_route_to_the_author(self):
        report_bug._needinfo_person.return_value = dict(_AUTHOR)
        dossier = {"corroborations": {"actionable_origin_age": {"days_before_build": 30}}}
        res = self._wake(mode="comment", dossier=dossier)
        self.assertEqual(self._asked(res), ("author", "nika@moz.example", ""))

    def test_origins_outside_the_landing_window_ask_the_triage_owner(self):
        report_bug._needinfo_person.return_value = dict(_AUTHOR)
        for age in (120, None, "?"):
            with self.subTest(age=age):
                res = self._wake(mode="comment", origin_age=age)
                self.assertEqual(self._asked(res),
                                 ("triage owner", "owner@moz.example", "triage owner"))
        report_bug._needinfo_person.assert_not_called()

    def test_a_disabled_age_limit_asks_the_author_at_any_age(self):
        report_bug._needinfo_person.return_value = dict(_AUTHOR)
        for days in (0, None):
            with self.subTest(days=days):
                res = self._wake(mode="comment", origin_age=120, wake_author_days=days)
                self.assertEqual(self._asked(res), ("author", "nika@moz.example", ""))

    def test_an_author_quiet_in_the_component_leaves_the_triage_owner(self):
        report_bug._needinfo_person.return_value = dict(_AUTHOR)
        for activity in (False, None):
            with self.subTest(activity), \
                    mock.patch.object(report_bug, "_component_activity", return_value=activity):
                res = self._wake(mode="comment", origin_age=30, author_active_days=365)
            self.assertEqual(self._asked(res),
                             ("triage owner", "owner@moz.example", "triage owner"))

    def test_an_author_with_few_fixes_leaves_the_triage_owner(self):
        report_bug._needinfo_person.return_value = dict(_AUTHOR)
        with mock.patch.object(report_bug, "_recent_fixes", return_value=2), \
                mock.patch.object(report_bug, "_component_activity", return_value=True):
            res = self._wake(mode="comment", origin_age=30, author_active_days=365,
                             author_fixed_days=182, author_fixed_min=7)
        self.assertEqual(res["wake_stale"]["asked_as"], "triage owner")

    def test_unusable_accounts_are_skipped(self):
        bugzilla_apply._bug_owners.return_value = dict(_OWNERS, assigned_to="karlt@moz.example")
        report_bug._needinfo_person.return_value = dict(_AUTHOR)
        cases = {
            "not seen for months": {"exists": True, "askable": True,
                                    "last_seen": "2025-11-26T00:00:00Z"},
            "lookup failed": {"exists": True, "askable": True, "unverified": True},
        }
        for name, user in cases.items():
            self.users = {"karlt@moz.example": user, "nika@moz.example": user}
            with self.subTest(name):
                res = self._wake(mode="comment", origin_age=30, needinfo_away_days=90)
                self.assertEqual(res["wake_stale"]["asked_as"], "triage owner")

    def test_an_away_triage_owner_is_still_asked_and_recorded(self):
        bugzilla_apply._bug_owners.return_value = dict(_OWNERS, assigned_to="owner@moz.example")
        self.users = {"owner@moz.example": {"exists": True, "askable": True,
                                            "last_seen": "2025-01-15T00:00:00Z"}}
        res = self._wake(mode="comment", needinfo_away_days=90)
        self.assertEqual((res["filed"], res["needinfo"]), (True, "owner@moz.example"))
        self.assertEqual((res["wake_stale"]["asked_as"], res["wake_stale"]["asked_away"]),
                         ("triage owner", True))

    def test_a_seen_triage_owner_is_not_marked_away(self):
        res = self._wake(mode="comment", needinfo_away_days=90)
        self.assertNotIn("asked_away", res["wake_stale"])

    def test_a_bot_assignee_is_skipped(self):
        bot = "release-mgmt-account-bot@mozilla.tld"
        bugzilla_apply._bug_owners.return_value = dict(_OWNERS, assigned_to=bot)
        people = {bot: dict(_OWNER, account=bot), "owner@moz.example": _OWNER}
        report_bug._person_for_account.side_effect = lambda a: dict(people.get(a, {}))
        res = self._wake(mode="comment")
        self.assertEqual(res["wake_stale"]["asked_as"], "triage owner")

    def test_a_failed_lookup_falls_back_to_the_triage_owner(self):
        report_bug._needinfo_person.side_effect = RuntimeError("hg down")
        res = self._wake(mode="comment", origin_age=30)
        self.assertEqual(self._asked(res), ("triage owner", "owner@moz.example", "triage owner"))
        report_bug._needinfo_person.assert_called_once()


class TestTheTriageOwnerLookup(_WakeBase):
    """Exercise both account helpers with mocked HTTP responses."""

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(report_bug, "_person_for_account", _REAL_PERSON_FOR_ACCOUNT),
                  mock.patch.object(report_bug, "_bugzilla_user", _REAL_BUGZILLA_USER),
                  mock.patch.dict(report_bug._USER_CACHE, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def _user(self, **fields):
        resp = mock.Mock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"users": [dict(
            {"name": "owner@moz.example", "nick": "segun", "real_name": "Segun",
             "can_login": True, "requests": {"needinfo": {"blocked": False}}}, **fields)]}
        return mock.patch.object(report_bug.net, "get", return_value=resp)

    def test_a_failed_lookup_declines(self):
        with mock.patch.object(report_bug.net, "get", side_effect=TimeoutError("timed out")):
            res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["skipped"]), (False, _DECLINE))
        self.assertEqual(res["wake_stale"]["skipped"], "could not check whether the triage "
                         "owner of bug 1961865 can be asked")
        self.assertEqual((self.comments, self.puts, self.filed), ([], [], []))

    def test_a_verified_owner_is_asked(self):
        with self._user():
            res = self._wake(mode="comment")
        self.assertEqual((res["filed"], res["needinfo"]), (True, "owner@moz.example"))
        stale = report_bug.build_bug_preview.call_args.kwargs["stale"]
        self.assertEqual(stale["person"]["nick"], "segun")

    def test_a_timeout_then_a_disabled_assignee_is_skipped(self):
        bugzilla_apply._bug_owners.return_value = dict(_OWNERS, assigned_to="karlt@moz.example")
        tries = []

        def get(url, **kw):
            name = (kw.get("params") or {}).get("names")
            user = {"name": "owner@moz.example", "nick": "segun", "real_name": "Segun",
                    "can_login": True, "requests": {"needinfo": {"blocked": False}}}
            if name == "karlt@moz.example":
                tries.append(name)
                if len(tries) == 1:
                    raise TimeoutError("timed out")
                user = {"name": name, "nick": "karlt", "can_login": False}
            resp = mock.Mock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"users": [user]}
            return resp

        with mock.patch.object(report_bug.net, "get", side_effect=get):
            res = self._wake(mode="comment")
        self.assertEqual(len(tries), 2)
        self.assertEqual((res["needinfo"], res["wake_stale"]["asked_as"]),
                         ("owner@moz.example", "triage owner"))

    def test_a_disabled_or_blocked_owner_declines(self):
        for fields in ({"can_login": False}, {"requests": {"needinfo": {"blocked": True}}}):
            report_bug._USER_CACHE.clear()
            with self._user(**fields):
                res = self._wake(mode="comment")
            self.assertEqual(res["wake_stale"]["skipped"],
                             "bug 1961865 has no triage owner who can be asked")
        self.assertEqual((self.puts, self.comments), ([], []))


class TestTheReads(unittest.TestCase):
    def _responses(self, *bugs):
        return mock.patch.object(bugzilla_apply.net, "get", side_effect=[
            mock.Mock(**{"json.return_value": {"bugs": rows}}) for rows in bugs])

    def _activity(self, comments):
        with self._responses({"5": {"comments": comments}}):
            return bugzilla_apply._bug_activity(5)

    def test_bot_comments_are_not_human_activity(self):
        out = self._activity([
            {"creator": "dev@mozilla.com", "creation_time": "2025-04-22T16:51:00Z", "text": "c0"},
            {"creator": "release-mgmt-account-bot@mozilla.tld",
             "creation_time": "2025-05-15T12:17:28Z", "text": "topcrash"},
        ])
        self.assertEqual(out, {"last_human": datetime(2025, 4, 22, 16, 51, tzinfo=timezone.utc),
                               "ours": False, "discussion": 0})

    def test_discussion_counts_people_after_comment_0(self):
        out = self._activity([
            {"creator": "fuzzer@mozilla.com", "creation_time": "2024-07-12T01:42:33Z"},
            {"creator": "dev@mozilla.com", "creation_time": "2024-07-12T03:08:33Z"},
            {"creator": "bugmon@mozilla.tld", "creation_time": "2024-07-12T08:45:14Z"},
            {"creator": "fuzzer@mozilla.com", "creation_time": "2024-07-22T20:51:11Z"},
        ])
        self.assertEqual(out["discussion"], 2)

    def test_a_bot_filed_bug_falls_back_to_comment_0(self):
        out = self._activity([{"creator": "bot@mozilla.tld",
                               "creation_time": "2026-10-01T00:00:00Z", "text": "c0"}])
        self.assertEqual(out["last_human"], datetime(2026, 10, 1, tzinfo=timezone.utc))

    def test_our_account_or_link_is_ours(self):
        human = {"creator": "dev@mozilla.com", "creation_time": "2025-04-22T16:51:00Z",
                 "text": "c0"}
        self.assertTrue(self._activity([human, dict(human, creator="clouseau-bot@mozilla.tld",
                                                    text="Adding [@ x] to this bug.")])["ours"])
        self.assertTrue(self._activity([human, dict(
            human, text="Filed by [Clouseau](https://github.com/mozilla/crash-clouseau)")])["ours"])

    def _dups(self, *pages):
        with self._responses(*pages) as get:
            return bugzilla_apply._our_duplicates(5), get.call_count

    def test_duplicates_filed_by_us(self):
        self.assertEqual(self._dups([{"id": 5, "duplicates": [7, 8]}],
                                    [{"id": 7, "creator": "dev@mozilla.com"},
                                     {"id": 8, "creator": "clouseau-bot@mozilla.tld"}]),
                         ([8], 2))

    def test_no_duplicates_reads_once(self):
        self.assertEqual(self._dups([{"id": 5, "duplicates": []}]), ([], 1))

    def test_a_missing_bug_is_a_failed_duplicate_read(self):
        self.assertEqual(self._dups([]), (None, 1))

    def test_no_comments_is_a_failed_read(self):
        self.assertIsNone(self._activity([]))

    def test_the_owners(self):
        with self._responses([{"id": 5, "triage_owner": "owner@moz.example",
                               "assigned_to": "dev@moz.example", "product": "Core",
                               "component": "DOM"}]) as get:
            self.assertEqual(bugzilla_apply._bug_owners(5), {
                "triage_owner": "owner@moz.example", "assigned_to": "dev@moz.example",
                "product": "Core", "component": "DOM"})
        self.assertEqual(get.call_args.kwargs["params"]["include_fields"],
                         "id,triage_owner,assigned_to,product,component")
        with self._responses([{"id": 5, "triage_owner": ""}]):
            self.assertEqual(bugzilla_apply._bug_owners(5)["triage_owner"], "")
        with mock.patch.object(bugzilla_apply.net, "get", side_effect=TimeoutError("t")):
            self.assertIsNone(bugzilla_apply._bug_owners(5))


class TestTheComment(unittest.TestCase):
    _DOSSIER = {"verdict": {"decision": "actionable",
                            "mechanism": {"statement": "`putString` does not catch it."}},
                "candidate": {"node": "c065adeeac27", "author": "Grisha Kruglov"}}

    def test_the_stale_opener_and_the_comment_footer(self):
        with mock.patch.object(report_bug, "build_stats_sentence", return_value=None), \
                mock.patch.object(report_bug, "changeset_links", return_value="c065adeeac27"):
            text = report_bug.build_actionable_comment(
                dict(_INFO, uuid="u-1"), {}, self._DOSSIER, stale_since="2025-04-22",
                needinfo=":segun, as triage owner, can you have a look please?")
        self.assertTrue(text.startswith("This bug has had no comment from a person since "
                                        "2025-04-22."))
        self.assertIn("The failing code comes from c065adeeac27 by Grisha Kruglov.", text)
        self.assertIn(":segun, as triage owner, can you have a look please?", text)
        self.assertTrue(text.endswith("_Posted automatically by [Clouseau](https://github.com/"
                                      "mozilla/crash-clouseau), which analyses nightly crashes "
                                      "with an LLM. Nothing above was written or checked by a "
                                      "human._"))
        self.assertNotIn("INVALID", text)
        self.assertNotIn("resolve THIS bug", text)

    def test_an_origin_from_the_bug_itself_is_not_its_source(self):
        dossier = dict(self._DOSSIER, candidate=dict(self._DOSSIER["candidate"], bug=1670481))
        with mock.patch.object(report_bug, "build_stats_sentence", return_value=None), \
                mock.patch.object(report_bug, "changeset_links", return_value="8cde5fbfa29f"):
            own = report_bug.build_actionable_comment(
                dict(_INFO, uuid="u-1"), {}, dossier, stale_since="2022-10-24",
                stale_bug=1670481)
            other = report_bug.build_actionable_comment(
                dict(_INFO, uuid="u-1"), {}, dossier, stale_since="2022-10-24", stale_bug=1)
        self.assertIn("- The failing code was added in this bug: 8cde5fbfa29f by Grisha "
                      "Kruglov.", own)
        self.assertNotIn("comes from", own)
        self.assertNotIn("(bug 1670481)", own)
        self.assertIn("- The failing code comes from 8cde5fbfa29f (bug 1670481) by Grisha "
                      "Kruglov.", other)

    def test_without_stale_the_filed_bug_footer_stays(self):
        with mock.patch.object(report_bug, "build_stats_sentence", return_value=None), \
                mock.patch.object(report_bug, "changeset_links", return_value="c065adeeac27"):
            text = report_bug.build_actionable_comment(dict(_INFO, uuid="u-1"), {}, self._DOSSIER)
        self.assertNotIn("no comment from a person", text)
        self.assertTrue(text.endswith(report_bug._provenance("nightly")))

    def test_the_needinfo_line_names_the_role(self):
        self.assertEqual(report_bug._needinfo_line(_OWNER, role="triage owner"),
                         ":segun, as triage owner, can you have a look please?")
        self.assertEqual(report_bug._needinfo_line(_OWNER), ":segun, can you have a look please?")
        self.assertIsNone(report_bug._needinfo_line({}, role="triage owner"))

    def test_the_preview_asks_the_triage_owner_and_names_the_author(self):
        author = {"nick": "grisha", "name": "Grisha Kruglov", "email": "g@moz.example",
                  "account": "g@moz.example", "account_name": ""}
        with mock.patch.object(report_bug, "_needinfo_person", return_value=author), \
                mock.patch.object(report_bug, "resolve_product_component",
                                  return_value=("Firefox for Android", "Accounts and Sync")), \
                mock.patch.object(report_bug, "fetch_signature_stats", return_value=(True, None)), \
                mock.patch.object(report_bug, "fetch_crash_reason", return_value={}), \
                mock.patch.object(report_bug, "fetch_recent_channel_stats", return_value=None), \
                mock.patch.object(report_bug, "changeset_links", return_value="c065adeeac27"):
            preview = report_bug.build_bug_preview(
                dict(_INFO, uuid="u-1", version="159.0a1"), {}, self._DOSSIER,
                stale={"since": "2025-04-22", "person": _OWNER})
        self.assertEqual(preview["needinfo_email"], "owner@moz.example")
        self.assertEqual(preview["needinfo"],
                         ":segun, as triage owner, can you have a look please?")
        self.assertIn("comes from c065adeeac27 by :grisha.", preview["comment"])
        self.assertIn("no comment from a person since 2025-04-22", preview["comment"])

    def test_the_preview_asks_an_assignee_without_a_role(self):
        with mock.patch.object(report_bug, "_needinfo_person", return_value={}), \
                mock.patch.object(report_bug, "resolve_product_component",
                                  return_value=("Core", "DOM")), \
                mock.patch.object(report_bug, "fetch_signature_stats", return_value=(True, None)), \
                mock.patch.object(report_bug, "fetch_crash_reason", return_value={}), \
                mock.patch.object(report_bug, "fetch_recent_channel_stats", return_value=None), \
                mock.patch.object(report_bug, "changeset_links", return_value="c065adeeac27"):
            preview = report_bug.build_bug_preview(
                dict(_INFO, uuid="u-1", version="159.0a1"), {}, self._DOSSIER,
                stale={"since": "2025-04-22", "person": _ASSIGNEE, "role": ""})
        self.assertEqual(preview["needinfo_email"], "karlt@moz.example")
        self.assertEqual(preview["needinfo"], ":karlt, can you have a look please?")


class TestTheConfig(unittest.TestCase):
    def test_wake_mode(self):
        self.assertEqual([config.wake_mode(v) for v in ("shadow", " Comment ", "off", None,
                                                        "yes", True)],
                         ["shadow", "comment", "off", "off", "off", "off"])

    def test_defaults_and_the_shipped_value(self):
        with mock.patch.object(config, "get_agent", return_value={"autofile": {}}):
            cfg = config.get_agent_autofile("nightly")
        self.assertEqual((cfg["wake_stale"], cfg["wake_stale_days"], cfg["wake_author_days"]),
                         ("off", 15, 90))
        shipped = config.get_agent_autofile("nightly", product="Fenix")
        self.assertEqual((shipped["wake_stale"], shipped["wake_stale_days"],
                          shipped["wake_author_days"]), ("comment", 15, 90))


class TestTheDeclineRecord(unittest.TestCase):
    def test_it_keeps_the_stale_bug_check(self):
        from crashclouseau.agent import orchestrator
        seen = []
        wake = {"mode": "shadow", "bug": 1961865, "comment": "c"}
        with mock.patch.object(orchestrator.models.CrashStack, "get_by_uuid",
                               return_value=({}, {"channel": "nightly", "product": "Fenix",
                                                  "signature": "S", "buildid": None})), \
                mock.patch.object(bugzilla_apply, "autofile_bug", return_value={
                    "filed": False, "bug": 1961865, "skipped": _DECLINE, "wake_stale": wake}), \
                mock.patch.object(orchestrator.models.Dossier, "record_filing_decline",
                                  side_effect=lambda u, i: seen.append(i)):
            orchestrator._autofile("u-1", {"dossier": {}},
                                   {"verdict": "actionable", "confidence": 70})
        self.assertEqual(seen[0]["wake_stale"], wake)


class TestTheSpikeLookup(unittest.TestCase):
    INFO = dict(_INFO, buildid="20261007201254")

    def _spike(self, info=None, judged=None, raises=None):
        from crashclouseau import sigtrend, spikes

        judge = mock.Mock(return_value=judged, side_effect=raises)
        with mock.patch.object(sigtrend, "trend_facts", return_value={"t": 1}), \
                mock.patch.object(spikes, "crash_spike", judge), \
                mock.patch.object(bugzilla_apply.models.db.session, "rollback") as rollback:
            return bugzilla_apply._crash_spike(info or self.INFO), judge, rollback

    def test_the_judgment_is_passed_through(self):
        got, judge, _r = self._spike(judged={"kind": "rate"})
        self.assertEqual(got, {"kind": "rate"})
        judge.assert_called_once_with("Foo::Bar", "Firefox", "nightly", "20261007201254",
                                      {"t": 1})

    def test_an_unjudgeable_crash_is_not_a_spike(self):
        got, _j, rollback = self._spike(raises=LookupError("no selection row"))
        self.assertIsNone(got)
        rollback.assert_not_called()
        got, _j, rollback = self._spike(raises=RuntimeError("db"))
        self.assertIsNone(got)
        rollback.assert_called_once_with()

    def test_missing_crash_fields_are_not_looked_up(self):
        got, judge, _r = self._spike(info=dict(self.INFO, buildid=None))
        self.assertIsNone(got)
        judge.assert_not_called()


if __name__ == "__main__":
    unittest.main()
