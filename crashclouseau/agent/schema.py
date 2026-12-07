# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Dossier schema & strong-evidence contract (plan #03).

Pure-data Pydantic models + the every-claim-has-a-citation validation rule, plus
the parse/validate helpers the #02 substrate calls on the principal's best-effort
trailing ```json handoff (mirrors bugbug's ``parse_plan``). There is no strict
JSON-schema exported to any API: structured output is validated *after* parse, and
``parse_and_validate`` never lets an uncited/hallucinated claim survive: on a
validation failure it SALVAGES — keeps the sub-objects (and verdict) that validate,
drops the ones that don't — so a single malformed optional field can't discard a
properly-cited verdict; a verdict that fails its own grounding rules is still forced
to abstain. Only stdlib + pydantic + ``config``/``logger`` are imported at module scope
here (no db/SDK/network); ``_skeptic_veto`` additionally does a LOCAL import of
``crashclouseau.compiled_out``, which is pure stdlib ``re`` + ``logger`` at import time and
keeps its own hgedge/searchfox imports lazy, so the no-network property is unchanged.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Literal, Union

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from crashclouseau import config
from crashclouseau.logger import logger


# --------------------------------------------------------------------------- #
# Enums (str-valued so they serialize cleanly to/from JSON)
# --------------------------------------------------------------------------- #
class FailureClass(str, Enum):
    uaf = "uaf"
    null_deref = "null_deref"
    assertion = "assertion"
    oob = "oob"
    shutdownhang = "shutdownhang"
    # Real Firefox crash families the original vocabulary simply could not say. Left out,
    # the model's honest ``"oom"`` was an enum error, and because ``CrashBrief`` validates
    # whole in ``_salvage`` that dropped EVERY frame of the brief: 21 prod dossiers in a
    # month (``oom`` x17). Silent, too — nothing but the UI reads the brief.
    oom = "oom"
    stackoverflow = "stackoverflow"
    other = "other"

    @classmethod
    def _missing_(cls, value):
        """Case-fold, then degrade an unknown class to ``other`` instead of binning the
        crash brief. A VOCABULARY field on model-supplied JSON needs a total function, not
        another finite list — ``_KIND_ALIASES``/``_SIDE_ALIASES`` have each been extended
        several times and still miss values. ``other`` is the non-behaviour-asserting
        member, so an unrecognized class can never assert a mechanism it hasn't earned.

        Persistence note: once an ``oom`` dossier is written, an older build's enum cannot
        read the row back (``dossier_from_db_json`` raises). Do not roll the members back
        selectively; ``_missing_`` alone does not have that property."""
        s = str(value or "").strip().lower()
        for member in cls:
            if member.value == s:
                return member
        return cls.other


class Decision(str, Enum):
    strong_evidence = "strong-evidence"
    lead = "lead"
    # A crash worth filing on its own facts (Calixte, 2026-09-17): the mechanism is ESTABLISHED
    # (a cited line and the condition that fires it), the failing code has an owner, and no
    # changeset is claimed as the cause. ``candidate`` is that code's ORIGIN by blame -- how the
    # owner and the product::component are found -- and is accused of nothing. Born from crash
    # 0015b3bf (CheckLogMessage, release, 75-day-old signature): two runs on the same evidence
    # said culprit 85 then abstain 25, because neither box fit. See ``Verdict._consistency_rule``
    # and ``Dossier._actionable_needs_an_origin``.
    actionable = "actionable"
    abstain = "abstain"


class AbstainKind(str, Enum):
    """WHY a run abstained, in one word. Descriptive; nothing gates on it.

    THE CONTRACT AND THE BEHAVIOUR HAD DIVERGED. ``system.md`` says ``abstain`` is "ONLY for
    genuine noise", and that is not what the model does with it: over 30 days of prod, 1,646
    of the 2,325 abstains (71%) are model-authored, and reading them they are full of specific,
    correct conclusions -- "the fault is inside AMD's driver binary", "``GMPLoader::Load``'s
    intentional MOZ_CRASH when ``PR_LoadLibraryWithFlags`` fails with ERROR_COMMITMENT_LIMIT",
    "the real culprit lives in the JS-side async-shutdown clients that failed to resolve".
    An abstain is not "nothing found"; it is usually "found something, and it is not a
    changeset". All of that lands in ``abstain_reason`` free text and reaches nobody.

    WHY THE MODEL EMITS IT RATHER THAN A CLASSIFIER READING IT BACK. This taxonomy was derived
    by reading a random 22 and then trying to apply it to all 1,648 by keyword -- and the
    keyword pass FAILED: it scored ``hardware`` at 26.8% because agents RULING OUT hardware say
    the word ("the signature's low hardware-attribution rate"), and 22% would not classify at
    all though most of that residue plainly said "nothing in the window explains it". A
    category the writer knows and the reader has to guess is a category that has to be written
    down.

    THE POINT OF THE SPLIT is that most of these abstains are CORRECTLY silent and a few are
    not, and today nothing can tell them apart. ``third_party``/``hardware``/
    ``resource_exhaustion``/``not_symbolicated``/``noise`` are crashes that are not ours to
    fix or not worth anyone's time. ``no_candidate_explains_it`` and ``pre_existing`` are our
    code, really crashing, with the cause unfound or old -- the only two where a human might
    want to see something. Nothing acts on that yet, deliberately: this ships so the shares
    become measurable from prod before any surface reads them.

    ``other`` is the ``_missing_`` target for the same reason ``FailureClass`` has one -- see
    that enum's note. An ABSENT field stays ``None`` and means "not stated", which is a
    different fact from ``other`` ("stated, unrecognised") and from ``noise`` ("stated,
    nothing here"). Never required: a field the model may omit must never destroy a verdict,
    which is what the 2026-08-05 citation-kind losses cost."""

    third_party = "third_party"
    not_symbolicated = "not_symbolicated"
    resource_exhaustion = "resource_exhaustion"
    hardware = "hardware"
    pre_existing = "pre_existing"
    no_candidate_explains_it = "no_candidate_explains_it"
    noise = "noise"
    # NOT MODEL-EMITTED, and deliberately absent from the prompt: this is OUR machinery
    # failing, not a judgement about the crash. A handoff that could not be parsed, or a
    # dossier that failed validation, currently lands in the same undifferentiated abstain
    # bucket as a driver crash -- which is exactly how 45 destroyed verdicts (mean $3.00,
    # evidence intact, verdict discarded) stayed invisible for a month. Set by
    # ``_bare_abstain`` and by the salvage path. The enum would accept the string from a
    # model too -- nothing enforces the split -- but the word appears nowhere in the prompt,
    # so in practice it means what it says.
    pipeline_error = "pipeline_error"
    other = "other"

    @classmethod
    def _missing_(cls, value):
        s = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
        for member in cls:
            if member.value == s:
                return member
        return cls.other


class StateOrigin(str, Enum):
    """How an actionable verdict attributes the failing state."""

    reachable = "reachable"
    unreachable_suspect = "unreachable_suspect"
    unreachable_unknown = "unreachable_unknown"


class Confidence(str, Enum):
    low = "low"
    medium = "medium"
    # ``probable`` sits between ``medium`` and ``high``. Under the worth-investigating pivot
    # a lead MAY self-assert up to ``probable`` (a strong worth-investigating estimate for a
    # coherent, well-linked clue), AND a deterministic corroboration (computed outside the
    # LLM — e.g. a fault-address == struct-field-offset match, in
    # ``orchestrator._apply_corroboration_gate``) also raises a bare lead to ``probable``.
    # Only ``high`` stays reserved: reachable solely by a VERIFIED strong-evidence chain (a
    # lead's ``high`` is clamped one notch to ``probable`` by ``_consistency_rule``).
    probable = "probable"
    high = "high"


class SkepticStatus(str, Enum):
    passed = "pass"
    failed = "fail"
    unverifiable = "unverifiable"


class CitationKind(str, Enum):
    searchfox = "searchfox"
    diff_line = "diff_line"
    stack_frame = "stack_frame"
    struct_layout = "struct_layout"
    ref = "ref"


# Categorical confidence -> numeric, for the abstain_below_confidence floor.
# NOTE: config ``abstain_below_confidence`` is deliberately set to ``high``'s score
# (0.85) so the floor + strict ``<`` in Verdict._consistency_rule enforce system.md's
# "strong-evidence REQUIRES confidence:high". These two move together: lowering this
# score or the config floor re-admits medium; raising the floor above 0.85 makes
# strong-evidence impossible.
CONFIDENCE_SCORE: dict[Confidence, float] = {
    Confidence.low: 0.25,
    Confidence.medium: 0.5,
    Confidence.probable: 0.70,
    Confidence.high: 0.85,
}


# --------------------------------------------------------------------------- #
# Citations (a discriminated union on ``kind``)
# --------------------------------------------------------------------------- #
# A citation's ``node`` is only ever used as one thing: the revision component of an
# hg URL. So it has to BE a revision. The model does not always oblige — it treats the
# field as a place to say where it looked, and bug 2061961 was filed with
#     [servo/components/style/data.rs](https://hg.mozilla.org/mozilla-central/file/tip (channel nightly)/servo/components/style/data.rs)
# because the handoff said ``"node": "tip (channel nightly)"``. That is a dead link in the
# one section of the comment whose entire purpose is letting a reader check the analysis
# without leaving the bug, and it is worse than no link: on crashstack.html a truthy node
# also SUPPRESSES the permalink fallback, so the page loses the reference altogether.
#
# Accepts a 7-40 char hex node (hg short or full, and a git sha), plus the symbolic ``tip``,
# which hg resolves and which is what the model means when it says it read current source.
# Anything else is prose: try the first whitespace-delimited token, since a revision never
# contains a space and the rest is commentary ("tip (channel nightly)", "c998e317e0cc (bug
# 2042063)"), and otherwise drop it — an empty node lets the permalink/label fallbacks run.
#
# Deliberately NOT applied to ``Candidate.node``: gates, backout resolution and the
# autofiler all read that one, so silently blanking it would change a verdict rather than
# a link. A citation's node has no such consumer (see StackFrameCitation.node's note).
_HG_REV_RE = re.compile(r"^(?:[0-9a-fA-F]{7,40}|tip)$")


def _clean_rev(v):
    """A usable hg revision from whatever the model put in a citation's ``node``, or ""."""
    if v is None:
        return ""
    s = str(v).strip()
    if not s or _HG_REV_RE.match(s):
        return s
    head = s.split()[0].strip("(),;:")
    return head if _HG_REV_RE.match(head) else ""


class SearchfoxCitation(BaseModel):
    kind: Literal["searchfox"] = "searchfox"
    permalink: str
    symbol_id: str
    repo: str
    rev: str = ""


class DiffLineCitation(BaseModel):
    kind: Literal["diff_line"] = "diff_line"
    node: str
    filename: str
    line: int
    side: Literal["added", "deleted", "context"]
    content: str

    @field_validator("node", mode="before")
    @classmethod
    def _clean_node(cls, v):
        return _clean_rev(v)


class StackFrameCitation(BaseModel):
    """A frame of the crashing stack, cited as evidence.

    Every field is optional and ``None``-tolerant, for the reason ``CrashFrame`` already
    documents below: symbolication emits nulls for an opaque frame (macOS
    ``os_unfair_lock``, JIT/stub/driver frames), and this model cites THOSE VERY FRAMES.
    A default alone is not enough — pydantic rejects an explicit ``null`` regardless of the
    default — so the before-validators are the load-bearing half. Measured over 1950 prod
    handoffs: the defaults recover 1 lost verdict, the coercion recovers 14.

    The cost of making everything optional is that ``{"kind": "stack_frame"}`` would
    otherwise be a content-free citation that satisfies the ``Cited`` min-citations
    anti-hallucination rule — and, with ``stackpos`` defaulting to 0, would render as
    "frame #0", i.e. the CRASHING frame, out of thin air. ``_must_point_somewhere`` is what
    keeps the guarantee: a citation has to name something."""

    kind: Literal["stack_frame"] = "stack_frame"
    uuid: str = ""
    stackpos: int = 0
    filename: str = ""
    function: str = ""
    line: int = 0
    # NOT required: a stack frame legitimately has no changeset when the frame is not
    # attributable (no source file, or a file no changeset in the window touched) —
    # ``CrashFrame.node`` above is already ``""`` for exactly that case, and the sibling
    # ``AreaExpert.node`` defaults too. Required, it was a whole-dossier grenade: on
    # dossier 5748 the model omitted it on two frames cited inside
    # ``verdict.consistency.citations[]``, ``_salvage`` dropped the entire verdict, and a
    # correct $1.75 analysis became "dossier validation failed (verdict unusable)". Safe
    # to default because NO GATE reads a citation's ``node`` (every gate reads
    # ``candidate.node``); the one consumer is the offline ``eval.metrics._nodes_in_dossier``
    # node set, which already does ``getattr(cite, "node", None)`` and skips a falsy value —
    # and it could not have seen a nodeless citation before this default existed either, so
    # no metric moves. This also un-grenades ``DataFlowHypothesis.crash_site`` below, where a
    # nodeless frame used to drop the whole ``data_flow`` sub-object via ``_salvage``.
    node: str = ""

    @field_validator("uuid", "filename", "function", mode="before")
    @classmethod
    def _none_to_empty(cls, v):
        return "" if v is None else v

    @field_validator("node", mode="before")
    @classmethod
    def _clean_node(cls, v):
        """Also covers the None -> "" coercion the sibling validator does."""
        return _clean_rev(v)

    @field_validator("stackpos", "line", mode="before")
    @classmethod
    def _none_to_zero(cls, v):
        return 0 if v is None else v

    @model_validator(mode="after")
    def _must_point_somewhere(self):
        """A citation must identify a frame. ``stackpos``/``line`` do NOT count: both
        default to 0, so accepting them alone would let a bare ``{"kind":"stack_frame"}``
        pass as a citation of frame #0. The real case this must keep working is the opaque
        frame — ``function`` known, everything else null — and it does."""
        if not (self.uuid or self.filename or self.function or self.node):
            raise ValueError("stack_frame citation identifies no frame")
        return self


class StructLayoutCitation(BaseModel):
    """A deterministic C++ memory-layout fact from ``mcp__searchfox__field_layout``:
    field ``field`` of type ``type_name`` sits at byte ``offset``. Its purpose is to
    make a null/small-address fault VERIFIABLE — the corroboration gate
    (``orchestrator``) confirms ``offset`` equals the crash's fault address outside
    the LLM, so this can raise a lead's confidence without trusting model prose."""

    kind: Literal["struct_layout"] = "struct_layout"
    type_name: str
    field: str = ""
    offset: int
    repo: str = "mozilla-central"


class RefCitation(BaseModel):
    """A pointer at something the agent READ that none of the four kinds above can express.

    This closes a STRUCTURAL gap, not a spelling one. The union predates the
    ``mcp__source__raw_file`` and ``mcp__history__{file_history,blame,changeset}`` tools:
    the agent reads a changeset, cites it honestly, and there is no legal ``kind`` to
    write. ``_KIND_ALIASES`` cannot help — it only repairs spellings of kinds that exist.
    Measured over 1950 prod handoffs this was the single largest loss: 22 of the 41
    verdicts destroyed by validation, still firing as of 2026-08-04.

    It is deliberately the WEAKEST citation kind. ``orchestrator._has_verified_callpath``
    (the off-stack SF-3 gate) keys on ``isinstance(c, SearchfoxCitation)``, so a ``ref``
    cannot manufacture strong evidence; it only stops honest evidence being thrown away."""

    kind: Literal["ref"] = "ref"
    # ``rev``/``path`` are accepted as aliases because they are what the tools' own output
    # calls these things, and the model copies that vocabulary: 21 prod citations name the
    # changeset ``rev`` and the file ``path``. They still validated (on ``content``), but
    # both pointers were dropped, so the page showed bare prose where it could have linked
    # the file. Aliasing costs nothing and recovers the link.
    node: str = Field(default="", validation_alias=AliasChoices("node", "rev"))
    filename: str = Field(default="", validation_alias=AliasChoices("filename", "path"))
    line: int = 0
    symbol_id: str = ""
    permalink: str = ""
    content: str = ""
    # Needed because the two aliases above otherwise REPLACE the field names, which would
    # break every dossier already persisted with ``node``/``filename`` keys.
    model_config = ConfigDict(populate_by_name=True)

    @field_validator("filename", "symbol_id", "permalink", "content", mode="before")
    @classmethod
    def _none_to_empty(cls, v):
        return "" if v is None else v

    @field_validator("node", mode="before")
    @classmethod
    def _clean_node(cls, v):
        """Also covers the None -> "" coercion the sibling validator does. This is the
        kind bug 2061961's dead link came through: ``ref`` is the catch-all, so it is
        where the model is most likely to write prose instead of a revision."""
        return _clean_rev(v)

    @field_validator("line", mode="before")
    @classmethod
    def _none_to_zero(cls, v):
        return 0 if v is None else v

    @model_validator(mode="after")
    def _must_point_somewhere(self):
        """Same guarantee as ``StackFrameCitation``: every field defaulting would make
        ``{"kind":"changeset"}`` a citation of nothing that still satisfies the
        min-citations rule. Verified to recover the same 22 verdicts as the unguarded
        version while still refusing a content-free citation."""
        if not any((self.node, self.filename, self.symbol_id, self.permalink,
                    self.content)):
            raise ValueError("ref citation points at nothing")
        return self


Citation = Annotated[
    Union[SearchfoxCitation, DiffLineCitation, StackFrameCitation, StructLayoutCitation,
          RefCitation],
    Field(discriminator="kind"),
]


class Cited(BaseModel):
    """Base for any claim-bearing model: it must carry at least
    ``config.get_min_citations_per_claim()`` citations or validation fails."""

    citations: list[Citation] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_citations(self):
        minimum = config.get_min_citations_per_claim()
        if len(self.citations) < minimum:
            raise ValueError(
                f"{type(self).__name__} needs >= {minimum} citation(s), "
                f"got {len(self.citations)}"
            )
        return self


# --------------------------------------------------------------------------- #
# Content models
# --------------------------------------------------------------------------- #
class CrashFrame(BaseModel):
    # Defaulted for the same reason as the ``_none_to_empty`` fields below: an INLINED frame
    # has no position of its own, and the model omitted ``stackpos`` on 52 prod frames.
    stackpos: int = 0
    function: str = ""
    filename: str = ""
    line: int = 0
    node: str = ""
    inlines: list[str] = Field(default_factory=list)
    trust: str | None = None

    @field_validator("function", "filename", "node", mode="before")
    @classmethod
    def _none_to_empty(cls, v):
        """Symbolication can emit a null ``function``/``filename`` for an opaque frame
        (e.g. macOS ``os_unfair_lock``, JIT/stub frames). These are ``str`` fields, so a
        literal ``None`` would fail validation and — since ``CrashBrief.frames`` is
        validated as a whole in ``_salvage`` — drop the ENTIRE crash brief (every frame)
        and force a false abstain. Coerce ``None`` -> ``""`` so a single opaque frame is
        kept (empty) instead of discarding the crash context."""
        return "" if v is None else v

    @field_validator("stackpos", "line", mode="before")
    @classmethod
    def _int_none_to_zero(cls, v):
        """The same hazard, one field short of where it was first fixed. ``line`` is
        EXACTLY the field symbolication nulls — ``_stack_text`` shows the model frames
        rendered ``#7 None :None`` — and the coercion above only covered the ``str``
        fields, so a null ``line`` still dropped the whole brief. 177 null lines across 89
        prod dossiers, the single biggest cause of the 127 lost crash briefs. Placeholder
        strings are folded in too; anything else still fails, so real drift is not hidden."""
        return 0 if v in (None, "", "None", "unknown", "?") else v


class CrashBrief(BaseModel):
    uuid: str
    signature: str = ""
    failure_class: FailureClass = FailureClass.other
    faulting_address: str | None = None
    moz_crash_reason: str | None = None
    reason: str | None = None
    crashing_thread: int = 0
    frames: list[CrashFrame] = Field(default_factory=list)
    phc_kind: str | None = None
    phc_alloc_stack: bool | None = None
    phc_free_stack: bool | None = None
    async_shutdown_timeout: str | None = None


class Candidate(BaseModel):
    node: str
    bug: int | None = None
    author: str = ""
    channel: str = ""
    pushdate: datetime | None = None
    # The git counterpart of ``node`` (Firefox is in both forges since the hg->git migration),
    # resolved once in the worker and stored so the bug comment can link the changeset on
    # GitHub without a page render paying for hg's 8-13s json-rev lookup. "" = not resolved
    # (old dossiers, or hg had no counterpart) -> the comment simply omits the gh link.
    git_commit: str = ""
    # The candidate author's email, resolved by the ORCHESTRATOR from hg's ``user`` field and
    # STRIPPED from the model's handoff — this is who the automatic filer sends a needinfo to,
    # so a model that could set it could point a ping at anyone. "" = unresolved, and the
    # filed bug then simply carries no needinfo.
    author_email: str = ""
    # Phabricator ID from the hg changeset's ``Differential Revision`` line.
    phab_revision: str = ""
    # MODEL-SUPPLIED and ambiguous: the handoff shape no longer asks for it, but old dossiers
    # carry it and the model may still volunteer one. Two different predicates have been written
    # here — "this changeset IS a backout commit" (what the seed means, from
    # ``pushlog.is_backed_out(desc)``) and "this changeset WAS backed out" (what the agent's
    # ``changeset`` tool prints as "BACKED OUT BY"). Never gate on it; use ``backedout_by``.
    backedout: bool = False
    # The sha that backed this candidate out, resolved by the ORCHESTRATOR against hg
    # (``sigage.backedout_by_for_node``) and stripped from the model's handoff so it cannot be
    # injected. "" = not backed out, or never resolved (offline / lookup failed) — the gate
    # only ever fires on a non-empty value, so unknown timing never suppresses a verdict.
    backedout_by: str = ""
    # The MIRROR predicate, and the one that actually bit us: does this changeset's own hg
    # description say it IS ITSELF a backout/revert (``pushlog.is_backed_out``)? Also
    # ORCHESTRATOR-authored and stripped from the handoff — ``backedout`` above is the model's
    # unreliable guess at the same thing, and the two must not be confusable.
    is_backout: bool = False
    # When ``is_backout``: the changeset it backs out, IF that changeset landed in the SAME
    # push (``sigage.same_push_backout_target``). Non-empty means the tree's content never
    # differed, so the candidate provably changed nothing -> the verdict is suppressed.
    # "" = no same-push target, or we could not find out (never suppress on unknown).
    backout_of_same_push: str = ""
    seed_score: int | None = None
    changed_functions: list[str] = Field(default_factory=list)


class CallEdge(Cited):
    caller_symbol: str
    callee_symbol: str
    # The searchfox query the edge came from. Kept a free-form str, not a strict
    # Literal["calls-from","calls-to","calls-between","define"]: the model routinely
    # annotates it (e.g. "calls-from (virtual)") and a narrow Literal then discards
    # the WHOLE dossier via parse_and_validate -> a false abstain on an otherwise good
    # run. Descriptive only (citations are the grounding gate), so a str is safe.
    via: str = ""


class CallPath(BaseModel):
    edges: list[CallEdge] = Field(default_factory=list)
    from_stackpos: int | None = None
    to_symbol: str = ""


class DiffHunk(Cited):
    node: str
    filename: str
    header: str = ""
    # Supplementary changed-line detail. Kept an untyped list, NOT
    # list[DiffLineCitation]: the model often emits bare strings (e.g. the raw diff
    # text) here, and a strict item type made parse_and_validate discard the WHOLE
    # dossier -> a false abstain (same failure mode as `via`/`operation`). Grounding
    # is enforced by the Cited `citations` requirement; well-formed diff_line dicts
    # here are still picked up by the code view, bare strings are ignored.
    lines: list = Field(default_factory=list)


class DataFlowHypothesis(Cited):
    summary: str
    object_name: str = ""
    # Free-form mechanism label (e.g. free / mutate / null_deref / uaf / oob /
    # double_free / uninitialized / other). Kept a plain str, not a strict enum:
    # it is descriptive, not grounding-critical (citations are the anti-hallucination
    # gate), and a narrow Literal caused false-abstains on real model output.
    operation: str = "other"
    crash_site: StackFrameCitation | None = None


class SkepticResult(BaseModel):
    # Preserve failures with missing claim refs or malformed citation entries:
    # per-item salvage would otherwise drop them before the veto runs.
    status: SkepticStatus
    claim_ref: str = ""
    note: str = ""
    citations: list = Field(default_factory=list)
    # Prompts reserve this for ruled-out alternatives; empty for the verdict's own claims.
    node: str = ""

    @field_validator("node", mode="before")
    @classmethod
    def _node_str(cls, v):
        return "" if v is None else str(v)


class Claim(Cited):
    """A cited free-text claim (the ``mechanism``/``consistency`` of a verdict)."""

    statement: str = ""


class AreaExpert(BaseModel):
    """A developer who recently worked in the crashing area — someone to ASK, not
    necessarily the cause. Computed deterministically OUTSIDE the LLM (from local
    ``Node.hgauthor``), so it is NOT a ``Cited`` claim and rides the dossier for any
    verdict (including abstain). ``reason`` explains why they were surfaced."""

    name: str = ""
    email: str = ""
    nick: str = ""
    node: str = ""            # the changeset that placed them in the area
    bug: int | None = None
    reason: str = ""


class SecondOpinion(BaseModel):
    """A blind second reviewer's INDEPENDENT conclusion (#SO).

    ``agent.second_opinion.run_second_opinion`` gives a fresh agent the crash and, in
    verify mode, the candidate changeset, without the first pipeline's reasoning.
    ``orchestrator._fold_second_opinion`` adds the result to the dossier rather than
    parsing it from a claim block, so it is not a ``Cited`` model; it rides
    the dossier JSONB payload and is additive + backward compatible (older dossiers omit it
    and validate to ``None``). ``mode`` is ``"verify"`` when a candidate was given (then
    ``corroborates`` is the boost/refute signal) and ``"mechanism"`` otherwise (an
    independent mechanism for a candidate-less lead; ``corroborates`` stays ``None``)."""

    mode: str = ""                    # "verify" (had a candidate) | "mechanism" (no candidate)
    corroborates: bool | None = None  # verify: does the candidate plausibly cause the crash?
    confidence: str = "low"           # the agent's confidence in ITS OWN conclusion
    mechanism: str = ""               # its independent mechanism / reasoning (concise)
    refutation: str = ""              # verify: the concrete reason the candidate can't be it
    # This pass's own API cost, set programmatically (NOT from the agent's JSON) so the
    # validation run can measure the SO's price separately from the primary triage cost.
    cost_usd: float | None = None


# Drop oversized sections rather than truncate code fences.
_MAX_FIXES = 3
_MAX_SECTION_CHARS = 2000


class Verdict(BaseModel):
    decision: Decision
    confidence: Confidence = Confidence.low
    # Phase-2 calibration: the empirical, calibrated probability this reported verdict is
    # WORTH INVESTIGATING (i.e. a lead a human should pick up), read off the fitted
    # rung -> P table (``eval.calibrate``) by ``orchestrator.apply_deterministic_gates`` AFTER
    # all gates settle the FINAL confidence rung. ``None`` when no calibration table is
    # configured (the pre-calibration default) or on an abstain — so the raw ``confidence``
    # rung stays the only signal until a table is fit + wired. Additive + backward compatible:
    # older persisted dossiers omit it and validate to ``None``; it rides the dossier JSONB
    # payload, so surfacing it needs no DB migration.
    p_worth_investigating: float | None = None
    needinfo_draft: str | None = None
    abstain_reason: str | None = None
    # WHICH KIND of abstain, so the 55-a-day of them stop being one undifferentiated bucket.
    # ``None`` = the model did not say, which is distinct from ``other`` and from ``noise``;
    # see ``AbstainKind``. Optional on every decision and never validated against one -- a
    # field the model may omit must not be able to destroy a verdict. Additive and backward
    # compatible: older persisted dossiers omit it and read back as ``None``, and it rides the
    # dossier JSONB, so counting it needs no migration.
    abstain_kind: AbstainKind | None = None
    # Unknown values are treated as unstated.
    state_origin: StateOrigin | None = None
    mechanism: Claim | None = None
    consistency: Claim | None = None
    # WHAT FAILS AND WHERE, AS A BUG SUMMARY. The title a bug filed on a BUCKET-HOLDER signature
    # gets: a signature an open ``[meta]`` tracker already carries bundles every cause under
    # one main-thread wait, so the bug we file there must be named for its cause, not for the
    # signature (:jstutte, bugs 2073349 c1 and 2069191 c5, 2026-09-18). For a shutdown hang the
    # asked-for shape is ``<work> blocks <pool> shutdown inside <call>``. Optional and
    # descriptive: an ordinary crash bug is still titled ``Crash in [@ sig]``, and when the model
    # leaves it empty the filer derives one (``report_bug.bucket_title``). Normalised, never
    # validated -- a field the model may omit must not be able to destroy a verdict.
    title: str = ""
    # The Bugzilla pair the analysis names; the filer uses it only to replace General.
    product: str = ""
    component: str = ""
    component_reason: str = ""
    # Optional sections for the filed bug.
    fixes: list[str] = Field(default_factory=list)
    confirm: str = ""
    without_check: str = ""

    @field_validator("title", mode="before")
    @classmethod
    def _one_line_title(cls, v):
        text = " ".join(str(v or "").split())
        return text[:200]

    @field_validator("product", "component", "component_reason", mode="before")
    @classmethod
    def _one_line_component(cls, v):
        return " ".join(str(v or "").split())[:300]

    @field_validator("state_origin", mode="before")
    @classmethod
    def _known_state_origin(cls, v):
        s = str(getattr(v, "value", v) or "").strip().lower().replace("-", "_").replace(" ", "_")
        return s if s in StateOrigin._value2member_map_ else None

    @field_validator("fixes", mode="before")
    @classmethod
    def _fix_items(cls, v):
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, (list, tuple)):
            return []
        return [text for item in v if (text := cls._section_text(item))][:_MAX_FIXES]

    @field_validator("confirm", "without_check", mode="before")
    @classmethod
    def _section_text(cls, v):
        text = str(v or "").strip()
        return text if len(text) <= _MAX_SECTION_CHARS else ""

    @model_validator(mode="after")
    def _consistency_rule(self):
        if self.decision == Decision.strong_evidence:
            floor = config.get_abstain_below_confidence()
            if CONFIDENCE_SCORE[self.confidence] < floor:
                raise ValueError(
                    "strong-evidence requires confidence at/above the "
                    f"configured floor ({floor})"
                )
            if self.mechanism is None or not self.mechanism.citations:
                raise ValueError("strong-evidence requires a cited mechanism claim")
            if self.consistency is None or not self.consistency.citations:
                raise ValueError("strong-evidence requires a cited consistency claim")
        elif self.decision == Decision.lead:
            # A lead's confidence is a WORTH-INVESTIGATING estimate (how likely this is a
            # real clue worth a human's time), NOT a claim of proof — so the model MAY
            # self-assert up to `probable` (0.70) for a coherent, cited, well-linked lead
            # (e.g. a mechanism hypothesis + a domain/enablement link). Only `high` (0.85)
            # stays reserved for a fully VERIFIED chain, i.e. `strong-evidence`; NO lead
            # reaches `high` (``_apply_corroboration_gate`` raises a corroborated lead only to
            # `probable`, not `high`), so a lead's `high` is clamped one notch to `probable`.
            # The noise guard is NOT this clamp: it is the abstain decision + the
            # (noise-focused) skeptic — a skeptic `fail` demotes a lead to abstain (unless
            # its ground is a configure-switch claim: ``_skeptic_veto`` (1c)), and an
            # anchorless lead is demoted too — which is what protects against sending
            # people after noise.
            if self.confidence == Confidence.high:
                self.confidence = Confidence.probable
        elif self.decision == Decision.actionable:
            # The actionable bug publishes the cited mechanism; consistency stays in the
            # dossier. Clamp ``high`` because no deterministic corroborator applies, and ignore
            # a stray descriptive ``abstain_reason`` rather than rejecting the verdict.
            if self.mechanism is None or not self.mechanism.citations:
                raise ValueError("actionable requires a cited mechanism claim")
            if self.confidence == Confidence.high:
                self.confidence = Confidence.probable
            self.abstain_reason = None
        elif self.decision == Decision.abstain:
            if not self.abstain_reason:
                raise ValueError("abstain requires an abstain_reason")
            if self.needinfo_draft:
                raise ValueError("abstain must not carry a needinfo_draft")
        return self


def kept_analysis(verdict):
    """Fields to retain when rebuilding a verdict with the same analysis."""
    if verdict is None:
        return {}
    return {"mechanism": verdict.mechanism, "consistency": verdict.consistency,
            "fixes": list(verdict.fixes), "confirm": verdict.confirm,
            "without_check": verdict.without_check, "state_origin": verdict.state_origin,
            "product": verdict.product, "component": verdict.component,
            "component_reason": verdict.component_reason}


class Dossier(BaseModel):
    schema_version: int = Field(default_factory=config.get_agent_schema_version)
    crash: CrashBrief | None = None
    candidate: Candidate | None = None
    call_path: CallPath | None = None
    hunks: list[DiffHunk] = Field(default_factory=list)
    data_flow: DataFlowHypothesis | None = None
    skeptic: list[SkepticResult] = Field(default_factory=list)
    area_experts: list[AreaExpert] = Field(default_factory=list)
    # Deterministic corroboration flags computed OUTSIDE the LLM (in ``orchestrator``)
    # from the crash + dossier — e.g. ``{"fault_address_offset_match": true,
    # "fault_offset": 8, "fault_field": "mLength", "fault_type": "...nsTStringRepr"}``.
    # Drives the corroboration gate (lead -> probable) and the UI chips. Not a Cited
    # claim; rides any verdict. Empty on older dossiers (backward compatible).
    corroborations: dict = Field(default_factory=dict)
    verdict: Verdict | None = None
    # The RAW, pre-gate verdict, snapshotted by ``orchestrator.apply_deterministic_gates``
    # BEFORE any deterministic gate runs. Without it the gates' NET effect is unauditable
    # after the fact: a second-opinion clamp to ``medium`` looks identical to a no-op on a
    # lead that was already ``medium``, so "how often does the SO actually MOVE a verdict?"
    # cannot be answered from persisted data. Computed outside the LLM (stripped at the parse
    # boundary like ``corroborations``/``second_opinion``); additive + backward compatible.
    raw_verdict: Verdict | None = None
    # Blind second-opinion re-analysis (#SO), attached programmatically by
    # ``orchestrator._fold_second_opinion`` for a REPORTED lead when the pass is enabled.
    # Additive + backward compatible: older persisted dossiers omit it and validate to
    # ``None``; it rides the dossier JSONB payload, so surfacing it needs no DB migration.
    second_opinion: SecondOpinion | None = None
    # WHY ``second_opinion`` is (or isn't) set — the SO is best-effort, so without this a
    # prod-only break is INVISIBLE: a failed run and an ineligible verdict both leave
    # ``second_opinion`` null and cannot be told apart. One of ``ok`` / ``failed`` /
    # ``skipped_disabled`` / ``skipped_no_verdict`` / ``skipped_abstain`` /
    # ``skipped_backedout`` / ``skipped_backout_netzero`` / ``skipped_below_threshold``, or
    # ``None`` when the gate never ran
    # (the offline eval runner, and every dossier written before this field existed).
    second_opinion_status: str | None = None
    created: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def _has_lead_anchor(self) -> bool:
        """True when something *cited* still points a human at an area — a candidate
        changeset, a cited diff hunk, or a cited call-path edge. Enough to hand over a
        lead even when the mechanism isn't verified end to end."""
        if self.candidate is not None and self.candidate.node:
            return True
        if any(h.citations for h in self.hunks):
            return True
        if self.call_path and any(e.citations for e in self.call_path.edges):
            return True
        return False

    def _soft_lead_draft(self) -> str | None:
        """A soft, non-accusatory needinfo draft for a DOWNGRADED lead that does NOT
        assert the (skeptic-refuted) mechanism — it names the candidate and asks for
        help. Returns None when there is no candidate to name (the panel then shows the
        lead without a pre-written draft)."""
        c = self.candidate
        if c is None or not c.node:
            return None
        bug = " (bug {})".format(c.bug) if c.bug else ""
        return (
            "A skeptic review could not confirm the mechanism, but changeset {}{} looks "
            "like a plausible lead for this crash. Could you help figure out whether it "
            "is related — or point us to who could? This is not an accusation.".format(
                c.node, bug
            )
        )

    @model_validator(mode="after")
    def _actionable_needs_an_origin(self):
        """An ``actionable`` verdict routes its bug off ``candidate`` -- the ORIGIN of the failing
        code by blame gives the owner to ask and the product::component. Without one there is a
        mechanism and nobody to hand it to, which is exactly ``pre_existing``: "you DID find the
        mechanism and it is old". A soft rewrite, never an error, so the cited evidence stays on
        the page. Runs BEFORE ``_skeptic_veto`` (definition order), which then sees an abstain."""
        v = self.verdict
        if v is None or v.decision != Decision.actionable:
            return self
        if self.candidate is not None and self.candidate.node:
            return self
        self.verdict = Verdict(
            decision=Decision.abstain,
            confidence=Confidence.low,
            abstain_reason="mechanism established, but no origin changeset was named for the "
                           "failing code, so there is nobody to route it to",
            abstain_kind=AbstainKind.pre_existing,
            **kept_analysis(v),
        )
        return self

    @model_validator(mode="after")
    def _skeptic_veto(self, info: ValidationInfo):
        """Skeptic ladder + lead-anchor gate (on Dossier, so it can see the skeptic
        results alongside candidate/hunks/call_path). Mutates in place and NEVER raises
        — a raising validator would fall through ``parse_and_validate``'s salvage
        rebuild to a bare abstain and discard salvaged evidence.

        (1) A skeptic ``fail`` on STRONG-EVIDENCE refutes the *mechanism*, but a cited
        candidate/hunk/edge may still be a useful LEAD — so a ``fail`` DOWNGRADES
        strong-evidence to ``lead`` when such an anchor stands (dropping the now-stale
        assertive draft for a SOFT one that doesn't restate the refuted mechanism), and
        only collapses to ``abstain`` when nothing cited remains. ``unverifiable`` is
        advisory (a searchfox hole), not a ``fail``.

        (1b) A skeptic ``fail`` on a MODEL-emitted LEAD demotes it to ABSTAIN. Under the
        worth-investigating pivot the skeptic is the NOISE guardrail: ``fail`` means the
        claim is contradicted or the candidate is demonstrably unrelated (noise), NOT merely
        unproven (that is ``unverifiable``, which KEEPS the lead). We do not push a lead the
        skeptic flagged as noise — this is the teeth the reoriented skeptic needs on leads.

        (1c) A ``fail`` whose STATED GROUND is a configure-switch compile-flag claim does
        NOT bind on a lead — it is treated exactly like ``unverifiable`` — unless the
        deterministic gate agrees (``corroborations['compiled_out_suppressed']``). The
        invariant this buys: such a ``fail`` costs a verdict its STRONG-EVIDENCE status
        (rule 1 is untouched) but never its existence. Rationale, the replay panel and the
        GTK-on-Windows counter-example it must not eat: ``compiled_out.is_build_flag_ground``
        — in short, that ``fail`` is the one place where the cheapest model tier walks the
        longest multi-hop chain (symbol -> ``#ifdef`` -> ``set_define`` -> ``option``) for
        the harshest consequence we have, and an abstain reaches no scoreboard, so a wrong
        one is invisible. Note the ordering: ``_apply_compiled_out_gate`` runs much LATER
        (in ``apply_deterministic_gates``), so live the corroboration is never set by the
        time this runs and it always unbinds — the gate then does the suppressing itself,
        deterministically. The clause earns its keep on a RE-VALIDATED stored payload,
        where the flag IS present and must not be undone.

        (1e) Alternative checks bypass (1)-(1d); their claim refs are recorded in
        ``skeptic_alternatives_unbound``. See ``is_alternative_check``.

        (2) ANY surviving lead must carry a cited anchor; an anchorless lead is demoted to
        abstain (nothing to hand a human)."""
        # Local: this module's contract is stdlib + pydantic + config/logger, and
        # ``compiled_out`` lazily imports hgedge/searchfox. Cheap after the first call.
        from crashclouseau import compiled_out

        v = self.verdict
        if v is None:
            return self
        # Result construction and DB reload re-run this validator without context.
        # Retain the relevant seed entries in corroborations for those calls.
        # parse_and_validate strips model-supplied corroborations.
        candidate_bugs = ((info.context or {}).get("candidate_bugs")
                          or (self.corroborations or {}).get("skeptic_same_bug_nodes") or {})
        # Split the fails by what they REST ON, not by what they conclude (1c). Per RESULT,
        # because the skeptic emits one per claim: a genuine contradiction sitting in its
        # own entry must keep its teeth even when another entry cites a configure switch.
        gate_agrees = bool((self.corroborations or {}).get("compiled_out_suppressed"))
        failed, binding, unbound, presence, alternatives = [], [], [], [], []
        for s in self.skeptic:
            if s.status != SkepticStatus.failed:
                continue
            if is_alternative_check(s, self.candidate, candidate_bugs,
                                    actionable=v.decision == Decision.actionable):
                # (1e) Exclude alternatives from both downgrade and abstain rules.
                alternatives.append(s.claim_ref)
                continue
            failed.append(s.claim_ref)
            if not gate_agrees and compiled_out.is_build_flag_ground(s.note, s.citations):
                unbound.append(s.claim_ref)
            elif is_presence_ground(s.note):
                # (1d) "The candidate is already in this build" is the precondition for
                # causation, not a refutation of it. See ``is_presence_ground``.
                presence.append(s.claim_ref)
            else:
                binding.append(s.claim_ref)
        if alternatives:
            self.corroborations = {
                **(self.corroborations or {}),
                "skeptic_alternatives_unbound": alternatives,
            }
        same_bug = _same_bug_nodes(self.candidate, candidate_bugs)
        if same_bug and any(s.status == SkepticStatus.failed for s in self.skeptic):
            self.corroborations = {
                **(self.corroborations or {}),
                "skeptic_same_bug_nodes": same_bug,
            }
        # (1) Skeptic ladder on a strong-evidence verdict.
        if v.decision == Decision.strong_evidence and failed:
            detail = "skeptic refuted the mechanism (failed: {})".format(
                ", ".join(failed) or "?"
            )
            if self._has_lead_anchor():
                self.verdict = Verdict(
                    decision=Decision.lead,
                    confidence=Confidence.medium,
                    needinfo_draft=self._soft_lead_draft(),
                    **kept_analysis(v),
                )
            else:
                self.verdict = Verdict(
                    decision=Decision.abstain,
                    confidence=Confidence.low,
                    abstain_reason=detail + "; no cited candidate/hunk/edge remains",
                    abstain_kind=AbstainKind.noise,
                )
        # (1b) A skeptic fail on a model-emitted lead = noise -> abstain (guardrail teeth).
        # The same teeth on ``actionable``: there the claim under test is the mechanism, and
        # a contradicted mechanism is nothing to file (the skeptic prompt says which claim
        # that verdict puts under test, so a window or timing objection is not a ``fail``).
        elif v.decision in (Decision.lead, Decision.actionable) and binding:
            self.verdict = Verdict(
                decision=Decision.abstain,
                confidence=Confidence.low,
                abstain_reason="skeptic flagged this {} as noise / unrelated "
                               "(failed: {})".format(v.decision.value, ", ".join(binding) or "?"),
                abstain_kind=AbstainKind.noise,
            )
        # (1c) The only fails left rest on a configure-switch claim, which the deterministic
        # compiled-out gate decides. Keep the lead and RECORD it, so a rule whose whole
        # failure mode is a false abstain is countable instead of invisible.
        elif v.decision in (Decision.lead, Decision.actionable) and (unbound or presence):
            if unbound:
                self.corroborations = {
                    **(self.corroborations or {}),
                    "skeptic_build_flag_unbound": unbound,
                }
                logger.info("schema: skeptic fail(s) %s rest on a configure-switch claim, not on "
                            "this crash's own facts; lead kept (the compiled-out gate decides that)",
                            ", ".join(unbound) or "?")
            if presence:
                # (1d) Its own flag, so the two unbindings stay countable apart.
                self.corroborations = {
                    **(self.corroborations or {}),
                    "skeptic_presence_unbound": presence,
                }
                logger.info("schema: skeptic fail(s) %s rest on the candidate being already "
                            "present in the crashing build, which is not a refutation; lead kept",
                            ", ".join(presence) or "?")
        # (2) A lead (from the ladder OR emitted directly) needs a cited anchor.
        if self.verdict.decision == Decision.lead and not self._has_lead_anchor():
            self.verdict = Verdict(
                decision=Decision.abstain,
                confidence=Confidence.low,
                abstain_reason="lead has no cited candidate/hunk/edge anchor; "
                               "nothing to act on",
                abstain_kind=AbstainKind.noise,
            )
        return self


# Per-role fragment models validated from a role's parsed trailing-```json block.
_ROLE_FRAGMENTS: dict[str, type[BaseModel]] = {
    "crash-interpreter": CrashBrief,
    "call-graph-explorer": CallPath,
    "data-flow-tracer": DataFlowHypothesis,
}
# Roles whose trailing block is a LIST, validated per item: patch-scout emits one hunk
# object per candidate; skeptic emits one verification object per claim it re-checked
# (matching Dossier.skeptic, which is list[SkepticResult]).
_DIFF_HUNK_LIST = TypeAdapter(list[DiffHunk])
_SKEPTIC_LIST = TypeAdapter(list[SkepticResult])


