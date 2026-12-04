# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
import hashlib
import re
from libmozdata import socorro
import pytz
import cpp_demangle
from . import config


_DEMANGLE_CACHE = {}


def demangle(name):
    """Best-effort C++ symbol demangle (cpp-demangle, in-process, cached).

    Returns the demangled name, or the input unchanged when it is not a well-formed
    mangled symbol (an already-demangled name, a plain identifier, or an off-by-one
    corrupted symbol id — cpp_demangle raises ValueError, we fall back)."""
    if not name:
        return name
    if name not in _DEMANGLE_CACHE:
        try:
            _DEMANGLE_CACHE[name] = cpp_demangle.demangle(name)
        except Exception:
            _DEMANGLE_CACHE[name] = name
    return _DEMANGLE_CACHE[name]


def get_search_channel(channel):
    """Get the search channel(s) for Socorro queries.

    Two of OUR labels are not Socorro's. ``beta`` is filed as both ``beta`` and ``aurora``
    (Developer Edition, 36-41% of the channel). An ESR LINE label (``esr140``) is one Socorro
    ``release_channel``, ``esr``, shared by every line: the line is a repository/build
    distinction, not a Socorro one, and every query that has to stay within a line is already
    scoped by that line's own build ids (``datacollector``) or filters the versions it gets back
    (``sigage.version_rates``). Channel-wide questions -- how old is this signature ON ESR --
    are asked of the whole family on purpose: a crash that ran on esr140 for a year is not "new
    in esr" when it reaches esr153."""
    if channel == "beta":
        return ["beta", "aurora"]
    if config.channel_family(channel) == "esr":
        return "esr"
    return channel


# ONE LAMBDA, TWO SIGNATURES. Socorro normalises a lambda's frame from what each toolchain
# demangles it to: MSVC's ``<lambda_1>`` collapses to ``<T>`` like any template argument, clang's
# ``$_95`` collapses to ``$``. So ``QuotaManager::Shutdown::<T>::operator()`` (Windows) and
# ``QuotaManager::Shutdown::$::operator()`` (Linux/macOS) are the SAME frame of the SAME
# defect, and every per-signature instrument -- the spike test, the daily rate, the filer's
# dedup, Bugzilla's ``cf_crash_signature`` search -- sees each half alone.
#
# Measured on the 2026-08-14 nightly build-day of exactly that signature: merged, 27 crashes
# against a prior-3-day maximum of 9 fires the 3x spike rule at the threshold; split, the ``<T>``
# half is 19 against 7 (needs 21) and the ``$`` half is 8 against 3 (needs 9). Neither was ever
# selected. The rise was real, a regressor was in the window, and the split alone lost it.
#
# Only a STANDALONE component is a lambda: ``::$::``, ``::<T>::`` or either at the end of a
# frame. ``SpinEventLoopUntil<T>`` is a template on a name and is left alone in both directions.
_LAMBDA_COMPONENT = re.compile(
    r"(?<=::)(?:\$(?:_\d+)?|<lambda(?:_|#)\d+>|\{lambda#\d+\})(?=::|$| \|)"
)
_LAMBDA_T_COMPONENT = re.compile(r"(?<=::)<T>(?=::|$| \|)")
# Constructor spellings: `X<T>::X` and `X<T>::X<T>`.
_TEMPLATED_CTOR = re.compile(r"(?<![\w$])(\w+)<T>::\1(?:<T>)?(?= \||$)")


# R8 outline and enum-unboxing helper names.
_R8_MOVED = re.compile(r"\$\$ExternalSynthetic\w*Outline\d*\.|\$EnumUnboxing\w*\.")
# Strip Java source line numbers from lookup spellings.
_JAVA_LINE = re.compile(r"\.java:\d+\)$")
# Match empty filenames: `(:30)` or `()`.
_NO_FILE = re.compile(r"\((?=:\d+\)$|\)$)")


def is_outline_signature(signature):
    """Check whether a Java signature names an R8 outline or enum-unboxing helper."""
    _exc, sep, top = (signature or "").strip().partition(": at ")
    return bool(sep and _R8_MOVED.search(top))


def outline_signature(signature, frames):
    """Build an internal-frame lookup spelling for an R8 helper signature, or return ``None``.

    Use the first non-helper internal Java frame, retaining the exception prefix."""
    if not is_outline_signature(signature):
        return None
    exc = signature.strip().partition(": at ")[0]
    for f in frames or []:
        original = (f.get("original") or "").strip()
        if f.get("internal") and original.startswith("at ") and not _R8_MOVED.search(original):
            frame = _NO_FILE.sub("(Unknown Source", original[3:].strip())
            return "{}: at {}".format(exc, _JAVA_LINE.sub(".java)", frame))
    return None


