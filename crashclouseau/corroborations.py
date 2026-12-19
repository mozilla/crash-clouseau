# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""What every ``dossier.corroborations`` key means, and who reads it.

A CORROBORATION FLAG IS THE ONLY COUPLING MECHANISM BETWEEN GATES. ``apply_deterministic_gates``
runs fifteen gates in a fixed order over one verdict; none of them calls another, and the only
way an earlier finding reaches a later decision is a key in this dict. Until this module there
was no list of them, and the 2026-08-21 overfitting audit found three separate defects that are
all the same structural gap:

* ``stale_signature_clamped`` had ONE writer and ZERO readers for the three days it existed. The
  gate lowered a lead's confidence for 202 days of signature staleness, the second-opinion fold
  put it back, and the filed bug said neither — a reader saw p_worth 0.9714, byte-identical to a
  clean rung-70 lead.
* ``_fold_second_opinion`` decided whether a corroborating second opinion may re-inflate a
  suppressed lead by testing ONE flag NAME (``downgraded_from_strong``), so the stale clamp —
  added three days later, and the only other suppression that runs before the fold — escaped it
  silently. That is now a declared policy per gate (``_SO_BOOST_POLICY``), not a name.
* ``models._INSTANCE_SUPPRESSED`` — the list that decides whether a suppression closes a
  proto-signature cluster FOREVER or only for this crash — names three of the eight suppressions,
  and the five omissions were never discussed anywhere.

So the rule this module enforces is not "document your flags". It is: A FLAG THAT NOTHING READS
IS EITHER DEAD OR AN UNFINISHED FEATURE, AND WHICH ONE IT IS MUST BE A DECISION SOMEBODY WROTE
DOWN. ``tests/test_corroboration_registry.py`` scans the tree for corroboration writes and fails
on any key that is not declared here, on any declaration nothing writes, and on any change to the
write-only set — so a new flag with no reader cannot be added by accident, only on purpose.