# --------------------------------------------------------------------------- #
# Parse / validate helpers (the SDK-path anti-hallucination boundary)
# --------------------------------------------------------------------------- #
# Same shape as bugbug's frontend_triage._JSON_BLOCK / parse_plan: last block wins.
_JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def _extract_last_json_block(text: str | None):
    """Parse the last fenced JSON object, allowing raw control characters in strings.
    Return None for a missing block or JSON syntax error."""
    if not text:
        return None
    matches = _JSON_BLOCK.findall(text)
    if not matches:
        return None
    try:
        data = json.loads(matches[-1], strict=False)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


# The skeptic's "already present in the build" refutation. The two lists are deliberately
# short and literal; see ``is_presence_ground``.
_PRESENCE_RE = re.compile(
    r"already (?:present|in|ships|shipped|shipping|contained|contains|included|includes|applied|"
    r"landed|part of)\b"
    r"|(?:is|was|are|be) (?:already )?(?:present|included|contained|shipping|shipped) in (?:this|the|that)\b"
    r"|(?:this|the|that) (?:exact |same |very )?(?:crash(?:ing)? )?build (?:already )?"
    r"(?:contains|includes|ships|has|carries|is running)\b"
    r"|cannot be blamed for causing|can't be blamed for causing|could not have caused this"
    r"|argues the opposite direction|so the fix cannot|the fix is (?:already )?(?:in|present)",
    re.IGNORECASE,
)
_ABSENCE_RE = re.compile(
    r"\bnot (?:present|in|included|part of|contained|shipped|shipping|yet)\b|\babsent\b"
    r"|\blanded after\b|\bafter (?:this|the) build\b|\bpost-?dates?\b|\bnewer than\b"
    r"|\bmissing from\b|\bnever (?:shipped|landed|reached)\b|\bbacked out\b|\bbackout\b"
    r"|\b(?:isn't|is not|wasn't|was not|aren't|are not) in (?:this|the|that)\b|\bpredates?\b",
    re.IGNORECASE,
)