def lambda_family(signature):
    """The one spelling every demangling of *signature*'s lambdas shares (the ``<T>`` form).

    Two signatures with the same family are the same frames; group by it before any
    per-signature decision. A signature with no lambda component is its own family."""
    return _LAMBDA_COMPONENT.sub("<T>", signature or "")


def lambda_siblings(signature):
    """Return lambda and templated-constructor spellings, including the input."""
    if not signature:
        return set()
    family = lambda_family(signature)
    siblings = {signature, family, _LAMBDA_T_COMPONENT.sub("$", family)}
    return siblings | {
        _TEMPLATED_CTOR.sub(replacement, s)
        for s in siblings
        for replacement in (r"\1<T>::\1", r"\1<T>::\1<T>")
    }


_FENCE_OPEN = re.compile(r"^(\s*)(`{3,})([^`]*)$")
# Prefer HTML over embedded scripts and Rust over C++-like syntax.
_CODE_LANGUAGES = (
    ("html", re.compile(r"^\s*<(?:!DOCTYPE|html|body|script|video|audio|div|iframe|style)\b",
                        re.I | re.M)),
    ("shell", re.compile(r"^\s*(?:\$ |\./mach |MOZ_LOG=|export |cd )", re.M)),
    ("rust", re.compile(r"\bfn \w+\s*\(|\blet mut\b|#\[(?:test|cfg|derive)|\bimpl\b.*\{|\bunwrap\(\)")),
    ("kotlin", re.compile(r"\bfun \w+\s*\(|\bval \w+\s*[=:]|\boverride fun\b")),
    ("java", re.compile(r"\b(?:public|private) (?:static )?(?:void|class|final)\b")),
    ("cpp", re.compile(r"#include\b|\bnullptr\b|\w::\w|->\w|\bMOZ_[A-Z_]+\(|\bTEST(?:_F)?\(|RefPtr<|"
                       r"\bm[A-Z]\w*\.\w+\(")),
    ("js", re.compile(r"\bfunction\b|=>|\b(?:const|let|var) \w+\s*=|\bawait\b|\bdocument\.|\badd_task\(")),
    ("python", re.compile(r"^\s*(?:def \w+\(|import \w+$|from \w+ import)", re.M)),
)


def code_language(code):
    """Guess a fence language, falling back to ``text``."""
    for lang, pattern in _CODE_LANGUAGES:
        if pattern.search(code or ""):
            return lang
    return "text"


# BMO's Prism bundle has no grammar for these (bug 2087960); Prism's own ones extend `clike`.
# BMO only reads the info string's first word, so the real name can follow it.
_BMO_FALLBACK_LANGUAGES = {"kotlin": "clike", "kt": "clike", "kts": "clike", "java": "clike"}


def _bmo_fence_info(info):
    """Put a grammar BMO has in front of a language it cannot colour."""
    fallback = _BMO_FALLBACK_LANGUAGES.get(info.split()[0].lower())
    return "{} {}".format(fallback, info) if fallback else info


def tag_code_fences(text):
    """Tag closed backtick blocks with a guessed language when they have none, and give
    the languages BMO cannot colour a grammar it can. Leave unclosed blocks unchanged."""
    if not text or "```" not in text:
        return text
    lines = text.split("\n")
    opening = None
    for i, line in enumerate(lines):
        if opening is None:
            match = _FENCE_OPEN.match(line)
            if match:
                indent, fence, language = match.groups()
                opening = i
        elif line.strip() == fence:
            info = language.strip() or code_language("\n".join(lines[opening + 1:i]))
            lines[opening] = indent + fence + _bmo_fence_info(info)
            opening = None
    return "\n".join(lines)


def lambda_families(signatures):
    """``{signature: [every member of its family, sorted]}`` for the signatures that share a
    family with at least one other in *signatures*. A lone signature is not listed: the caller
    treats it exactly as before."""
    by_family = defaultdict(list)
    for sgn in signatures:
        by_family[lambda_family(sgn)].append(sgn)
    return {
        sgn: sorted(members)
        for members in by_family.values()
        if len(members) > 1
        for sgn in members
    }


def merge_day_series(series):
    """Sum per-build-day ``{day: {"count", "bids": {bid: n}, "installs": {bid: k}}}`` series.

    Installs are summed too. That is exact here and only here: the halves of a lambda family are
    partitioned by TOOLCHAIN, i.e. by platform, so no installation can appear in two of them."""
    merged = {}
    for numbers in series:
        for day, entry in numbers.items():
            out = merged.setdefault(day, {"count": 0, "bids": {}, "installs": {}})
            out["count"] += entry.get("count", 0)
            for bid, n in entry.get("bids", {}).items():
                out["bids"][bid] = out["bids"].get(bid, 0) + n
            for bid, k in entry.get("installs", {}).items():
                out["installs"][bid] = out["installs"].get(bid, 0) + k
    return merged