WHAT THIS IS NOT. It is not a schema and it does not validate at runtime: the dict stays a plain
dict, gates keep writing it directly, and a flag missing from a payload is normal (most gates do
not fire). Enforcing at write time would mean touching fifty call sites in the gates, which is
the refactor most likely to change behaviour while claiming not to.
"""

from . import utils


def added_crash_check(facts, node):
    """Return the recorded check origin when it belongs to this changeset."""
    origin = (facts or {}).get("candidate_adds_crash_reason") or {}
    recorded = utils.short_rev(str(origin.get("node") or "").lower())
    if recorded and utils.short_rev(str(node or "").lower()) == recorded:
        return origin
    return None


# The five KINDS, which are about what a flag DOES to the run, not what it describes:
#
#   evidence     a fact the run established, recorded for the reader and for later measurement.
#   promotion    it raised the verdict's confidence rung.
#   clamp        it lowered the rung by one, leaving a reportable lead.
#   suppression  it turned the verdict into an abstain: nothing is filed.
#   diagnostic   deliberately read by nothing in the pipeline — it exists so a decision can be
#                re-measured later from the persisted dossiers. This is a legitimate answer and
#                it is why the registry asks for the kind rather than just "has a reader".
KINDS = ("evidence", "promotion", "clamp", "suppression", "diagnostic")

# Policy membership counts as a reader; tests check it against this registry.
POLICY_READERS = ("policy:_INSTANCE_SUPPRESSED", "policy:_SO_BOOST_POLICY",
                  "policy:_PLANNING_CLAMPS")

# flag -> (kind, readers, note). `readers` is empty ONLY for a `diagnostic`.
#
# Keep the note to what a reader of the FLAG NAME could not guess. Where the flag has a gate with
# a full docstring, point at it rather than restating it.
REGISTRY = {
    # -- the fault-address <-> struct-field corroboration, and its promotion -----------------
    "fault_address_offset_match": (
        "promotion", ("agent/orchestrator.py", "templates/crashstack.html"),
        "The one deterministic PROMOTER in the pipeline. Verified against searchfox at gate "
        "time since 2026-08-21; before that it was model-reported while the docstring called it "
        "'a signal the model cannot fabricate'."),
    "fault_offset": ("evidence", ("agent/orchestrator.py", "templates/crashstack.html"), ""),
    "fault_field": ("evidence", ("agent/orchestrator.py", "templates/crashstack.html"), ""),
    "fault_type": ("evidence", ("agent/orchestrator.py", "templates/crashstack.html"), ""),
    "fault_offset_unverified": (
        "diagnostic", (),
        "Why a struct_layout citation did NOT promote: `refuted` (searchfox says another field "
        "starts there — a model problem) vs `unresolved` (searchfox could not answer, or the "
        "offset is inside an unenumerated base-class subobject — a tool problem). The two must "
        "not share a bucket or the refuted count means nothing."),
    "prior_signature_match": (
        "promotion", ("agent/orchestrator.py", "templates/crashstack.html"),
        "Ties to the CANDIDATE, unlike its sibling above, and carries a focus guard "
        "(exactly one in-window prior)."),
    "prior_regressor_bug": ("evidence", ("agent/orchestrator.py",), ""),

    # -- the off-stack precision gates (dead in prod while offstack.enabled=false) -----------
    "call_path_verified": (
        "diagnostic", (),
        "SF-3's positive answer. The gate acts on its ABSENCE, so nothing reads the flag."),
    "exposer_signals": ("evidence", ("report_bug.py",), ""),
    "exposer_strong": ("evidence", ("report_bug.py",), ""),
    "exposer_suspected": (
        "diagnostic", (),
        "The weaker exposer band. Since 2026-08-21 the exposer clamps to `probable` rather "
        "than `medium`, so a poison fault no longer costs the filing floor by itself."),
    "offstack_observe_only": (
        "evidence", ("bugzilla_apply.py",),
        "Canary switch: the filer must not act on an off-stack verdict while observing."),
    "offstack_noise_only": (
        "diagnostic", (),
        "The run went off-stack because every scored seed was an anchor/ubiquitous-frame hit "
        "(`build_seed`, 2026-09-07: a TaskController marker fix hid bug 2066149). Write-only "
        "until its firing rate and where the named candidate then comes from are read off prod."),
    "downgraded_from_strong": (
        "clamp", ("policy:_SO_BOOST_POLICY", "policy:_PLANNING_CLAMPS"),
        "Marks a downgrade to a lead by `_downgrade_to_lead_or_abstain`."),

    # -- the second opinion ------------------------------------------------------------------
    "second_opinion_corroborated": (
        "evidence", ("templates/crashstack.html",),
        "The SO's OPINION, set even when the band never moved. Not the same as `_boosted`."),
    "second_opinion_boosted": (
        "promotion", ("report_bug.py", "templates/crashstack.html"),
        "The boost was APPLIED. 14 of the 29 fileable verdicts in one prod month owe their rung "
        "to this, making it the pipeline's single largest promoter."),
    "second_opinion_refuted": (
        "evidence", ("report_bug.py", "templates/crashstack.html"),
        "Since 2026-08-24 it also PRINTS, via `build_dissent_note`. The symmetry with "
        "`_corroborated` is deliberately broken: on the 500-dossier snapshot 17 of 17 filed bugs "
        "carried a corroborating SO (entropy zero, and both known-wrong filings carried one at "
        "confidence `high`), so publishing agreement is authority inflation while publishing "
        "disagreement is the only variance the reader can act on."),
    "second_opinion_clamped": (
        "clamp", ("policy:_PLANNING_CLAMPS",),
        "A medium or high second-opinion refutation lowered a lead to `medium` (50)."),
    "second_opinion_clamped_strong": (
        "clamp", ("report_bug.py", "templates/crashstack.html", "policy:_PLANNING_CLAMPS"),
        "A medium second-opinion refutation changed strong-evidence to a `probable` lead."),
    "second_opinion_downgraded_strong": (
        "diagnostic", (),
        "A high-confidence refutation took strong-evidence down to a lead."),
    "second_opinion_abstained": (
        "diagnostic", (),
        "A refutation abstained a weak lead. This is the invisible channel: an abstain files no "
        "bug and never reaches `Feedback`, so this flag is the only trace the run leaves."),

    # -- signature age ------------------------------------------------------------------------
    "stale_signature": ("evidence", ("report_bug.py", "templates/crashstack.html"), ""),
    "signature_first_seen_buildid": (
        "evidence",
        ("report_bug.py", "agent/triage.py", "agent/orchestrator.py",
         "templates/crashstack.html"),
        "The 364-day windowed clock, NOT `SignatureFirstDate`'s all-time one; the two are "
        "documented as disagreeing, so both surfaces name the build."),
    "candidate_landed_after_first_seen_days": (
        "evidence", ("report_bug.py", "templates/crashstack.html"), ""),
    "stale_signature_clamped": (
        "clamp", ("report_bug.py", "templates/crashstack.html", "policy:_SO_BOOST_POLICY",
                  "policy:_PLANNING_CLAMPS"),
        "A second-opinion agreement may undo this clamp under `_SO_BOOST_POLICY`."),
    "signature_report_count": ("evidence", ("agent/orchestrator.py",), ""),
    "stale_signature_waived": (
        "diagnostic", (),
        "Why the age gate recorded `stale_signature` but did NOT clamp: `rate` (the rollup says "
        "the signature's exposure-normalised rate is rising) and/or `watchdog` (a hang or "
        "timeout crash, which fires whenever the awaited work exceeds its budget). For either, a "
        "candidate landing after the signature's first appearance disproves nothing -- on "
        "2026-08-15 that argument refuted the lead the module owner confirmed the next day (bug "
        "2063892). Write-only until the waiver's rate is read off the persisted dossiers."),
    "frequency_regression": (
        "evidence", ("bugzilla_apply.py",),
        "Rate/step regression signals; `watchdog` is included only alongside one of them."),
    "actionable_origin_postdates_signature": (
        "diagnostic", (),
        "An `actionable` verdict named as the ORIGIN of the failing code a changeset that landed "
        "this many days AFTER the signature was first seen -- so it is not the origin, and the "
        "age gate turned the verdict into a `pre_existing` abstain (the age argument's sign flips "
        "when no causation is claimed). The abstain reason carries the sentence; the flag is the "
        "count, to read once the outcome has a month of runs (2026-09-17)."),
    "actionable_origin_disputed": (
        "evidence", ("report_bug.py",),
        "`{node, bug}` of the first pass when actionable passes cite nearby lines but different "
        "origins. Prefer the triage owner and omit author needinfo if unavailable."),
    "actionable_origin_age": (
        "evidence", ("bugzilla_apply.py", "report_bug.py", "templates/crashstack.html"),
        "Candidate timing: `{landed, days_before_build, predates_signature, older_sibling?}` "
        "from `orchestrator._actionable_origin_age_facts`. The filer checks this timing for "
        "the installation-floor waiver; sibling builds are excluded from `predates_signature`."),
    "candidate_adds_crash_reason": (
        "evidence", ("corroborations.py",),
        "`{node, file, line}` where the candidate's diff adds the failing `MOZ_*` check "
        "(`orchestrator._resolve_crash_check_origin`). The age gate skips the signature's "
        "clocks and the bug links the candidate in `regressed_by` (bug 2104120)."),
    "origin_days_before_build": (
        "evidence", ("bugzilla_apply.py",),
        "Unrounded days from the origin's landing to the crash build, used for stale wakes."),

    # -- signature crash RATE (`sigtrend.trend_facts`) -----------------------------------------
    # The quantity the build-day spike rule structurally cannot compute, and the reason bug
    # 2063336 was filed by :aryx off a signature the selector had already picked on 20 run-days.
    # Recorded and RENDERED only: no rung, no clamp, no gate. Replayed at a usable lead its recall
    # is half what the current full spend already reaches, so filtering on it would cost cases --
    # its measured value is as an ORDERING and as a fact for the agent and the reader.
    # Keys are literal here, literal in `sigtrend.trend_facts` and literal in
    # `report_bug.build_trend_note`, so the scanner can see every one of them. `agent/triage.py`
    # prints the same numbers but gets them through `sigtrend.describe`, so like `sigage`'s keys it
    # reads the ARITHMETIC and not these flags -- which is why it is not declared as a reader.
    "signature_trend_installs": (
        "evidence", ("report_bug.py",),
        "DISTINCT INSTALLATIONS in the trailing window, never reports: one machine has produced "
        "81,843 of 86,196 reports in a past measurement, and over 12 matched thresholds the "
        "install-based test beat the report-based one every time with non-overlapping CIs."),
    "signature_trend_reports": (
        "evidence", ("report_bug.py",),
        "Carried only so a human surface can quote both counts. Never the test."),
    "signature_trend_expected_installs": (
        "evidence", ("report_bug.py",),
        "The baseline rate scaled by the window's CHANNEL exposure. The denominator is the whole "
        "rule: nightly's distinct installs/day fell from a median 860 in 2026-06 to 462 in "
        "2026-08, so a comparison of raw counts across that ramp measures the user base."),
    "signature_trend_ratio": (
        "evidence", ("report_bug.py",),
        "observed / expected. What both surfaces actually print, and what `sigtrend.is_rising` "
        "tests -- deliberately in place of a cut on `signature_trend_score`."),
    # -- how wide the candidate window was (`orchestrator._offstack_window`) -------------------
    # Recorded only, and only off-stack. The widening is the study's highest-value finding
    # (spike/trend/REPORT.md section 8) and it is otherwise unmeasurable in prod: the log line
    # lives ~2h on a dyno with no drain and the seed is not persisted.
    "candidate_window_hours": (
        "diagnostic", (),
        "Hours of pushlog the off-stack candidate list was drawn from. Absent on the on-stack "
        "path, whose candidates come from `Changeset.find`'s stack-file-FILTERED window over "
        "`config.get_ndays()` days -- a different quantity, which is why this is unrecorded "
        "there rather than written as that number."),
    "candidate_window_widened": (
        "diagnostic", (),
        "Did a rising signature widen the lower bound from the previous build to 24h? Paired "
        "with `signature_trend_ratio`, which is what decided it, so the deployed widening rate "
        "and the deployed containment can both be read off prod instead of off the back-test."),

    "signature_trend_score": (
        "diagnostic", (),
        "The Gamma-Poisson upper tail. NOT A PROBABILITY -- measured against a temporally "
        "shuffled null it is anti-conservative by three to five orders of magnitude (at a nominal "
        "1e-6 the null fires 7.5-22.2 times a day). An ordering statistic only: it reaches no "
        "surface, and BH on it is measurably pointless because the number of signatures tested "
        "per run-day barely varies (1,838-2,163) so a BH cutoff is a constant alpha in disguise."),
    "signature_trend_window_days": (
        "evidence", ("report_bug.py",),
        "7. A trailing week absorbs the working week by construction -- nightly install exposure "
        "runs Wed 805 / Sun 624, a 1.29x peak-to-trough that a 3-day window has to fight."),
    "signature_trend_baseline_days": (
        "evidence", ("report_bug.py",),
        "How many of the 56 baseline days were actually COLLECTED. Fewer than 21 and "
        "`trend_facts` returns nothing at all, so a cold or interrupted rollup cannot produce a "
        "confident ratio against three days of history."),
    "signature_trend_baseline_installs": (
        "diagnostic", (),
        "The baseline's own install count, kept so the ratio can be re-derived from prod data "
        "without refetching Socorro."),
    "rate_exposure": (
        "evidence", ("agent/spike_escalation.py",),
        "Requested by spike escalation to compare CPU report counts over the same complete "
        "date windows and reporting-installation exposure used by the rate detector."),

    # The next six come out of `sigage.age_facts`, whose keys were COMPUTED
    # (`"signature_first_seen_" + key`) until 2026-08-24 and so were invisible to the registry
    # scanner: five of them were live in prod dossiers, undeclared, for weeks. `agent/triage.py`
    # prints the same numbers but re-derives them by calling `age_facts` itself, so it reads the
    # arithmetic and not these flags.
    "signature_first_seen_ever": (
        "evidence", ("report_bug.py",),
        "Socorro's all-time `SignatureFirstDate`, and NOT the stale-signature gate's clock: "
        "`sigage.first_seen_ever` measures that substituting it there would clamp eight of the "
        "sixteen filings a human acted on. THE TRAP: `build_seed` puts the same NAME in the seed, "
        "and `agent/orchestrator.py` reads that one, not this flag."),
    "signature_age_days_ever": ("evidence", ("report_bug.py",), ""),
    "signature_first_seen_windowed": (
        "evidence", ("report_bug.py",),
        "The 364-day answer, carried beside the all-time one so the error between the two clocks "
        "stays measurable in prod instead of arguable."),
    "signature_age_days_windowed": ("evidence", ("report_bug.py",), ""),
    "signature_clock_drift_days": (
        "evidence", ("report_bug.py",),
        "`ever` minus `observed`. Negative past `sigage.RENAME_DRIFT_DAYS` means the signature was "
        "RENAMED, which is the only thing this number is used for."),
    "signature_rename_suspected": (
        "evidence", ("report_bug.py",),
        "The drift verdict, not a second measurement. It had not fired once in the 500 prod "
        "dossiers read on 2026-08-24 -- absence here is untested, not quiet."),

    # -- hardware: the bit-flip / broken-machine family ----------------------------------------
    "possible_bit_flip_confidence": ("evidence", ("report_bug.py",), ""),
    "possible_bit_flip_suppressed": (
        "suppression", ("policy:_INSTANCE_SUPPRESSED",),
        "Instance-scoped: one machine's flipped bit says nothing about the next report."),
    "broken_cpu_suppressed": ("suppression", ("policy:_INSTANCE_SUPPRESSED",), ""),
    "bad_machine_suppressed": ("suppression", ("policy:_INSTANCE_SUPPRESSED",), ""),
    "hardware_noise_signature_suppressed": (
        "suppression", (),
        "Deliberately NOT instance-scoped and deliberately not in `_INSTANCE_SUPPRESSED`: it "
        "says the SIGNATURE is mostly hardware error, which is equally true of every report in "
        "the cluster, and re-deriving it per crash costs ~$3 for an answer that cannot differ."),
    "hot_engine_suppressed": (
        "suppression", ("policy:_INSTANCE_SUPPRESSED",),
        "Holds only while the rate is unchanged, so later crashes of the cluster are re-checked."),
    "hot_engine_holdout": (
        "evidence", ("agent/orchestrator.py",),
        "Pre-suppression verdict summary, also stored in `hot_engine_audit`."),
    "repeat_cooldown_suppressed": (
        "suppression", ("policy:_INSTANCE_SUPPRESSED",),
        "Pre-run cooldown decision; excluded from cluster dedup so later crashes can reopen triage."),
    "test_case_suppressed": (
        "suppression", ("policy:_INSTANCE_SUPPRESSED",),
        "Pre-run decision: the crashing page is a Bugzilla attachment (a replayed test case). "
        "Instance-scoped: the signature's other reports are still triaged."),
    "repeat_cooldown_runs": (
        "diagnostic", (),
        "`{runs, kinds, version}` records the prior runs used by the cooldown."),
    "report_on_broken_cpu": ("evidence", ("report_bug.py", "agent/orchestrator.py"), ""),
    "signature_bit_flip_rate": ("evidence", ("report_bug.py",), ""),
    "signature_bit_flip_aligned": (
        "evidence", ("report_bug.py",),
        "Flip annotations excluded for page-aligned fault addresses; "
        "`signature_bit_flip_rate` still uses all reports as its denominator."),
    "signature_bit_flip_shared": (
        "evidence", ("report_bug.py",),
        "Count of flip annotations excluded by the shared-address cutoff; "
        "`signature_bit_flip_rate` still uses all reports."),
    "possible_bit_flip_page_aligned": (
        "diagnostic", (),
        "Records a flip annotation on a page-aligned fault address. "
        "Used to audit the alignment exclusion; not consumed by another gate or renderer."),
    "signature_broken_cpu_rate": ("evidence", ("report_bug.py",), ""),
    "signature_hardware_sample": ("evidence", ("report_bug.py",), ""),
    "signature_broken_cpu_reports_all_channels": (
        "evidence", ("report_bug.py",), "Measured over `sigage.ALL_CHANNEL_DAYS`."),
    "signature_hardware_sample_all_channels": ("evidence", ("report_bug.py",), ""),
    "signature_cpu_reports": ("evidence", ("report_bug.py",), ""),
    "signature_cpu_terms": ("evidence", ("report_bug.py",), ""),
    "signature_top_cpu_term": ("evidence", ("report_bug.py",), ""),
    "signature_top_cpu_share": (
        "evidence", ("report_bug.py",),
        "REPORTED, never gated: every concentration threshold from 0.40 to 0.95 eats at least "
        "one of the 19 controls, and at the gate's own sample floor it discriminates below "
        "chance (AUC 0.333)."),
    "cpu_info": (
        "diagnostic", (),
        "The crashing machine's own CPU string, recorded by the bad-machine gate. Read by "
        "nothing in the pipeline and kept anyway: until 2026-08-19 this field had never reached "
        "any prompt at all, which is how a reviewer came to be the first to notice that 55 of a "
        "signature's 58 reports sat on one ordinary CPU."),
    "machine_crash_count": ("diagnostic", (), "The bad-machine gate's inputs, kept so the "
                            "thresholds can be re-fit from persisted dossiers."),
    "machine_distinct_cpus": ("diagnostic", (), ""),
    "machine_distinct_signatures": (
        "diagnostic", (),
        "The fourth of the same family, and the conjunct the gate actually branches on -- off the "
        "seed's `install_history`, though, never off this flag. The first scanner missed it "
        "because it is a key in `flags = {...}` rather than a later `flags[...] =` line."),
    "machine_span_seconds": (
        "diagnostic", (),
        "The one bad-machine threshold with no panel behind it (worklist rank 16): 1800s was "
        "read off bug 2047016, whose machine the diversity conjunct already spares."),

    # -- the candidate's own history -----------------------------------------------------------
    "candidate_backedout": ("evidence", ("templates/crashstack.html",), ""),
    "candidate_backedout_by": ("evidence", ("templates/crashstack.html",), ""),
    "candidate_backedout_suppressed": (
        "suppression", ("templates/crashstack.html",),
        "Not instance-specific (`_INSTANCE_SUPPRESSED`); counts toward cluster suppression."),
    "candidate_backedout_origin_present": (
        "evidence", ("agent/orchestrator.py", "templates/crashstack.html"),
        "`{file, line}`: cited build code still blames the candidate; exempts actionable "
        "verdicts from backout suppression."),
    "candidate_is_backout": ("evidence", ("templates/crashstack.html",), ""),
    "candidate_backout_same_push": ("evidence", ("templates/crashstack.html",), ""),
    "candidate_backout_suppressed": ("suppression", ("templates/crashstack.html",), ""),
    "candidate_backout_capped": (
        "clamp", ("templates/crashstack.html", "policy:_PLANNING_CLAMPS"), ""),
    "candidate_arrived_by_merge": (
        "evidence", ("report_bug.py",),
        "The candidate reached the channel with a MERGE push (a whole cycle at one pushdate), "
        "so `candidate_in_pushlog_window` is true and means nothing: 5,192 changesets for the "
        "beta build after the 2026-08-13 merge against 45-122 for an ordinary one. Read by "
        "`is_suspected_regression`, which returns False on it -- no `regression` keyword, no "
        "`regressed_by`, no \"Suspected regressor\". Off-stack only: a merge push gets no "
        "`changesets` rows (`pushlog.collect`), so nothing can score onto a frame."),
    "candidate_in_pushlog_window": (
        "evidence", ("report_bug.py", "eval/calibrate.py"),
        "Gates the filed bug's regression PROSE, its `regression` keyword and its `regressed_by` "
        "field. It does NOT select a calibration table: keying the published probability on it "
        "was tried and measured dead (Fisher p=0.257 on the rows whose label can vary)."),

    # -- compiled-out --------------------------------------------------------------------------
    "compiled_out_suppressed": (
        "suppression", ("agent/schema.py", "templates/crashstack.html"),
        "Also read by `_skeptic_veto`: it is what lets a build-flag `fail` bind."),
    "compiled_out_symbol": ("evidence", ("templates/crashstack.html",), ""),
    "compiled_out_macro": ("diagnostic", (), ""),
    "compiled_out_provenance": (
        "evidence", ("templates/crashstack.html",),
        "`mechanism` when the verdict's own statement names the symbol, `diff` when only the "
        "candidate's diff does. The published sentence differs, because only the first licenses "
        "'the mechanism rests on X'."),
    "compiled_out_rev": (
        "diagnostic", (),
        "Which revision the moz.configure switch was read at. Recorded because the body clock "
        "(searchfox, tip) and the switch clock (hg, build rev) are different clocks."),

    # -- sensitivity ----------------------------------------------------------------------------
    "memory_unsafe": (
        "evidence", ("sensitive.py",),
        "Withhold public analysis when the report or its population matches the poison rules. "
        "Read by `sensitive.is_withheld` for publishing and filing restrictions; "
        "does not change the verdict."),
    "memory_unsafe_signals": (
        "evidence", ("bugzilla_apply.py",),
        "Which deterministic test fired, so a withheld page can say why without re-deriving it."),

    # -- threads ---------------------------------------------------------------------------------
    "absent_named_threads": (
        "diagnostic", (),
        "The quoted thread names a verdict asserted that this process does not have."),
    "absent_thread_clamped": ("clamp", ("policy:_PLANNING_CLAMPS",), ""),

    # -- the awaited work of a shutdown hang (bug 2073349) -----------------------------------
    "hang_awaited_work": (
        "evidence", ("report_bug.py", "bugzilla_apply.py", "templates/crashstack.html"),
        "`hang.awaited_summary` at gate time: the thread the main thread waits for, its top "
        "frames, its bucket key and a deterministic bucket title. The bug prints the frames, the "
        "filer keys a bucket-holder signature's dedup and fallback title on it."),
    "hang_awaited_origin": (
        "evidence", ("report_bug.py", "agent/orchestrator.py", "templates/crashstack.html"),
        "The blame of the awaited work's frame (`hang.awaited_origin`), which "
        "`_apply_hang_origin_gate` made the actionable verdict's `candidate`: node, bug, author, "
        "frame. The bug says 'last changed by', the age gate waives itself on it."),
    "hang_model_origin": (
        "diagnostic", (),
        "The candidate the model had picked before the awaited work's blame replaced it -- on "
        "37d5021a the wait code's own changeset. How often the model routes by the wait."),
    "hang_bucket_age_waived": (
        "diagnostic", (),
        "The age gate's actionable flip was skipped because the candidate is the awaited work's "
        "blame: the signature's first-seen is the catch-all's clock, not this bucket's."),
    "hang_wait_not_actionable": (
        "suppression", ("templates/crashstack.html",),
        "An `actionable` verdict whose cited mechanism files are all the WAITING thread's -- it "
        "explains the wait every report under the signature shares, which is the [meta] "
        "tracker's subject -- became a `pre_existing` abstain. Instance-level on purpose: the "
        "next run on the cluster may read the awaited thread."),
    "oom_not_actionable": (
        "suppression", ("templates/crashstack.html",),
        "The OOM gate changed `actionable` to `abstain` / `resource_exhaustion`. "
        "`{kind, reason, memory}` records the size class, crash reason and memory summary; "
        "optional `site` identifies a caller whose size is not the failed request."),
    "oom_gate_waived": (
        "diagnostic", (),
        "The OOM gate kept `actionable`: this report is in a skewed, rising OS cohort. "
        "Diagnostic only."),
    "os_cohort": (
        "diagnostic", (),
        "OS-cohort diagnostics without the weekly series. The OOM gate reads the seed's copy."),
    "archetypes": (
        "evidence", ("feedback.py",),
        "The slugs that fired, copied onto `Feedback` so `scoreboard()[\"by_archetype\"]` can "
        "ask whether a row helped. Note the denominator is FILED bugs, so a row that fires on "
        "19 of 840 analysed crashes and files none scores zero by construction."),
    "skeptic_build_flag_unbound": (
        "diagnostic", (),
        "A skeptic `fail` that rested on a compile-flag claim and was NOT allowed to bind. Its "
        "failure mode is a false abstain, which reaches no scoreboard, so this is the count."),
    "skeptic_alternatives_unbound": (
        "diagnostic", (),
        "Claim refs of skeptic failures excluded by `schema.is_alternative_check`."),
    "skeptic_same_bug_nodes": (
        "evidence", ("agent/schema.py",),
        "Seed node-to-bug entries for the candidate's bug, retained for skeptic revalidation "
        "without the seed context."),
    "skeptic_presence_unbound": (
        "diagnostic", (),
        "A skeptic `fail` whose stated ground was that the candidate is ALREADY PRESENT in the "
        "crashing build, and which was therefore not allowed to bind: presence in the build is "
        "the precondition for causing the crash, not a refutation of it (crash 0027161c, "
        "2026-09-06: bug 2066155 vetoed as 'already present ... cannot be blamed'). Same "
        "invisible-abstain failure mode as `skeptic_build_flag_unbound`, hence a count."),
    # -- per-version crash rate (`sigage.version_rates`, `orchestrator._record_version_step`) --
    "version_step": (
        "diagnostic", (),
        "Which version's SHARE of its own crash reports is >= `step_ratio` times the preceding "
        "version's, AT THE VERSION BOUNDARY, as one readable string. Until 2026-09-09 this was "
        "reports/day with no denominator, and it read a population shift as '155.0.1 at 4.5x "
        "the rate of 155.0' (bug 2070489)."),
    "version_step_ratio": (
        "diagnostic", (),
        "The step as a number, so the threshold can be re-derived from prod."),
    "version_step_kind": (
        "diagnostic", (),
        "Where in the version's life the step sits; only `boundary` is recorded as a step at "
        "all (`sigage.step_timing`). Kept so a later reader can tell a pre-timing dossier from "
        "a post-timing one."),
    "version_date_event": (
        "diagnostic", (),
        "The version's share rose >= `step_ratio` times the previous version's, but only from a "
        "DAY inside its life, its first days having matched the previous version: a deployment, "
        "rollout, OS update or signature split, not the build. Recorded instead of a step; the "
        "count of these is how often the old block would have handed the model a false step."),
    # -- Nimbus recipe matches --
    "nimbus_onset": (
        "evidence", ("report_bug.py",),
        "Live recipes published before the first report, not excluded by channel/version "
        "checks, and sharing terms with the top source frames."),
    "stale_signature_watchdog_unwaived": (
        "diagnostic", (),
        "A hang/timeout crash whose candidate landed after the signature existed and which had "
        "NO frequency signal (`rate` or `step`), so the age gate clamped it. Until 2026-09-09 the "
        "watchdog alone waived the clamp and filed three unanswered bugs (2069191, 2069353, "
        "2070489). If a module owner ever confirms a regressor this flag sat on, revisit."),
    # -- novelty (`sigage.novelty_facts`, `orchestrator._record_signature_age_facts`) -----------
    "signature_novelty_unreliable": (
        "evidence", ("agent/triage.py", "report_bug.py"),
        "Why 'this signature is new' cannot be trusted, comma-joined: `module_frames` (the name "
        "carries unsymbolicated module frames, i.e. a symbol gap minted it) and/or "
        "`late_first_report` (its first report came after a tenth of the version's reports were "
        "in). Read by the crash brief, which swaps the trustworthy-window closer for a warning, "
        "and by the filed bug's age note. Bug 2070554 is the case."),
    "signature_module_frames": (
        "evidence", ("report_bug.py",),
        "The bare module names in the signature (`ntdll.dll`, `kernelbase.dll`), so the bug can "
        "say which frames were unsymbolicated."),
    "signature_first_report_date": (
        "evidence", ("report_bug.py",),
        "The signature's first report anywhere, as a DATE (Socorro `SignatureFirstDate`). Not an "
        "age clock -- the ages use builds -- but the fact the late-first-report test is about."),
    "signature_first_report_lag_days": (
        "evidence", ("report_bug.py",),
        "Days between the crash version's first reporting day and the signature's first report."),
    "version_reports_before_first_report": (
        "evidence", ("report_bug.py",),
        "The share (0..1) of the crash version's crash reports that had already arrived when the "
        "signature was first reported. A crash the build introduced is in the first few percent; "
        "bug 2070554 sat at 0.53."),
    # -- the signature FAMILY (`sigfamily`, `orchestrator._signature_family_facts`) -------------
    # What else this crash has been called. One filing in eight was named for a crash that
    # already had another name, with an open bug on the old name 17 times out of 18 (plans/24);
    # these are how the filed bug, the filer's venue search and the volume sentence learn it.
    "signature_family_lookup": (
        "evidence", ("sigfamily.py",),
        "`ok` / `no_candidates` / `no_history` / `ineligible` / `disabled` / `failed`. Recorded "
        "on every run so a failed or disabled lookup is distinguishable from 'no predecessor' in "
        "the persisted data; `sigfamily.family_from_corroborations` refuses to rebuild a family "
        "for a run that recorded none."),
    "signature_predecessor": (
        "evidence", ("report_bug.py",),
        "The loudest older name of this crash that STOPPED on the build this one started (a "
        "handoff). The filed bug's age note leads with it instead of 'this signature is new'."),
    "signature_predecessors": (
        "evidence", ("sigfamily.py",),
        "Every handoff predecessor, loudest first: the filer searches Bugzilla under all of them "
        "(`bugzilla_apply._family_spellings` via `sigfamily.family_from_corroborations`)."),
    "signature_predecessor_before": (
        "evidence", ("report_bug.py",),
        "The predecessor's reports on the builds of the 28 days before the handoff build."),
    "signature_predecessor_after": (
        "evidence", ("report_bug.py",),
        "...and on builds from the handoff build on. The pair is the handoff, quoted in the bug."),
    "signature_predecessor_change": (
        "evidence", ("report_bug.py",),
        "`sigfamily.describe_change`: which frame became which, in one clause."),
    "signature_predecessor_first_seen_ever": (
        "evidence", ("report_bug.py",),
        "The predecessor's `SignatureFirstDate` build -- the crash's age, as opposed to the "
        "name's."),
    "signature_handoff_build": (
        "evidence", ("report_bug.py", "sigfamily.py"),
        "This signature's first build on the channel: the moment the crash took the new name, and "
        "the `venue_since` clock of a bug reached through the old one."),
    "signature_handoff_alignment": (
        "evidence", ("report_bug.py", "sigfamily.py"),
        "`build` (the old name kept reporting on old builds: a code change renamed it), `date` "
        "(it stopped on every build at once: a skip-list change or a symbol gap, no changeset can "
        "be the cause) or `unknown` (nightly, whose old builds die too fast to tell)."),
    "signature_fan_in": (
        "evidence", ("report_bug.py", "sigfamily.py"),
        "Distinct predecessors that handed off to this name; two or more is a catch-all minted by "
        "a generic frame (CheckLogMessage took every sandbox CHECK), and the bug says so."),
    "signature_siblings_live": (
        "evidence", ("report_bug.py", "sigfamily.py"),
        "Sibling names for venue searches and volume counts, filtered by "
        "`sigfamily.is_filing_sibling`: pushed-down siblings pass only when undecided."),
    "signature_family_first_seen_ever": (
        "evidence", ("report_bug.py", "sigfamily.py"),
        "The oldest `SignatureFirstDate` over this name and its handoff predecessors."),
    "bug_comment_facts": (
        "diagnostic", (),
        "Bug-comment summaries supplied to triage, with bug metadata and reader cost. "
        "No gate or filer reads this diagnostic."),
    "signature_sibling_reports": (
        "diagnostic", (),
        "Stores all sibling facts used by the brief, which displays at most five rows, for "
        "later comparison with the verdict. No gate or filer reads this diagnostic."),
    "poison_population": (
        "diagnostic", (),
        "Access-fault and poison counts for the signature and its frame variants or spellings, "
        "retained for calibration. The sensitivity check reads the seed's copy."),
    "fault_address_population": (
        "evidence", ("bugzilla_apply.py",),
        "Fault-address counts shown in the brief. The filer refuses the agreement floor waiver "
        "when they are scattered on an old, unexplained state (bug 2107930)."),
    "stale_signature_family_clock": (
        "evidence", ("report_bug.py",),
        "The age gate measured the candidate's lateness from the PREDECESSOR's first build, not "
        "this signature's -- only a handoff moves that clock. The timing note names the old name "
        "so the reader can find the build on crash-stats."),
    "crash_in_step_version": (
        "evidence", ("agent/orchestrator.py",),
        "Is the triaged report ON the step version? When it is, the crash's own pushlog window "
        "(the previous build to this one) is the set of changes that shipped with the step. Read "
        "by `_step_tied`: with the candidate in that window, a second-opinion refutation clamps "
        "the lead to `low` instead of abstaining it."),
    "second_opinion_refuted_step_kept": (
        "diagnostic", (),
        "A medium-or-better refutation met a step-tied lead and clamped it to `low` instead of "
        "abstaining it. The count of how often the blind reviewer's mechanism read disagrees "
        "with the version-step evidence; when `Feedback` later says which was right, this is "
        "the flag to join on."),
    "file_components": (
        "evidence", ("report_bug.py",),
        "Component estimates for the changeset, stack and overlap (`bugcomponents.file_components`). "
        "The author-based filing fallback requires a match with one of these pairs."),
    "history_components": (
        "evidence", ("report_bug.py",),
        "`{product: component}` inferred by `bugcomponents.history_component`. "
        "Refines General with same-product history before cross-product history."),
    "significant_frame": (
        "evidence", ("report_bug.py",),
        "`{function, file, component}` from `bugcomponents.jvm_significant`. "
        "Refines General before history in the same product. A cross-product frame follows "
        "same-product history."),
}


# Tests require promotions and clamps to have a report_bug.py reader or an explanation here.
UNPUBLISHED = {
    "fault_address_offset_match":
        "7 of 500 runs, 0 of 17 filings. The offset match itself is published as prose by "
        "`_explanation_comment` when the verdict rests on it; the FLAG is the promotion's "
        "audit trail, not the reader's sentence.",
    "prior_signature_match":
        "2 of 500 runs, 0 of 17 filings.",
    "downgraded_from_strong":
        "Shared downgrade marker; the calling gate supplies the specific reason.",
    "candidate_backout_capped":
        "Caps the decision at lead; the candidate's backout status is shown on the crash page.",
    "second_opinion_clamped":
        "Sets confidence to 50, below the default filing threshold. Incomplete fixes may still file.",
    "absent_thread_clamped":
        "Sets confidence to 50, below the default filing threshold. Incomplete fixes may still file.",
}


def declared(flag):
    """The ``(kind, readers, note)`` declaration for *flag*, or ``None``."""
    return REGISTRY.get(flag)


def write_only():
    """The flags nothing reads — every one a deliberate ``diagnostic``, or the test fails."""
    return {f for f, (_kind, readers, _n) in REGISTRY.items() if not readers}


def suppressions():
    """The flags that turn a verdict into an abstain."""
    return {f for f, (kind, _r, _n) in REGISTRY.items() if kind == "suppression"}