def is_presence_ground(note) -> bool:
    """Does this skeptic ``fail`` rest on "the candidate is ALREADY IN the crashing build"?

    A question about the claim's GROUND, like ``compiled_out.is_build_flag_ground``, and for
    the same reason: that ground is not a refutation. Being in the build is the precondition
    for a changeset to have caused the crash; the build-timing refutation is the OPPOSITE fact,
    a candidate ABSENT from the build (landed after it, backed out before it). Crash 0027161c
    (2026-09-06, release 155.0.1): the principal found bug 2066155 in the dot-release window
    and the skeptic failed "consistency (build-timing)" with "the 512KB cap is ALREADY present
    in this exact crash build, so the WAL-cap fix cannot be blamed for causing THIS instance --
    it argues the opposite direction". 155.0.1 ran at ~5x 155.0's rate and that patch was the
    only cookie change between the two; the veto turned a correct lead into a noise abstain.

    Conservative on purpose: the note must SAY presence, and must not also say absence -- a
    note that says "not in this build" or "landed after" is a real timing refutation and keeps
    its teeth. Text-matching a model's prose is a weak instrument; its only job is to stop this
    one inversion from binding, and the count it produces (``skeptic_presence_unbound``) is how
    it gets audited."""
    text = str(note or "")
    if not text or _ABSENCE_RE.search(text):
        return False
    return bool(_PRESENCE_RE.search(text))