# Hang/timeout indicators used by analysis gates and prompts.
_WATCHDOG_SIGNATURE_PREFIXES = ("shutdownhang |", "AsyncShutdownTimeout |", "hang |")
_WATCHDOG_REASON = re.compile(r"timed out|timeout|hang|watchdog", re.IGNORECASE)


# Socorro's ReportTypeRule labels any report with ipc_channel_error as "hang".
# Keep content/utility shutdown timeout reasons and the GPU forced-kill reason;
# other IPC errors alone do not establish a hang.
_TIMEOUT_KILL_REASONS = frozenset({"ShutDownKill", "ShutdownTimeout", "GPUProcessKill"})


def is_hang_report(report_type=None, ipc_channel_error=None):
    """Classify a Socorro hang report, excluding unrecognized IPC error reasons."""
    if (report_type or "") != "hang":
        return False
    error = (ipc_channel_error or "").strip()
    return not error or error in _TIMEOUT_KILL_REASONS


def is_watchdog_crash(signature=None, report_type=None, moz_crash_reason=None,
                      ipc_channel_error=None):
    """Identify likely hangs from the signature, report type, or crash reason.

    A watchdog signature or reason can identify a hang even when the report-type
    check rejects an IPC error.
    """
    sig = (signature or "").strip()
    if any(sig.startswith(p) for p in _WATCHDOG_SIGNATURE_PREFIXES):
        return True
    if is_hang_report(report_type, ipc_channel_error):
        return True
    return bool(moz_crash_reason and _WATCHDOG_REASON.search(str(moz_crash_reason)))


def get_extension(filename):
    """Get file extension"""
    i = filename.rfind(".")
    if i != -1:
        return filename[i + 1:]
    return ""


def get_major(v):
    """Get major version from version"""
    return int(v.split(".")[0])


def get_colors():
    """Get gradient of colors for score"""
    N = config.get_max_score()
    h = (236 - 48) / N
    r = [int(48 + n * h) for n in range(0, N + 1)]
    colors = [""] * (N + 1)
    for n in range(0, N + 1):
        colors[n] = "#" + hex(r[-n - 1])[2:] + hex(r[n])[2:] + "30"
    return colors


def short_rev(rev):
    """Shorten a revision to 12 characters if needed"""
    if len(rev) > 12:
        return rev[:12]
    return rev


def score(x, a):
    """Compute the score for a line and the closest touched line in the patch"""
    # a <= x - 5 ==> 0.9
    # x - 5(n + 1) < a <= x - 5n ==> 0.9 - 0.1n
    # x - a - 5 < 5n <= x - a ==> n = floor((x - a) / 5)
    n = (x - a) // config.get_num_lines()
    N = config.get_max_score() - 1
    return 0 if n >= N else N - n


def get_line_score(line, lines):
    """Get the score for a line in a set of lines"""
    if not lines:
        return 0
    i = bisect_left(lines, line)
    if i == 0:
        return config.get_max_score() if line == lines[0] else 0

    if i == len(lines):
        return score(line, lines[i - 1])

    if line == lines[i]:
        return config.get_max_score()

    return score(line, lines[i - 1])


def get_file_url(repo_url, filename, node, line, original):
    """Get url for a file appearing in a stack trace"""
    if filename and node:
        s = "{}/annotate/{}/{}#l{}"
        return s.format(repo_url, node, filename, line), filename
    elif original:
        start = "s3:gecko-generated-sources:"
        if original.startswith(start):
            s = "https://crash-stats.mozilla.org/sources/highlight/?url="
            s += "https://gecko-generated-sources.s3.amazonaws.com/"
            s += original[len(start):-1]
            s += "#L-" + str(line)
            filename = original[original.index("/") + 1:-1]
            return s, filename
        elif original.startswith("git:github.com/"):
            sp = original.split(":")
            filename = sp[2]
            s = "https://{}/blob/{}/{}#L{}"
            return s.format(sp[1], sp[-1], filename, line), filename
    return "", filename


def is_interesting_file(filename):
    """Is this file's extension in ``config/interesting_extensions.json``?
    (c/h/H, cpp/cc/cxx/hh/hpp/hxx, java, rs, mm/m.)

    WHAT THIS GATES: ``Changeset``/``File`` ROW CREATION, and nothing else. 63.3% of
    non-merge mozilla-central changesets in a 28-day window (3,698 of 5,839,
    2026-07-23..08-19) touch no listed file and so get no rows at all.

    WHAT IT DOES NOT GATE, despite looking like it must: the on-stack candidate set.
    ``Changeset.find`` joins on STACK-FRAME filenames, and a Firefox crash frame's source
    file is always C/C++/Rust/ObjC — 11,717 of 11,717 in-tree frame files over an
    840-report nightly sample, and 1,085 of 1,085 over the 52 auto-filed bugs, ALREADY
    have a listed extension. Replaying every filing's 3-day window with this filter
    REMOVED gives the identical candidate set: 184 -> 184 over the 52 filings,
    1,275 -> 1,275 over 616 control reports, 0 reports gain a candidate, and the top-20 is
    unchanged on all 15 human-``regressed_by`` filings. Admitting a family costs rows and
    buys nothing: pref +2.2%, build +5.9%, idl +5.3%, js +102.8%, kt +69.4% — all with +0
    candidates.

    COUNTER-EXAMPLE, the one case this list really does hide: bug 2057317 (our filing
    2062806, RESOLVED FIXED) landed only ``AdsClient.sys.mjs`` / ``AdsFeed.sys.mjs`` plus
    xpcshell tests. Admitting ``.mjs`` would STILL not have scored it — the crash frames
    are ``GeneratedScaffolding.cpp`` and ``ads-client/src/ffi.rs``, which that changeset
    never touches. The agent found it; the scorer structurally could not.
    And the pref-flip archetype is NOT the counter-example it looks like: bug 2045970
    (``585a77d8786a``, the confirmed regressor of three of our filings) touches
    ``StaticPrefList.yaml`` AND five C++ files and was scored — 45.2% of pref-touching
    window changesets are visible for that reason, and a pref-ONLY flip is 2.0% of them.

    Kotlin IS in the list since Fenix nightly landed (2026-09-15): a ``(Foo.kt:56)`` frame from
    ``java.inspect_java_stacktrace`` resolves to its in-tree path through ``models.File``,
    whose rows come from this filter over the pushlog AND from ``java.refresh_file_index``
    (the GitHub tree of ``mobile/android`` at the build's git sha, called by
    ``update.update_builds`` after a new Fenix build). Measured before the switch: ``.kt`` adds
    ~69% more ``changesets`` rows on the shared nightly pushlog and 0 desktop candidates — a
    cost for desktop, not an output change. See plans/16 §13.

    If you came here looking for on-stack RECALL, it is not in this list:
    ``inspector.get_path_node`` drops 17.6% of frame file URIs, and ~9% of those are real
    in-tree paths from Linux distro rebuilds and ``s3:gecko-generated-sources``."""
    return get_extension(filename) in config.get_extensions()


def get_build_date(bid):
    """Get a date (UTC) from a buildid"""
    if isinstance(bid, str):
        Y = int(bid[0:4])
        m = int(bid[4:6])
        d = int(bid[6:8])
        H = int(bid[8:10])
        M = int(bid[10:12])
        S = int(bid[12:])
    else:
        # 20160407164938 == 2016 04 07 16 49 38
        N = 5
        r = [0] * N
        for i in range(N):
            r[i] = bid % 100
            bid //= 100
        Y = bid
        S, M, H, d, m = r
    d = datetime(Y, m, d, H, M, S)
    dutc = pytz.utc.localize(d)

    return dutc


def get_buildid(date):
    """Get a buildid from a date"""
    if isinstance(date, datetime):
        date = date.astimezone(pytz.utc)
        return date.strftime("%Y%m%d%H%M%S")

    return date


def hash(s):
    """Compute a hash for a string"""
    return hashlib.sha224(s.encode("utf-8")).hexdigest()


def is_spike(n, before, floor, ratio):
    """True if the day count ``n`` is worth flagging given the preceding ``before`` window.

    Union of two conditions -- a strict EXTENSION of the original step rule, so everything
    it caught still fires, plus two cases it never could:

    * appears from a HARD zero -- ``max(before) == 0`` and ``n >= 1``. This IS the old rule
      (``n and all(x == 0 for x in before)``), kept verbatim so no current detection is
      lost: e.g. ``0,0,0 -> N`` for any ``N >= 1``.
    * spikes over a nonzero baseline -- ``n >= floor`` AND ``n >= ratio * max(before)``: it
      clears an absolute floor and stands out against the LOUDEST recent day (``max``, not
      ``mean``, so one busy prior day can't be averaged into a phantom spike). Adds the two
      cases the step rule could never reach: a spike after a stray blip (``0,0,1,0 -> 3``
      with floor=ratio=3) and a sudden worsening of a live signature (``10,20,10 -> 150``).

    ``floor``/``ratio`` (config ``spike``) gate ONLY the second condition -- the from-zero
    sensitivity is unchanged."""
    baseline = max(before) if before else 0
    if baseline == 0:
        return n >= 1
    return n >= floor and n >= ratio * baseline