# Free-text hash heuristic: 12 or 40 hex digits, including a letter.
# Strip 0x addresses and hyphenated UUIDs first; numeric build IDs cannot match.
_CHANGESET_HASH_RE = re.compile(
    r"(?<![0-9a-f])(?=[0-9]*[a-f])(?:[0-9a-f]{40}|[0-9a-f]{12})(?![0-9a-f])")
_NOT_A_CHANGESET_RE = re.compile(
    r"0x[0-9a-f]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Explicit-node heuristic: 7-40 hex digits, including a letter.
_NODE_RE = re.compile(r"(?=[0-9]*[a-f])[0-9a-f]{7,40}")
_ALTERNATIVE_REF_RE = re.compile(r"seed|window[ _-]?candidates?|alternative|\balt[_-]")


def _changesets(text):
    return _CHANGESET_HASH_RE.findall(_NOT_A_CHANGESET_RE.sub(" ", text))


def _same_changeset(a, b):
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


def _bug_of(node, candidate_bugs):
    return next((str(b) for n, b in candidate_bugs.items()
                 if b and _same_changeset(str(n).lower(), node)), "")


def _same_bug_nodes(candidate, candidate_bugs):
    """Keep seed entries for the candidate's bug for later validation."""
    node = str(getattr(candidate, "node", "") or "").strip().lower()
    if not node or not candidate_bugs:
        return {}
    bug = str(getattr(candidate, "bug", "") or "") or _bug_of(node, candidate_bugs)
    return {n: b for n, b in candidate_bugs.items() if bug and str(b) == bug}


def is_alternative_check(result, candidate, candidate_bugs=None, *, actionable=False) -> bool:
    """Identify a skeptic check of a changeset other than the candidate.

    Accept a Candidate or node string; return False without a candidate node.
    For actionable verdicts, a valid explicit node overrides claim_ref and note.
    Otherwise, prefer node, then claim_ref hashes, then note hashes under a
    seed/window/alternative claim_ref. Mentions of the candidate's hg/git hash
    prevent exemption. Its bug number also blocks exemption unless every recognized
    hash maps to that bug in candidate_bugs."""
    candidate_bugs = candidate_bugs or {}
    if isinstance(candidate, str) or candidate is None:
        ids, bug = [str(candidate or "").strip().lower()], ""
    else:
        ids = [str(candidate.node or "").strip().lower(),
               str(candidate.git_commit or "").strip().lower()]
        bug = str(candidate.bug or "")
    if not ids[0]:
        return False
    bug = bug or _bug_of(ids[0], candidate_bugs)
    ids = [i for i in ids if i]
    node = str(getattr(result, "node", "") or "").strip().lower()
    if actionable and _NODE_RE.fullmatch(node):
        return not any(_same_changeset(node, i) for i in ids)

    ref = str(result.claim_ref or "").lower()
    note = str(result.note or "").lower()
    text = ref + " " + note
    if any(i[:7] in text for i in ids):
        return False

    if _NODE_RE.fullmatch(node):
        hashes = [node]
    elif _changesets(ref):
        hashes = _changesets(ref)
    elif _ALTERNATIVE_REF_RE.search(ref):
        hashes = _changesets(note)
    else:
        return False
    if not hashes or any(_same_changeset(h, i) for h in hashes for i in ids):
        return False
    if bug and re.search(r"(?<!\d){}(?!\d)".format(bug), text):
        # The same-bug exception requires checking hashes in all three fields.
        named = set(hashes) | set(_changesets(ref)) | set(_changesets(note))
        return all(_bug_of(h, candidate_bugs) == bug for h in named)
    return True


def handoff_parse_failure(text: str | None) -> str | None:
    """WHY ``_extract_last_json_block`` returns None for *text*, in one line a model can act
    on -- or None when the last block parses. The extractor itself stays silent (it runs on
    every result, valid or not); this is for the two callers that care about the reason: the
    repair turn in ``triage.run_crash_triage`` and the forensics at the ``MissingHandoffError``
    raise. Until 2026-09-06 that reason was recorded nowhere: the extractor swallowed the
    ``JSONDecodeError``, the log kept the first 2000 chars of the final text (prose), and the
    stored ``result`` elided the middle -- which is exactly where the fence and the syntax
    error were for run 8bc83111 (a complete, considered hardware abstain, lost to one bad
    character somewhere in 3668 chars nobody kept)."""
    if not text:
        return "the final message was empty"
    matches = _JSON_BLOCK.findall(text)
    if not matches:
        if "```json" in text:
            return ("a ```json fence was opened but no complete ```json { ... } ``` object "
                    "block was found (unclosed fence, or the block is not a JSON object)")
        return "no fenced ```json { ... } ``` block in the final message"
    # A matched block is `{...}` by construction, so valid JSON here is always an object.
    block = matches[-1]
    try:
        json.loads(block, strict=False)
    except json.JSONDecodeError as exc:
        lo, hi = max(0, exc.pos - 80), min(len(block), exc.pos + 40)
        return "JSON syntax error in the handoff block: {} (line {} column {}); near: {!r}".format(
            exc.msg, exc.lineno, exc.colno, block[lo:hi])
    return None


# Common LLM spelling variants for the citation discriminator (``kind``) and the diff
# ``side``, keyed lowercased -> canonical enum token. The model routinely writes the
# prose spelling ("stack-frame" with a hyphen; a "removed" diff line) instead of the
# schema token, and a SINGLE such citation inside the verdict's own mechanism/
# consistency claims otherwise makes ``_salvage`` drop the whole (correct, fully-cited)
# verdict and force a FALSE abstain — observed live downgrading a genuine lead
# (`stack-frame`/`removed`), and the `stack-frame` variant has recurred across runs.
# Normalizing these unambiguous variants (incl. case) at the parse boundary keeps the
# anti-hallucination guarantee — we only fix spelling of an EXISTING citation, never
# invent one; an unknown value passes through unchanged and still fails validation.
_KIND_ALIASES = {
    "searchfox": "searchfox", "search-fox": "searchfox", "search_fox": "searchfox",
    "diff_line": "diff_line", "diff-line": "diff_line", "diffline": "diff_line",
    "diff line": "diff_line",
    "stack_frame": "stack_frame", "stack-frame": "stack_frame",
    "stackframe": "stack_frame", "stack frame": "stack_frame",
    "struct_layout": "struct_layout", "struct-layout": "struct_layout",
    "structlayout": "struct_layout", "struct layout": "struct_layout",
    "field_layout": "struct_layout", "field-layout": "struct_layout",
    "fieldlayout": "struct_layout", "field layout": "struct_layout",
    # The source/history tools have no citation kind of their own -> ``ref`` (see
    # ``RefCitation``). Unlike every entry above, these are not misspellings: each is a tag
    # the model INVENTED because the vocabulary had no word for what it had just read.
    # This is exactly the set observed across 1950 prod handoffs — it recovers all 22
    # affected verdicts with none newly lost, so it is complete for observed data, not a
    # guess. It is still a PARTIAL map, and the next invented tag will miss it; mapping any
    # unrecognized kind to ``ref`` would make it total (the "points at something" guard
    # makes that safe), but that is unmeasured, so it is not what ships here.
    "ref": "ref", "changeset": "ref", "source": "ref", "source_raw_file": "ref",
    "source_raw": "ref", "source_read": "ref", "source_pinned": "ref",
    "pinned_source": "ref", "source_line": "ref", "history": "ref",
    "history_changeset": "ref", "history_file_history": "ref",
    # The blame tool's output, cited with the tool's own name. Only the SIDE map knew the
    # word: 87581617-d25a (2026-09-05) cited ``mcp__history__blame`` as ``kind:"blame"`` in
    # the verdict's mechanism and in a hunk, both failed the union tag, and salvage turned
    # a complete analysis of the wgpu bump into a pipeline-error abstain.
    "blame": "ref", "history_blame": "ref", "history-blame": "ref",
    # ...but NOT ``stack``: 5 of the 6 prod ``kind:"stack"`` citations carry the exact
    # ``StackFrameCitation`` field set (uuid/stackpos/filename/function/line/node), so
    # routing them to the catch-all would silently discard function/stackpos/uuid and render
    # an hg link where the page should say "frame #5 … AfterSetAttr". Measured: it recovers
    # the same verdicts either way, so send it to the kind that keeps the information.
    "stack": "stack_frame",
}
_SIDE_ALIASES = {
    "added": "added", "add": "added", "addition": "added",
    "deleted": "deleted", "removed": "deleted", "remove": "deleted",
    "deletion": "deleted", "del": "deleted",
    "context": "context", "unchanged": "context", "ctx": "context",
    "unmodified": "context",
    # A hunk-header / structural diff line: the model labels a ``@@ ... @@`` header (or an
    # otherwise non-line citation) with ``side:"meta"``/"header"/"hunk", none of which is a
    # real added/deleted/context source line. Map to `context` (a valid, non-behavior-
    # asserting pointer, same rationale as blame/history) so ONE such citation in a
    # verdict's mechanism/consistency claim can't force-abstain an otherwise-correct lead
    # via `_salvage` (observed as a false abstain during canary validation).
    "meta": "context", "header": "context", "hunk": "context",
    "hunk_header": "context", "hunk-header": "context",
    # A line the model pulled from the blame/history tools (not a diff) is an EXISTING
    # source line, i.e. `context` in diff terms. The model routinely mislabels its
    # `side` as "history_blame"/"blame"/"history"; left unmapped, one such citation in
    # the verdict's mechanism force-abstains an otherwise-correct lead via salvage
    # (observed live on ab3238a5). Mapping to `context` keeps it a valid, non-behavior-
    # asserting pointer — it can't inflate the refactor-blame false positive.
    "history_blame": "context", "blame": "context", "history": "context",
    "history-blame": "context",
}

# THE SIDE MAP IS TOTAL; the kind map is not, and the difference is deliberate.
#
# ``side`` has a non-behaviour-asserting member, ``context``, and the two blocks above
# already reach for it on exactly this reasoning: a hunk header and a blame line are both
# "an existing line I am pointing at", and mapping them to `context` keeps a valid pointer
# that cannot claim a line was CHANGED. Every remaining unknown has that same shape -- the
# model invents a label for something it read -- so falling through to the raw string only
# buys a `Literal` failure that destroys the whole dossier. Measured over 30 days of prod:
# 14 runs still lose their verdict to salvage, and 5 of them are `diff_line.side` alone,
# each an otherwise complete analysis at a mean $3.00.
#
# This is the ``FailureClass._missing_`` argument applied to the other finite list its own
# docstring names: "``_KIND_ALIASES``/``_SIDE_ALIASES`` have each been extended several
# times and still miss values". A total function stops the next invented label costing a
# run, and `context` is the member that can assert nothing.
#
# ``kind`` gets no such default on purpose. Its weakest member, ``ref``, is a POINTER rather
# than a non-assertion, and ``RefCitation``'s own note says mapping every unrecognized kind
# to it "would make it total ... but that is unmeasured, so it is not what ships here".
_SIDE_FALLBACK = "context"


def _normalize_citations(obj):
    """Rewrite common citation spelling variants (``kind``/``side``) to the canonical
    enum tokens, recursively and in place. Keys strictly on the field names ``kind``
    and ``side``, which in this schema appear ONLY on citations, so no other field is
    touched (``phc_kind`` etc. are left alone). Case-insensitive; canonical values pass
    through unchanged. An unrecognized ``kind`` is left as-is and will legitimately fail
    validation; an unrecognized ``side`` becomes ``context`` -- see ``_SIDE_FALLBACK`` for
    why the two are treated differently. Returns ``obj`` for chaining."""
    if isinstance(obj, dict):
        k = obj.get("kind")
        if isinstance(k, str):
            obj["kind"] = _KIND_ALIASES.get(k.strip().lower(), k)
        s = obj.get("side")
        if isinstance(s, str):
            obj["side"] = _SIDE_ALIASES.get(s.strip().lower(), _SIDE_FALLBACK)
        for v in obj.values():
            _normalize_citations(v)
    elif isinstance(obj, list):
        for v in obj:
            _normalize_citations(v)
    return obj


# --------------------------------------------------------------------------- #
# Validation-failure reporting
# --------------------------------------------------------------------------- #
# ``abstain_reason`` is rendered VERBATIM to a human on crashstack.html. Formatting a raw
# pydantic ``ValidationError`` into it put a wall of ``input_value={...}`` reprs and
# ``errors.pydantic.dev`` links on the page — 118 persisted dossiers still carry one. The
# field paths are the only part a reader (or a future audit) can use, so keep those and send
# the full exception to the log, where it belongs.
_MAX_REPORTED_PATHS = 4
# A pydantic error path line in an ALREADY-PERSISTED reason: unindented, not the header.
_ERR_PATH = re.compile(r"^([A-Za-z_][\w.\[\]]*(?:\.[\w.\[\]]+)*)\s*$", re.MULTILINE)


def _validation_paths(exc: ValidationError) -> list[str]:
    """The dotted field paths pydantic rejected, deduped, in report order."""
    seen: set = set()
    out: list = []
    for err in exc.errors():
        path = ".".join(str(p) for p in err.get("loc", ()))
        if path and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _format_paths(paths: list[str], total: int | None = None) -> str:
    n = total if total is not None else len(paths)
    shown = paths[:_MAX_REPORTED_PATHS]
    more = len(paths) - len(shown)
    detail = ", ".join(shown) + (" (+{} more)".format(more) if more > 0 else "")
    return "{} malformed field{}{}".format(n, "" if n == 1 else "s",
                                           ": " + detail if detail else "")


def humanize_validation_reason(reason: str | None) -> str | None:
    """Turn a validation-failure ``abstain_reason`` into something a human can read.

    Applied at READ time (``bugzilla_apply.build_evidence``) rather than only at write time,
    because the walls of pydantic prose are already persisted on 118 dossiers and re-parsing
    the stored text is the only way to fix those pages without a data migration. Any other
    reason is returned unchanged."""
    if not reason or not reason.startswith("dossier validation failed"):
        return reason
    body = reason.split(":", 1)[1] if ":" in reason else ""
    paths = [m.group(1) for m in _ERR_PATH.finditer(body)
             if m.group(1) not in ("Dossier",) and "." in m.group(1)]
    return (
        "Clouseau finished an analysis but could not read its own output back "
        "({}), so nothing is reported rather than guessed. This is a Clouseau-side "
        "failure, not a finding about the crash.".format(
            _format_paths(paths) if paths else "malformed output"
        )
    )


def validate_dossier(obj: dict, context: dict | None = None) -> Dossier:
    """Strict gate: ``Dossier.model_validate`` — raises ``ValidationError`` on any
    uncited claim or malformed field."""
    return Dossier.model_validate(obj, context=context)


def _abstain(reason: str) -> Dossier:
    return Dossier(verdict=Verdict(decision=Decision.abstain, abstain_reason=reason,
                                   abstain_kind=AbstainKind.pipeline_error))


# The abstain_reason ``parse_and_validate`` uses when there was no readable handoff at
# all. Named (not inlined) because ``triage.build_result`` matches on it to tell that
# apart from a real verdict: the system prompt requires the fenced block on EVERY path
# -- ``abstain`` is a value INSIDE the JSON, with a required ``abstain_reason`` -- so a
# missing/unparseable block is never the model declining, it is the run never reaching a
# conclusion. ``parse_and_validate`` keeps returning an abstain Dossier (its "never
# raises" contract is relied on by the eval runner and the schema tests); the caller
# decides that it is a failure.
NO_HANDOFF_REASON = "no parseable ```json block in the agent result"


# Top-level Dossier sub-objects salvaged independently (singular fields).
_SINGLE_FIELDS: dict[str, type[BaseModel]] = {
    "crash": CrashBrief,
    "candidate": Candidate,
    "data_flow": DataFlowHypothesis,
    "verdict": Verdict,
}
# ...and the Dossier list fields, salvaged per item.
_LIST_FIELDS: dict[str, type[BaseModel]] = {
    "hunks": DiffHunk,
    "skeptic": SkepticResult,
}


def _blames_a_citation(exc: ValidationError) -> bool:
    """Did this claim fail because a CITATION inside it is malformed, rather than because the
    claim carries none? See ``_salvage_verdict`` for why the two are treated differently."""
    return any("citations" in [str(p) for p in (err.get("loc") or ())]
               for err in exc.errors())


def _salvage_verdict(val):
    """``Verdict.model_validate``, except that an unciteable OPTIONAL claim costs the CLAIM
    and not the whole verdict. Returns ``(verdict_or_None, dropped)``.

    THE SALVAGE CONTRACT, ONE LEVEL DEEPER. ``_salvage``'s own docstring already states the
    rule — "nothing uncited SURVIVES ... while a single malformed optional field no longer
    discards the whole (properly-cited) verdict" — and the verdict's own sub-claims were the
    one place it was not applied: ``Verdict`` was validated atomically, so a ``consistency``
    the model could not cite took a correctly-cited ``mechanism`` down with it.

    IT IS THE DOMINANT FAILURE. Of the 45 dossiers prod lost to validation in 30 days, 37
    (82%) name ``verdict.consistency`` and 14 name ``verdict.mechanism``. Eight are the bare
    whole-object failure this fixes; the rest were ``...citations.N.diff_line.side``, which
    ``_SIDE_FALLBACK`` now absorbs. Both live shapes reproduce exactly: a ``consistency`` with
    an empty ``citations`` list ("Claim needs >= 1 citation(s), got 0") and a ``consistency``
    written as a bare string instead of a claim object. In both, ``mechanism`` was properly
    cited and the verdict was a ``lead``, so the run had a real answer and published nothing.
    These are the expensive runs: mean $3.00 against a $1.99 fleet average, with the candidate,
    hunks, call path and skeptic results all surviving salvage.

    ``consistency`` is OPTIONAL for a lead -- only ``_consistency_rule``'s strong-evidence
    branch requires it -- so dropping an uncitable one is the grounding rule being ENFORCED,
    not relaxed: a claim without a citation is exactly what must not survive.

    IT ONLY REPAIRS A CLAIM THE MODEL FAILED TO SUPPORT, NEVER ONE IT PRETENDED TO. An empty
    ``citations`` list, or a claim written as a bare string, is the model admitting it has
    nothing -- drop the claim, keep the verdict. A claim whose CITATION is itself malformed is
    a different animal: ``{"kind": "stack_frame"}`` with every field defaulted would render as
    "frame #0", the crashing frame, out of thin air, which is why ``_must_point_somewhere``
    exists. That is a fact about the RUN rather than about the claim, and it still forces the
    abstain it always did. Both live prod shapes are the first kind; the guards in
    ``tests/test_agent_schema`` pin the second.

    IT DOES NOT TOUCH A STRONG-EVIDENCE VERDICT AT ALL. That branch of ``_consistency_rule``
    is the strictest gate in this file -- claim the strongest thing and fail to cite it and the
    verdict is unusable -- and three tests in ``tests/test_agent_schema`` exist to keep it that
    way, one of them explicitly a control against a vacuous suite. Repairing it would also be
    unmeasurable: prod has emitted **0** strong-evidence verdicts in 2,560 done runs, so the
    path cannot be validated against anything. Both live prod shapes are leads.

    Nothing here can raise a rung, change a decision, add a citation, or turn an abstain into a
    report. The only outcome is: a lead keeps its cited claims and loses its uncited one."""
    try:
        return Verdict.model_validate(val), []
    except ValidationError:
        pass
    if not isinstance(val, dict):
        return None, ["verdict"]
    if val.get("decision") == Decision.strong_evidence.value:
        return None, ["verdict"]
    trimmed, dropped = dict(val), []
    for claim in ("mechanism", "consistency"):
        if trimmed.get(claim) is None:
            continue
        try:
            Claim.model_validate(trimmed[claim])
        except ValidationError as exc:
            if _blames_a_citation(exc):
                continue                      # a citation that points at nothing: not ours
            trimmed.pop(claim)
            dropped.append("verdict.{}".format(claim))
    if not dropped:
        # The verdict failed for something else entirely (a bad rung, a needinfo_draft on an
        # abstain). Not ours to repair -- the caller abstains, as before.
        return None, ["verdict"]
    try:
        return Verdict.model_validate(trimmed), dropped
    except ValidationError:
        return None, ["verdict"]


def _salvage(obj: dict):
    """Best-effort per-field validation: keep the sub-objects (and per-item list
    entries / call-path edges) that validate, drop the ones that don't. Nothing
    uncited SURVIVES — it is dropped, not kept — so the anti-hallucination guarantee
    holds while a single malformed optional field no longer discards the whole
    (properly-cited) verdict. Returns ``(kwargs, dropped)``."""
    kwargs: dict = {}
    dropped: list = []
    if isinstance(obj.get("schema_version"), int):
        kwargs["schema_version"] = obj["schema_version"]

    for name, model in _SINGLE_FIELDS.items():
        val = obj.get(name)
        if val is None:
            continue
        if name == "verdict":
            verdict, lost = _salvage_verdict(val)
            if verdict is not None:
                kwargs[name] = verdict
            dropped.extend(lost)
            continue
        try:
            kwargs[name] = model.model_validate(val)
        except ValidationError:
            dropped.append(name)

    cp = obj.get("call_path")
    if isinstance(cp, dict):
        edges = []
        for i, edge in enumerate(cp.get("edges") or []):
            try:
                edges.append(CallEdge.model_validate(edge))
            except ValidationError:
                dropped.append("call_path.edges[{}]".format(i))
        try:
            kwargs["call_path"] = CallPath(
                edges=edges,
                from_stackpos=cp.get("from_stackpos"),
                to_symbol=cp.get("to_symbol") or "",
            )
        except ValidationError:
            dropped.append("call_path")

    for name, model in _LIST_FIELDS.items():
        items = obj.get(name)
        if not isinstance(items, list):
            continue
        kept = []
        for i, item in enumerate(items):
            try:
                kept.append(model.model_validate(item))
            except ValidationError:
                dropped.append("{}[{}]".format(name, i))
        if kept:
            kwargs[name] = kept

    return kwargs, dropped


def parse_and_validate(result: str | dict, *, candidate_bugs: dict | None = None) -> Dossier:
    """Validate the best-effort handoff #02 parses from ``ResultMessage.result``.
    Never raises into the caller. On a missing/malformed ```json block or invalid
    JSON, returns an abstain Dossier. On a schema-validation failure, SALVAGES: keep
    the sub-objects/verdict that validate, drop the ones that don't — so one bad
    optional field can't discard a properly-cited verdict. A verdict that is absent
    or fails its own grounding rules (uncited strong-evidence, confidence below the
    floor, ...) is forced to abstain, but any salvaged evidence is still attached.
    ``candidate_bugs`` is the seed's node-to-bug map for the skeptic veto."""
    context = {"candidate_bugs": candidate_bugs or {}}
    obj = result if isinstance(result, dict) else _extract_last_json_block(result)
    if obj is None:
        return _abstain(NO_HANDOFF_REASON)
    # Strip the fields that are computed OUTSIDE the LLM — ``corroborations`` (deterministic
    # gate flags set in ``orchestrator``), ``second_opinion`` + ``second_opinion_status`` (set
    # by the blind-SO fold) and ``raw_verdict`` (the pre-gate snapshot) — so the primary model
    # can NEVER populate them from its own handoff JSON. Left in, an injected value would spoof
    # a deterministic corroboration chip, suppress the SO boost via a fake
    # ``downgraded_from_strong``, masquerade as an independent second opinion, forge an "ok"
    # status over a failed pass, or fake a pre-gate verdict to make the gates look like a no-op.
    # The orchestrator overwrites all of them post-parse; this makes the strict path match the
    # salvage path (which never copies them) and preserves the blind-independent guarantee.
    if isinstance(obj, dict):
        obj.pop("corroborations", None)
        obj.pop("second_opinion", None)
        obj.pop("second_opinion_status", None)
        obj.pop("raw_verdict", None)
        # Same rule, one level down: ``candidate.backedout_by`` is resolved against hg by the
        # orchestrator and SUPPRESSES the verdict outright, so a model that emits one could
        # silence its own report (or, left empty, hide a real backout from a gate that only
        # resolves when the field is unset).
        if isinstance(obj.get("candidate"), dict):
            obj["candidate"].pop("backedout_by", None)
            # Same rule for the is-itself-a-backout pair: both suppress or cap the verdict, so
            # a model that could set them could silence its own report — or, by emitting a
            # false ``is_backout``, stop the orchestrator resolving the real one.
            obj["candidate"].pop("is_backout", None)
            obj["candidate"].pop("backout_of_same_push", None)
            # Who the automatic filer needinfos. Resolved from hg by the orchestrator; a
            # model-supplied value would let the handoff aim an unattended Bugzilla ping at
            # an arbitrary address.
            obj["candidate"].pop("author_email", None)
            obj["candidate"].pop("phab_revision", None)
    # Fix unambiguous citation spelling variants BEFORE validating so a "stack-frame"/
    # "removed" citation can't force a false abstain via salvage. Mutates ``obj`` in
    # place, so the ``_salvage`` fallback below sees the normalized citations too.
    _normalize_citations(obj)
    try:
        return validate_dossier(obj, context)
    except ValidationError as exc:
        kwargs, dropped = _salvage(obj)
        if dropped:
            logger.warning("dossier salvage: dropped %s", ", ".join(dropped))
        if "verdict" not in kwargs:
            # verdict absent or failed its own grounding rules -> cannot be trusted;
            # abstain, but keep whatever evidence was salvageable for the panel.
            # The FULL exception goes to the log, not into ``abstain_reason``: that string is
            # rendered verbatim to a human, and a pydantic dump there is unreadable noise.
            logger.warning("dossier validation failed (verdict unusable): %s", exc)
            kwargs["verdict"] = Verdict(
                decision=Decision.abstain,
                abstain_reason="dossier validation failed (verdict unusable): {}".format(
                    _format_paths(_validation_paths(exc))
                ),
                # OUR failure, not a judgement about the crash — and the one that hides best,
                # because the evidence survives salvage and only the verdict is lost.
                abstain_kind=AbstainKind.pipeline_error,
            )
        try:
            return Dossier.model_validate(kwargs, context=context)
        except ValidationError as inner:
            logger.warning("dossier validation failed, nothing salvageable: %s", inner)
            return _abstain("dossier validation failed: {}".format(
                _format_paths(_validation_paths(exc))
            ))


def validate_role_fragment(role: str, obj):
    """Validate one role's parsed sub-block against its fragment model
    (call-graph-explorer->CallPath, patch-scout->list[DiffHunk],
    data-flow-tracer->DataFlowHypothesis, skeptic->list[SkepticResult],
    crash-interpreter->CrashBrief). Raises ``ValidationError`` on an uncited
    claim; the caller (#02) decides whether to abstain."""
    _normalize_citations(obj)  # same citation-spelling fix as the dossier path
    if role == "patch-scout":
        return _DIFF_HUNK_LIST.validate_python(obj)
    if role == "skeptic":
        return _SKEPTIC_LIST.validate_python(obj)
    model = _ROLE_FRAGMENTS.get(role)
    if model is None:
        raise ValueError(f"unknown role fragment: {role!r}")
    return model.model_validate(obj)


def dossier_to_db_json(d: Dossier) -> dict:
    """JSON-serializable dict for the persistence sub-plan's JSONB column
    (mirrors ``CrashTriageResult.model_dump()``)."""
    return d.model_dump(mode="json")


def dossier_from_db_json(d: dict) -> Dossier:
    version = d.get("schema_version")
    current = config.get_agent_schema_version()
    if version is not None and version > current:
        raise ValueError(
            f"dossier schema_version {version} is newer than supported {current}"
        )
    return Dossier.model_validate(d)