def get_spike_indices(numbers, ndays, floor, ratio):
    """Yield indices ``i >= ndays`` where ``numbers[i]`` is a spike vs the ``ndays`` before
    it (see ``is_spike``).

    e.g. numbers=[0, 0, 0, 2, 0, 0, 0, 8, 1, 0, 0, 30], ndays=3, floor=3, ratio=3
    -> [3, 7, 11]: 3 and 7 appear from a zero window (n >= 1); 11 is a spike over a stray
    blip ([1, 0, 0] -> needs >= max(3, 3*1) = 3). The old step rule yielded only [3, 7] --
    the lone 1 in index 11's window blocked it; index 8's 1 is below the floor."""
    for i in range(ndays, len(numbers)):
        if is_spike(numbers[i], numbers[(i - ndays):i], floor, ratio):
            yield i


"""Why a build-day was, or was not, selected. Recorded for every near-miss so
``models.Selection`` can answer "we had a spike and you did nothing" — see
``evaluate_days``."""
SELECTED = "selected"
NOT_SPIKING = "not_spiking"
UNTESTABLE_PREFIX = "untestable_prefix"
BELOW_INSTALL_THRESHOLD = "below_install_threshold"
IMMATURE = "immature"
# A build-day removed from the series before it was evaluated, because the build carried
# essentially no users. See ``datacollector.get_no_user_build_floor``: the harm is not that we
# might select it, it is that a zero-crash build-day is a ZERO BASELINE for the day after it,
# and ``is_spike``'s from-zero branch is gated by neither ``floor`` nor ``ratio``.
DROPPED_NO_USERS = "dropped_no_users"
# Selected by the RATE path, not the spike test: an EXISTING signature whose exposure-normalised
# daily rate rose (``sigtrend.rising_candidates``) while no single build-day ever cleared the
# 3x-over-the-previous-three bar. That bar is blind to a rise spread over days by construction:
# ``QuotaManager::Shutdown::<T>::operator()`` tripled on nightly between 2026-07-16 and 07-21,
# its loudest build-day was 2.25x, and the 7-day rate read 3.7-4.7x for a week.
RISING_RATE = "rising_rate"
# Selected for a rise on two channels (`datacollector._onset_picks`).
CROSS_CHANNEL_ONSET = "cross_channel_onset"
# A signature `config.ignored_signatures` names -- a deliberate test crash -- removed from the
# series before any test could pick it. Logged per build-day it was reported on, so "why was
# CrashChannel::OpenContentStream not analysed" has an answer in the selection log.
IGNORED = "ignored"
# An `EMPTY: no frame data available` signature: no native stack and no Java stack, so nothing
# could ever be scored. Declined before the spike test. 20-40% of Fenix nightly reports
# (Socorro's Android stackwalker fails at scale, plans/16 §5); the odd desktop EmptyMinidump.
NO_STACK = "no_stack"
# Unresolved Windows system frames, excluded before spike scoring.
SYMBOL_GAP = "symbol_gap"
# A pair the spike test KEPT for which Socorro then yielded no proto-signature cluster and no
# Java report -- nothing to ingest. Recorded instead of `selected`, which used to claim an
# analysis that never happened (a Stats row with installs=0 and no uuid).
NO_PROTOS = "no_protos"

# A Socorro JVM signature: a dotted exception class, `: at ` and the top frame --
# `java.lang.OutOfMemoryError: at java.util.Arrays.copyOf(Arrays.java)`,
# `mozilla.appservices.fxaclient.FxaException$Forbidden: at ...`. Native signatures never carry
# `: at ` after a dotted identifier.
_JAVA_SIGNATURE = re.compile(r"^[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)+: at ")


def signature_class(signature):
    """``"empty"`` (no frame data), ``"java"`` (a JVM exception) or ``"native"``. What decides
    how a selected signature is turned into uuids: native pairs come from the proto-signature
    facet, Java pairs from the java_stack_trace column, empty ones from nowhere."""
    sgn = signature or ""
    if sgn.startswith("EMPTY: "):
        return "empty"
    if _JAVA_SIGNATURE.match(sgn):
        return "java"
    return "native"


def pick_latest_build(numbers, threshold):
    """``(day, buildid, count)`` for the newest build-day with a build that carries at least
    ``threshold`` installations, or ``None``. What the rate path analyses: the rise is a
    property of the whole week, so the freshest build with users is the one to read."""
    for day in sorted(numbers, reverse=True):
        entry = numbers[day]
        installs = entry.get("installs", {})
        for bid, n in sorted(entry.get("bids", {}).items(), reverse=True):
            if n and installs.get(bid, 0) >= threshold:
                return day, bid, n
    return None


def _as_date(when):
    """A ``date`` from a date/datetime (tz-aware or not); ``None`` passes through."""
    if when is None:
        return None
    return when.date() if isinstance(when, datetime) else when


def evaluate_days(
    numbers,
    ndays,
    threshold,
    floor,
    ratio,
    today=None,
    mature_after=None,
    mature_installs=1,
):
    """Decide, per build-day, whether it is a spike worth analysing — and say why not.

    Returns ``(picked, big, records)``. ``picked`` is the ``{buildid: count}`` the caller
    analyses; ``records`` is one dict per build-day describing the decision, so a declined
    day leaves a trace instead of vanishing (``datacollector`` used to drop it with
    ``data[sgn] = None``).

    Two rules beyond the plain spike test:

    * **The un-evaluable prefix.** ``get_spike_indices`` starts at ``ndays`` because the
      first days of the window have no full baseline. Those days are NOT tested, and a
      build sliding through that prefix as its crashes arrive is how
      ``mozilla::places::History::History`` was missed: on the 2026-08-07 run its
      build-day held 4 crashes and ``is_spike(4, [0])`` was already True, but it sat at
      index 1. The prefix stays (a partial baseline is not a baseline), but a day that
      would have spiked there is now RECORDED as ``untestable_prefix`` — at ``count >=
      floor``, so a lone crash at index 0 (empty baseline, so the from-zero rule always
      fires) does not flood the log.
    * **Maturity.** With a wider build window, most newly-visible build-days are old ones
      whose crashes have long since arrived. A day older than ``mature_after`` must clear
      ``floor`` outright — the from-zero rule alone is not enough — and its buildid must
      carry ``mature_installs`` distinct installations. That second half is what keeps one
      imaged fleet out: 24 installs created inside 24 minutes still counts as 24 here, but
      a single machine flooding one signature counts as 1. Passing ``today=None`` disables
      maturity entirely and restores the pre-window behaviour."""
    data = sorted((k, v["count"]) for k, v in numbers.items())
    nums = [n for _, n in data]
    today = _as_date(today)
    picked = {}
    big = False
    records = []

    for i, (day, count) in enumerate(data):
        before = nums[max(0, i - ndays):i]
        spiked = is_spike(count, before, floor, ratio)
        bids = numbers[day]["bids"]
        installs = numbers[day]["installs"]
        record = {
            "day": day,
            "count": count,
            "index": i,
            "baseline": before,
            "evaluable": i >= ndays,
            "spiked": spiked,
            "bids": dict(bids),
            "installs": dict(installs),
            "picked": None,
            "outcome": NOT_SPIKING,
        }
        records.append(record)

        if i < ndays:
            # Never tested — but say so when it WOULD have fired, which is the blind spot.
            if spiked and count >= floor:
                record["outcome"] = UNTESTABLE_PREFIX
            continue

        if not spiked:
            continue

        if count >= 500:
            big = True

        age = None if today is None else (today - _as_date(day)).days
        mature = mature_after is not None and age is not None and age > mature_after
        record["age"] = age
        if mature and count < floor:
            record["outcome"] = IMMATURE
            continue

        needed = max(threshold, mature_installs) if mature else threshold
        for bid, n in sorted(bids.items()):
            if n and installs.get(bid, 0) >= needed:
                picked[bid] = n
                record["picked"] = bid
                record["outcome"] = SELECTED
                break
        else:
            record["outcome"] = IMMATURE if mature else BELOW_INSTALL_THRESHOLD

    return picked, big, records


def get_new_crashing_bids(numbers, ndays, threshold, floor, ratio, **kwargs):
    """Get the crashing buildids for the spike days; within a spike day keep the first
    buildid whose install count reaches ``threshold``. Thin wrapper over
    ``evaluate_days`` — see there for the prefix and maturity rules."""
    picked, big, _ = evaluate_days(numbers, ndays, threshold, floor, ratio, **kwargs)
    return picked, big


def get_sgns_by_bids(signatures):
    """Get signatures by buildid from the data"""
    sgn_by_bid = defaultdict(lambda: list())
    for sgn, info in signatures.items():
        for bid in info["bids"].keys():
            sgn_by_bid[bid].append(sgn)
    return sgn_by_bid


def get_params_for_link(**query):
    """Get the params to use to generate Socorro's urls"""
    params = {
        "_facets": [
            "url",
            "user_comments",
            "install_time",
            "version",
            "address",
            "moz_crash_reason",
            "reason",
            "build_id",
            "platform_pretty_version",
            "signature",
            "useragent_locale",
        ]
    }
    params.update(query)
    return params


def make_url_for_signature(sgn, date, buildid, channel, product):
    """Build a Socorro's url for a given signature.

    ``get_search_channel``, like every other query keyed on our channel label. This link sits on
    crashstack.html and reports.html NEXT TO the population panel, which counts beta+aurora --
    so with the raw label the two disagreed on the same page: the panel's number included
    Developer Edition and the link the reader clicks to check it did not, and that is 25.5% of
    the reports overall and up to 72.4% on a single signature (build 20260819090452)."""
    params = get_params_for_link(
        signature="=" + sgn,
        release_channel=get_search_channel(channel),
        product=product,
        build_id=buildid,
        date=">=" + str(date),
    )
    url = socorro.SuperSearch.get_link(params)
    url += "#crash-reports"
    return url


def get_signatures(signatures):
    """Get the signatures available in the Bugzilla crash field"""
    res = set()
    for s in signatures:
        if "[@" in s:
            sgns = map(lambda x: x.strip(), s.split("[@"))
            sgns = filter(None, sgns)
            sgns = map(lambda x: x[:-1].strip(), sgns)
        else:
            sgns = map(lambda x: x.strip(), s.split("\n"))
            sgns = filter(None, sgns)
        res |= set(sgns)

    return res


def bugzilla_signature_entries(field):
    """Return the exact signatures stored in one Bugzilla crash-signature field.

    Bugzilla stores one or more ``[@ signature]`` entries in the field.  Split on the
    opening marker and remove only the final delimiter: a signature itself may end in
    ``]`` (for example an ``operator[]`` frame), so stopping at the first closing bracket
    loses part of a valid signature.  Keep an unbracketed entry too because older bugs do
    not all use the bracketed form.
    """
    pieces = re.split(r"\[@\s*", field or "")
    entries = [pieces[0].strip()]
    for piece in pieces[1:]:
        piece = piece.strip()
        if piece.endswith("]"):
            piece = piece[:-1]
        entries.append(piece.strip())
    return [entry for entry in entries if entry]


# Values commonly written to ``moz_crash_reason`` for OOM aborts. Socorro's ``OOMSignature``
# rule does not inspect that field; this application uses it when the signature is unprefixed.
OOM_REASON_RE = re.compile(r"\boom\b|out of memory", re.IGNORECASE)
# Socorro's `OOM | small` ceiling: a recorded `OOMAllocationSize` above it is `large`.
OOM_SMALL_MAX = 256 * 1024

# Callers whose `NS_ABORT_OOM` argument is not the failed allocation size.
# See ipc/glue/SerializedStructuredCloneBuffer.cpp and mfbt/BufferList.h (bug 1843374 c1).
OOM_SIZE_NOT_REQUEST = {
    "IPC::ParamTraits<JSStructuredCloneData>::Read": (
        "records unread payload bytes (`length - read`); `BufferList` segments are 4,096 bytes"),
}


JAVA_OOM = "java.lang.OutOfMemoryError"


def is_java_oom(signature, raw):
    """Identify Java OOMs by signature or exception chain."""
    raw = raw or {}
    signature = str(signature or raw.get("signature") or "")
    if signature == JAVA_OOM or signature.startswith(JAVA_OOM + ":"):
        return True
    values = (((raw.get("java_exception") or {}).get("exception") or {}).get("values"))
    for value in values if isinstance(values, list) else ():
        st = (value or {}).get("stacktrace") or {}
        if st.get("type") == "OutOfMemoryError" and st.get("module") in (None, "", "java.lang"):
            return True
    return False


def is_oom_crash(signature, raw):
    """Whether the signature or processed-crash annotations identify an OOM."""
    raw = raw or {}
    signature = str(signature or raw.get("signature") or "")
    if signature.startswith("OOM | ") or is_java_oom(signature, raw):
        return True
    dump = raw.get("json_dump") or {}
    reason = str(raw.get("moz_crash_reason") or dump.get("moz_crash_reason") or "")
    if OOM_REASON_RE.search(reason):
        return True
    size = raw.get("oom_allocation_size")
    if isinstance(size, (int, float)) and not isinstance(size, bool):
        return True
    # `Recovered` alone is not an OOM signal.
    return raw.get("js_large_allocation_failure") == "Reporting"


# Reason prefixes used to identify memory-access faults.
ACCESS_FAULT_REASONS = ("SIGSEGV", "SIGBUS", "EXCEPTION_ACCESS_VIOLATION", "EXC_BAD_ACCESS",
                        "EXCEPTION_IN_PAGE_ERROR")


def is_access_fault(raw):
    """Whether the processed crash is a memory-access fault with no MOZ_CRASH reason."""
    raw = raw or {}
    dump = raw.get("json_dump") or {}
    if raw.get("moz_crash_reason") or dump.get("moz_crash_reason"):
        return False
    reason = str(raw.get("reason") or (dump.get("crash_info") or {}).get("type") or "")
    return reason.startswith(ACCESS_FAULT_REASONS)


def oom_size_not_request(signature):
    """Return ``(caller, note)`` for a listed ``NS_ABORT_OOM`` caller, else ``None``."""
    parts = [p.strip() for p in str(signature or "").split("|")]
    if len(parts) >= 2 and parts[0] == "OOM":
        parts = parts[2:]
    if len(parts) >= 2 and parts[0] == "NS_ABORT_OOM" and parts[1] in OOM_SIZE_NOT_REQUEST:
        return parts[1], OOM_SIZE_NOT_REQUEST[parts[1]]
    return None


# Suppress totals of 8 GiB or more in the compact summary; never infer architecture from the value.
_SMALL_ADDRESS_SPACE = 8 * 1024 ** 3


def memory_picture(raw):
    """Render the available commit, address-space and physical-memory annotations."""
    def num(key):
        v = (raw or {}).get(key)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    out = []
    page, total_page = num("available_page_file"), num("total_page_file")
    if page is not None:
        out.append("{:.0f} MB of commit space available{}".format(
            page / 1e6,
            " of {:.1f} GB limit".format(total_page / 1e9) if total_page else ""))
    total_vm = num("total_virtual_memory")
    if total_vm is not None and total_vm < _SMALL_ADDRESS_SPACE:
        avail_vm = num("available_virtual_memory")
        out.append("{:.0f} GB total virtual address space{}".format(
            total_vm / 1024 ** 3,
            " with {:.1f} GB free".format(avail_vm / 1024 ** 3) if avail_vm is not None else ""))
    phys, total_phys = num("available_physical_memory"), num("total_physical_memory")
    if phys is not None and total_phys:
        out.append("{:.1f} GB of {:.1f} GB physical memory free".format(phys / 1e9, total_phys / 1e9))
    pct = num("system_memory_use_percentage")
    if pct is not None:
        out.append("{:.0f}% of system memory in use".format(pct))
    return ", ".join(out)


_WINDOWS_BUILD = re.compile(r"\s*\d+\.\d+\.(\d+)")
# Servicing releases can retain an older ntdll build; this tolerance is heuristic.
_NTDLL_BUILD_GAP = 1000
_SYSTEM_DLLS = ("ntdll.dll", "kernel32.dll", "user32.dll")


def _windows_build(version):
    m = _WINDOWS_BUILD.match(str(version or ""))
    return int(m.group(1)) if m else None


def system_dll_picture(raw):
    """Summarize possible Wine/VxKex or an ntdll/OS build discrepancy.

    A versioned ntdll with an all-zero debug ID is a Wine heuristic, not proof.
    Return ``""`` when no heuristic matches.
    """
    raw = raw or {}
    dump = raw.get("json_dump") or {}
    sysinfo = dump.get("system_info") or {}
    if (raw.get("os_name") or sysinfo.get("os")) != "Windows NT":
        return ""
    modules = {}
    for m in dump.get("modules") or []:
        if isinstance(m, dict) and m.get("filename"):
            modules.setdefault(m["filename"].lower(), m)
    ntdll = modules.get("ntdll.dll") or {}
    no_debug_id = bool(ntdll.get("version")) and set(ntdll.get("debug_id") or "x") == {"0"}
    drivers = sorted(n for n in modules if n.startswith("wine") and n.endswith(".drv"))
    kex = modules.get("kexdll.dll")
    reported = _windows_build(raw.get("os_version") or sysinfo.get("os_ver"))
    loaded = _windows_build(ntdll.get("version"))
    mismatch = None not in (reported, loaded) and not 0 <= reported - loaded <= _NTDLL_BUILD_GAP
    if not (no_debug_id or drivers or kex or mismatch):
        return ""
    versions = []
    for name in _SYSTEM_DLLS:
        m = modules.get(name) or {}
        if m.get("version"):
            versions.append("{} {}{}".format(m["filename"], m["version"],
                                             " with no debug ID" if m is ntdll and no_debug_id else ""))
    out = [", ".join(versions)] if versions else []
    if drivers or no_debug_id:
        out.append("{}: Wine, which reports the Windows version it is configured to imitate".format(
            "{} is loaded".format(modules[drivers[0]]["filename"]) if drivers
            else "ntdll.dll has no debug ID"))
    if kex:
        out.append("{} is loaded: VxKex, an API-extension layer for Windows 7 that can report a "
                   "newer Windows version".format(kex["filename"]))
    if mismatch:
        out.append("ntdll.dll build {} does not match the reported OS build {}".format(
            loaded, reported))
    return "; ".join(out)


# A page served from a Bugzilla attachment is a known bug's test case being replayed (by a
# fuzzer such as site-scout, or a developer), not a user crash: bug 2101210 was filed from
# another bug's test case. The URL is protected crash data; callers keep none of it.
_ATTACHMENT_HOST = re.compile(r"(?:bug\d+\.)?bmoattachments\.org", re.IGNORECASE)


def is_test_case_page(url):
    """Whether the crash page ``url`` is a Bugzilla attachment."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if _ATTACHMENT_HOST.fullmatch(host):
        return True
    return host == "bugzilla.mozilla.org" and parts.path.rstrip("/").endswith("/attachment.cgi")
