# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import asyncio
import functools
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from jinja2 import Environment, FileSystemLoader
from libmozdata import socorro
from libmozdata.bugzilla import Bugzilla
from libmozdata.hgmozilla import Mercurial
from . import net
from urllib.parse import parse_qs, quote, urlencode, urlparse
from . import buginfo, compiled_out, config, crashpings, mailmap, models, r8, sensitive, utils
from .corroborations import added_crash_check
from .logger import logger

# Start no earlier than this many days before the current UTC date.
_PING_DAYS = 30


def findall(p, s):
    """Yields all the positions of
    the pattern p in the string s."""
    i = s.find(p)
    while i != -1:
        yield i
        i = s.find(p, i + 1)


def get_bz_query(data):
    """Get the Bugzilla query inside the Socorro web page"""
    needle = 'href="https://bugzilla.mozilla.org/enter_bug.cgi?'
    for i in findall(needle, data):
        j = data.index('"', i + len(needle))
        if j != -1:
            bz_url = data[i + len('href="'):j]
            bz_url = bz_url.replace("&amp;", "&")
            bz_url = bz_url.replace("&lt;", "<")
            bz_url = bz_url.replace("&gt;", ">")
            bz_url = bz_url.replace("&quot;", '"')
            bz_url = bz_url.replace("&apos;", "'")
            if "keywords=crash" in bz_url:
                query = parse_qs(urlparse(bz_url).query)
                return query
    return {}


def improve(query, bzdata, bugid, product=None):
    """Improve the Bugzilla query we found with other useful info.

    The regressor bug's product::component is adopted only when it belongs to the crashing
    application. A mozilla-central changeset written for a Thunderbird bug would otherwise
    retarget this draft at ``MailNews Core``, overriding the product Socorro itself pre-filled
    from the crash — see ``config.get_other_app_products``."""
    if "bugs" in bzdata and len(bzdata["bugs"]) == 1:
        bzdata = bzdata["bugs"][0]
        pc = (bzdata.get("product"), bzdata.get("component"))
        if all(pc) and pc[0] not in config.get_other_app_products(product):
            query["product"], query["component"] = pc
        query["keywords"] = "{},regression".format(query["keywords"][0])
        query["blocked"] = "clouseau,{}".format(bugid)
        return bzdata["assigned_to"]
    return ""


def get_stats(data, buildid):
    """Get crash stats from Socorro to put in the bug report"""
    res = {}
    for i in data["facets"]["build_id"]:
        count = i["count"]
        facets = i["facets"]
        it = len(facets["install_time"])
        if it == 100:
            it = facets["cardinality_install_time"]["value"]
        res[i["term"]] = {"count": count, "installs": it}

    if len(res) == 1:
        return True, res[buildid]
    else:
        count = 0
        installs = 0
        for v in res.values():
            count += v["count"]
            installs += v["installs"]
        return False, {"count": count, "installs": installs}


def finalize_comment(bzquery, first, stats, info, changeset, bugid, evidence_summary=None):
    """Finalize the comment to put in the bug report.

    ``evidence_summary`` (#12) is the principal's evidence lines. It is appended to
    the drafted comment ONLY when provided, so the ``bug.txt`` render — and thus the
    drafted comment when omitted — is byte-identical to before."""
    comment = bzquery["comment"][0]
    env = Environment(loader=FileSystemLoader("templates"))
    template = env.get_template("bug.txt")
    channel = info["channel"]
    url = Mercurial.get_repo_url(channel)
    url = "{}/rev?node={}".format(url, changeset)
    if channel == "nightly":
        version = "nightly {}".format(utils.get_major(info["version"]))
    else:
        version = info["version"]

    comment = template.render(
        socorro_comment=comment,
        count=stats["count"],
        installs=stats["installs"],
        version=version,
        buildid=info["buildid"],
        bugid=bugid,
        changeset_url=url,
        first=first,
    )
    comment = comment.replace("\\n", "\n")
    if evidence_summary:
        comment = comment.rstrip("\n") + "\n\n" + evidence_summary + "\n"
    bzquery["comment"] = comment
    bzurl = "https://bugzilla.mozilla.org/enter_bug.cgi"
    return bzurl + "?" + urlencode(bzquery, True)


async def get_info_helper(uuid, changeset, evidence_summary=None):
    info = models.UUID.get_info(uuid)
    bugid = models.Node.get_bugid(changeset, info["channel"])
    sgn = info["signature"]
    bzw, bugsdata = buginfo.get_bugs(sgn, wait=False)

    cs = "https://crash-stats.mozilla.org/report/index/" + uuid
    bz = "https://bugzilla.mozilla.org/rest/bug"
    bzh = {"X-Bugzilla-API-Key": config.get_bugzilla_token()}
    bzq = {"id": bugid, "include_fields": ["product", "component", "assigned_to"]}
    cs_api = "https://crash-stats.mozilla.org/api/SuperSearch/"
    cs_api_q = {
        "signature": "=" + info["signature"],
        "build_id": ">=" + info["buildid"],
        # THE SAME DATE ANCHOR `fetch_signature_stats` CARRIES, and for the same measured
        # reason: SuperSearch with no `date` silently returns only the last ~8 days of REPORT
        # dates (measured 2026-08-11 -- a bare nightly query answered 2026-08-04..08-11 and
        # nothing older), so on any build older than that this query answered `total=0`,
        # `get_stats` fell to its summing branch, and the hand-drafted comment said "There are
        # 0 crashes (from 0 installations)" for a crash the autofiled comment counted in the
        # thousands. The two really do have to compute the same number; they did not, and
        # nothing said so until `tests/test_beta_channel_wiring` diffed the two param dicts.
        "date": ">=" + _day_str(info["buildid"]),
        "product": info["product"],
        # `get_search_channel`, and it must move together with `fetch_signature_stats`
        # below: the two compute the same number for the same bug (this one for the
        # hand-drafted `enter_bug.cgi` link, that one for the autofiled comment) and if
        # only one is widened the two comments quote different crash counts for the same
        # crash. On beta the raw label loses DevEdition, measured at 25.5% of the reports
        # overall and 0-72.4% per signature on build 20260819090452.
        "release_channel": utils.get_search_channel(info["channel"]),
        "_aggs.build_id": ["install_time", "_cardinality.install_time"],
        "_results_number": 0,
        "_facets": "release_channel",
        "_facets_size": 100,
    }

    loop = asyncio.get_running_loop()
    f1 = loop.run_in_executor(None, functools.partial(net.get, cs))
    if bugid:
        f2 = loop.run_in_executor(
            None, functools.partial(net.get, bz, headers=bzh, params=bzq)
        )
    f3 = loop.run_in_executor(
        None, functools.partial(net.get, cs_api, params=cs_api_q)
    )
    r1 = await f1
    if bugid:
        r2 = await f2
    r3 = await f3
    bzquery = get_bz_query(r1.text)
    first, stats = get_stats(r3.json(), int(info["buildid"]))
    bzdata = r2.json() if bugid else {}
    ni = improve(bzquery, bzdata, bugid, product=info.get("product"))
    url = finalize_comment(
        bzquery, first, stats, info, changeset, bugid, evidence_summary=evidence_summary
    )

    bzw.wait()

    return url, ni, sgn, bugsdata


def get_info(uuid, changeset, evidence_summary=None):
    """Get the info (comment and Bugzilla stuff) to put in the bug report"""
    return asyncio.run(
        get_info_helper(uuid, changeset, evidence_summary=evidence_summary)
    )


# --------------------------------------------------------------------------- #
# Local bug preview (#12, evaluation phase). The eventual flow files a bug (with the
# stack), posts the Clouseau comment, and needinfos the area-expert AUTOMATICALLY, so the
# UI is only informative. This recreates the crash-report comment WITHOUT the Socorro
# round-trip (we already have the stack + signature) and resolves the target
# product::component from the regressor. All best-effort — never raises into the caller.
# --------------------------------------------------------------------------- #
_MAX_PREVIEW_FRAMES = 10
# Socorro truncates a frame's function to this width (with a trailing "...") in the stack
# it pre-fills into a crash bug; matching it keeps a heavily-templated C++/Rust signature
# from turning one frame into three wrapped lines.
_MAX_FUNCTION_CHARS = 80
# Code references appended after the analysis. Capped so a citation-heavy verdict cannot
# bury the prose under a wall of links.
_MAX_CODE_REFS = 6
# Skeptic findings shown in the bug. A run emits ~6; the cap is there so a verbose review cannot
# push the needinfo ask off the bottom of what anyone reads, and unverifiable entries sort first
# so the cap can never drop an open question in favour of a confirmation.
_MAX_SKEPTIC_ITEMS = 8
_EMAIL_RE = re.compile(r"<([^<>@\s]+@[^<>@\s]+)>")
# Process cache behind `_bug_meta`: a bug's product::component and the people on it are
# both stable, and the preview is a hot render path (every crashstack view, not just a
# filing). bug_id -> the raw bug dict, or {} for one we are not allowed to read.
_BUG_CACHE: dict = {}


def _fenced(text):
    """``text`` in a markdown fenced block. BMO renders comments as markdown
    (``class="comment-text markdown-body"``), so an unfenced C++/Rust stack gets mangled:
    ``_`` becomes emphasis, ``*`` a list, ``<T>`` swallowed as a tag."""
    return "```\n{}\n```".format(text.strip("\n"))


def build_frames_block(stack, max_frames=_MAX_PREVIEW_FRAMES, details=None):
    """The ``Top N frames:`` section, in the format Socorro pre-fills into a crash bug:
    ``<stackpos>  <module>  <function>  <file>:<line>``, fenced. Sourced from the frames we
    already hold (``models.CrashStack.get_by_uuid``), so no Socorro round-trip is needed.

    NAMES THE THREAD on a hang. Nothing crashed there: a watchdog killed the process because the
    main thread stopped making progress, so these frames are what the main thread is WAITING on
    and they read outside-in. Bug 2064436 was filed showing the watchdog thread's seven frames of
    boilerplate under a bare "Top 9 frames:", which told the reviewer nothing about which thread he
    was looking at — `inspector.thread_for_analysis` now picks the hung thread, and this says so.

    PRINTS NO LINE FOR A FRAME WHOSE LINE IS NOT TRUSTED (``line_trusted: False``, stamped by
    ``CrashStack.get_by_uuid`` on a JVM stack while ``java.trust_line_numbers`` is off). The
    number Socorro reports for a Kotlin frame is R8's remapped line: on Fenix crash 3c426d92
    (2026-09-15) ``Keystore.generateKey`` reports ``Keystore.kt:269``, which on main is
    ``val nonce = cipher.iv`` in the encrypt path ~50 lines below ``generateKey``, and
    ``Keystore.<init>`` reports ``:51``, which is ``fun getKeyStore()``. ``file:line`` in a bug
    comment reads as fact, so the file goes in alone. A native frame carries no flag and is
    printed as before."""
    frames = (stack or {}).get("frames") or []
    top = frames[:max_frames]
    lines = []
    for f in top:
        fn = (f.get("function") or "").strip()
        if len(fn) > _MAX_FUNCTION_CHARS:
            fn = fn[:_MAX_FUNCTION_CHARS] + "..."
        module = (f.get("module") or "").strip()
        fname = (f.get("filename") or "").strip()
        line = f.get("line")
        show_line = fname and line and line > 0 and f.get("line_trusted", True)
        loc = "{}:{}".format(fname, line) if show_line else fname
        desc = "  ".join(x for x in (module, fn, loc) if x)
        if not desc:
            desc = (f.get("original") or "").strip()
        lines.append("{}  {}".format(f.get("stackpos"), desc).rstrip())
    what = ("frames of the hung main thread (nothing crashed here — a watchdog killed the "
            "process; these are what the main thread is waiting on)"
            if utils.is_hang_report((details or {}).get("report_type"),
                                    (details or {}).get("ipc_channel_error")) else "frames")
    return "Top {} {}:\n{}".format(len(top), what, _fenced("\n".join(lines)))


def build_reason_block(details):
    """Format ``moz_crash_reason``, falling back to ``reason`` and an optional address.

    Append any IPC FatalError message, even without a crash reason. Return ``None`` if empty.
    """
    details = details or {}
    ipc = (details.get("ipc_fatal_error_msg") or "").strip()
    ipc_block = "IPC FatalError message:\n{}".format(_fenced(ipc)) if ipc else None
    moz = (details.get("moz_crash_reason") or "").strip()
    reason = (details.get("reason") or "").strip()
    if moz:
        block = "MOZ_CRASH Reason:\n{}".format(_fenced(moz))
    elif reason:
        address = (details.get("address") or "").strip()
        body = "{} at {}".format(reason, address) if address else reason
        block = "Crash Reason:\n{}".format(_fenced(body))
    else:
        block = None
    return "\n".join(b for b in (block, ipc_block) if b) or None


def build_stats_sentence(first, stats, uuid_info):
    """One sentence on how much this signature is crashing -- deliberately the same
    phrasing as the ``bug.txt`` draft template, so the automatic and hand-drafted comments
    read alike. ``first`` is Socorro's "only this buildid" flag (see ``get_stats``).
    ``None`` when we have no counts."""
    stats = stats or {}
    count = stats.get("count")
    if not count:
        return None
    installs = stats.get("installs") or 0
    if count == 1:
        what = "There is 1 crash"
    elif installs == 1:
        what = "There are {} crashes (from 1 installation)".format(count)
    else:
        what = "There are {} crashes (from {} installations)".format(count, installs)
    # Same "where" wording as bug.txt: a nightly is named by its channel + major version
    # ("nightly 155"), a release/beta by its full version.
    #
    # ON BETA THE VERSION ALONE UNDER-CLAIMS THE NUMBER BESIDE IT. The count above is now
    # gathered over `utils.get_search_channel(channel)`, i.e. beta AND aurora, because
    # Socorro files Developer Edition under `aurora` and that is 36-41% of the channel. A
    # sentence that says "155.0b2" while the number covers beta+DevEdition claims a
    # narrower population than it measured, so say both.
    channel = (uuid_info or {}).get("channel") or ""
    version = (uuid_info or {}).get("version") or ""
    beta = "beta/DevEdition" if (uuid_info or {}).get("product", "Firefox") == "Firefox" else "beta"
    if channel == "nightly":
        where = "nightly {}".format(utils.get_major(version)) if version else "nightly"
    elif channel == "beta":
        where = "{} {}".format(beta, version) if version else beta
    else:
        where = version or channel
    buildid = utils.get_buildid((uuid_info or {}).get("buildid"))
    sentence = "{}{} {}with buildid {}.".format(
        what,
        " in {}".format(where) if where else "",
        "" if first else "starting ",
        buildid,
    )
    # THE FAMILY'S SHARE, as a second sentence: the same crash under its other spellings over
    # the same builds (`fetch_signature_stats(..., siblings=)`). The first sentence is left
    # exactly as it was, so the number a reader checks against crash-stats for THIS signature
    # still matches.
    per = stats.get("siblings") or {}
    if per:
        more = sum(per.values())
        names = ", ".join("`{}` ({})".format(s, n) for s, n in
                          sorted(per.items(), key=lambda kv: (-kv[1], kv[0])))
        sentence += (" {} more report{} in the same period sit under sibling spelling{} of this "
                     "signature: {}.".format(more, "" if more == 1 else "s",
                                             "" if len(per) == 1 else "s", names))
    pings = ping_sentence(stats.get("pings"))
    return sentence + " " + pings if pings else sentence


def ping_sentence(pings):
    if not pings or not pings.get("major"):
        return None
    first, last = str(pings.get("first_day") or "")[:10], str(pings.get("last_day") or "")[:10]
    when = "on {}".format(first) if first == last else "between {} and {}".format(first, last)
    where = "{} {} builds from buildid {}".format(pings.get("channel"), pings["major"],
                                                  pings.get("buildid"))
    lead = "Crash pings, which Firefox sends whether or not the crash report is submitted,"
    clients = pings.get("clients") or 0
    client_count = "{:,} client{}".format(clients, "" if clients == 1 else "s")
    # Extrapolated: a sampled stratum, or a multi-actor ping missing from one of its strata.
    if (pings.get("max_weight") or 0) > 1.0 or pings.get("partial"):
        return ("{} put this signature at about {:,} crashes on {} {} (estimated from a sample "
                "of {:,} pings from {}).".format(
                    lead, crashpings.round_estimate(pings.get("est")), where, when,
                    pings.get("sampled") or 0, client_count))
    est = int(round(pings.get("est") or 0))
    return "{} count {:,} crash{} of this signature from {} on {} {}.".format(
        lead, est, "" if est == 1 else "es", client_count, where, when)


def _crash_version(uuid, info):
    try:
        return info.get("version") or (models.UUID.get_info(uuid) or {}).get("version")
    except Exception:
        return None


def prefetch_ping_counts(uuid, info, timeout_s=None):
    """Best-effort prefetch for the filing preview's cache-only read."""
    try:
        if (info.get("product") or "Firefox") == "Firefox" and config.get_crash_pings()["enabled"]:
            fetch_ping_counts(info, _crash_version(uuid, info), timeout_s=timeout_s)
    except Exception:
        logger.warning("crash-ping prefetch failed for %s", uuid, exc_info=True)


def fetch_ping_counts(info, version, cached_only=False, timeout_s=None):
    """Read counts for the signature's major and builds at or after the crash's build."""
    if (info.get("product") or "Firefox") != "Firefox" or not version:
        return None
    buildid = str(utils.get_buildid(info.get("buildid")) or "")
    try:
        major = utils.get_major(version)
        built = datetime.strptime(buildid[:8], "%Y%m%d").date()
    except (TypeError, ValueError):
        return None
    end = datetime.now(timezone.utc).date()
    start = max(built, end - timedelta(days=_PING_DAYS))
    counts = crashpings.signature_counts(info.get("signature") or "", info.get("channel"), major,
                                         buildid, start, end, cached_only=cached_only,
                                         timeout_s=timeout_s)
    return dict(counts, channel=info.get("channel"), major=major, buildid=buildid) if counts else None


_GITHUB_COMMIT_URL = "https://github.com/mozilla-firefox/firefox/commit/{}"


def changeset_links(node, channel, git_commit=""):
    """``[<node>](hg) ([gh](github))`` -- the changeset hash itself links to hg, with a short
    ``(gh)`` for the GitHub counterpart, since Firefox lives in both forges after the
    hg->git migration.

    ``git_commit`` is supplied by the CALLER (persisted on the candidate by
    ``orchestrator._resolve_candidate_git_commit``); this function makes no network call,
    because resolving an hg rev to a git sha costs 8-13s at hg's ``json-rev`` and this runs on
    every page render. No sha -> no ``(gh)``; no repo for the channel -> a bare hash. Never a
    dead link, and never a slow one."""
    if not node:
        return ""
    repo_url = Mercurial.get_repo_url(channel) if channel else ""
    if not repo_url:
        return node
    out = "[{}]({}/rev/{})".format(node, repo_url, node)
    if git_commit:
        out += " ([gh]({}))".format(_GITHUB_COMMIT_URL.format(git_commit))
    return out


def build_code_references(verdict, channel, max_refs=_MAX_CODE_REFS):
    """Markdown links to the code the verdict cites -- searchfox permalinks for symbols,
    hg file links (at the candidate's own revision) for the lines its patch touched. This
    is what makes the analysis checkable without leaving the bug. ``None`` when the verdict
    cites nothing linkable."""
    verdict = verdict or {}
    repo_url = Mercurial.get_repo_url(channel) if channel else ""
    cites = []
    for claim in ("mechanism", "consistency"):
        cites.extend((verdict.get(claim) or {}).get("citations") or [])
    refs, seen = [], set()
    for c in cites:
        if len(refs) >= max_refs:
            break
        kind, url, label = c.get("kind"), "", ""
        if kind == "searchfox" and c.get("permalink"):
            url = c["permalink"]
            label = c.get("symbol_id") or c.get("filename") or url
        elif kind == "diff_line" and repo_url and c.get("filename") and c.get("node"):
            url = "{}/file/{}/{}".format(repo_url, c["node"], c["filename"])
            label = c["filename"]
            if c.get("line"):
                url += "#l{}".format(c["line"])
                label += ":{}".format(c["line"])
        elif kind == "ref":
            # The catch-all kind (see ``schema.RefCitation``) — something read through the
            # source/history tools. Without a branch here it is silently absent from the
            # filed bug, which is the same "the evidence exists but the page doesn't say
            # so" failure the kind was added to stop.
            # ``filename`` has to LOOK like a repo path before it can build a /file/ URL.
            # A ``ref`` is the catch-all kind, so the model sometimes puts a label there
            # ("hg-changeset-metadata"), and /file/<node>/<label> is a 404 in a list whose
            # whole purpose is letting a human check the analysis without leaving the bug.
            # Falling through to /rev/<node> gives them a page that exists.
            if repo_url and c.get("node") and "/" in (c.get("filename") or ""):
                url = "{}/file/{}/{}".format(repo_url, c["node"], c["filename"])
                label = c["filename"]
                if c.get("line"):
                    url += "#l{}".format(c["line"])
                    label += ":{}".format(c["line"])
            elif repo_url and c.get("node"):
                url = "{}/rev/{}".format(repo_url, c["node"])
                label = c["node"][:12]
            elif str(c.get("permalink") or "").startswith(("https://", "http://")):
                url = c["permalink"]
                label = c.get("filename") or c.get("symbol_id") or url
        if not url or url in seen:
            continue
        seen.add(url)
        refs.append("- [{}]({})".format(label, url))
    return "Code references:\n{}".format("\n".join(refs)) if refs else None


# Include report_type and ipc_channel_error to distinguish hangs from IPC errors
# in the frames heading.
_REASON_COLUMNS = ["moz_crash_reason", "reason", "address", "report_type", "ipc_fatal_error_msg",
                   "ipc_channel_error", "process_type"]
# Process caches: the comment is rendered on every page view of a culprit/lead crash, and
# neither of these moves in a way that matters for a preview (a crash's reason is
# immutable; the counts only creep up). uuid -> value; keeps the render to one fetch per
# uuid per dyno, preserving the "no Socorro round-trip on the hot path" property.
_REASON_CACHE: dict = {}
_STATS_CACHE: dict = {}


def _day_str(buildid):
    """``YYYY-MM-DD`` from a 14-char buildid, for a SuperSearch ``date`` bound."""
    bid = str(buildid)
    return "{}-{}-{}".format(bid[0:4], bid[4:6], bid[6:8])


# The report date a Socorro uuid ends with (``...0260726`` -> 2026-07-26).
_UUID_DAY_RE = re.compile(r"(\d{2})(\d{2})(\d{2})$")


def _uuid_day(uuid):
    """``YYYY-MM-DD`` from a uuid's trailing ``YYMMDD``, or ``None``.

    Needed for the same reason as the ``date`` bound in ``fetch_signature_stats``:
    SuperSearch with no ``date`` searches only the last ~8 days, so looking a crash up by
    uuid alone answers NOTHING once it is older than that (measured 2026-08-11: a
    2026-07-26 uuid returned 0 hits bare and 1 hit with the anchor). Before the nightly
    window widened, every analysed crash was days old and this could not bite."""
    match = _UUID_DAY_RE.search(uuid or "")
    if match is None:
        return None
    year, month, day = match.groups()
    if not ("01" <= month <= "12" and "01" <= day <= "31"):
        return None
    return "20{}-{}-{}".format(year, month, day)


def fetch_crash_reason(uuid):
    """``{moz_crash_reason, reason, address}`` for ONE crash, from Socorro. Cached +
    best-effort: ``{}`` on failure, which simply omits the reason section."""
    if uuid in _REASON_CACHE:
        return _REASON_CACHE[uuid]
    got: dict = {}

    def handler(json, data):
        hits = json.get("hits") or []
        if hits:
            data.update(hits[0])

    params = {"uuid": uuid, "_columns": _REASON_COLUMNS, "_results_number": 1}
    day = _uuid_day(uuid)
    if day is not None:
        params["date"] = ">=" + day

    try:
        socorro.SuperSearch(
            params=params,
            handler=handler,
            handlerdata=got,
        ).wait()
    except Exception:
        logger.warning("bug preview: crash-reason lookup failed", exc_info=True)
    _REASON_CACHE[uuid] = got
    return got


def fetch_signature_stats(uuid, info, siblings=()):
    """``(first, {count, installs})`` for this signature at/after this buildid -- the same
    Socorro aggregation the hand-drafted ``bug.txt`` comment uses, so both comments quote
    the same numbers. ``(True, {})`` when unavailable. Cached + best-effort.

    ``siblings`` are the other LIVE spellings of the same crash (`sigfamily`, the dossier's
    ``signature_siblings_live``): their per-signature report counts over the same builds and
    channel come back under ``stats["siblings"]`` for the volume sentence to add -- :jstutte on
    bug 2067059, "signature search undercounts this because the site produces different
    signatures depending on inlining": 13 crashes under three names, and we said 4. The number
    for THIS signature is byte-identical to what it was; the siblings are a second sentence."""
    sibs = [s for s in (siblings or ()) if s and s != (info.get("signature") or "")]
    key = (uuid, tuple(sibs)) if sibs else uuid
    if key in _STATS_CACHE:
        return _STATS_CACHE[key]
    buildid = utils.get_buildid(info.get("buildid"))
    out = (True, {})
    got: dict = {}

    def handler(json, data):
        data.update(json)

    try:
        socorro.SuperSearch(
            params={
                "signature": "=" + (info.get("signature") or ""),
                "build_id": ">=" + str(buildid),
                # Anchored at the build, because SuperSearch with NO `date` silently
                # returns only the last ~8 days of REPORT dates (measured 2026-08-11:
                # a bare nightly query answered 2026-08-04..08-11 and nothing older).
                # A build whose crashes arrived longer ago than that answered `total=0`,
                # get_stats fell to its summing branch, and the filed bug said "0 crashes
                # on 0 installations" -- a needinfo about a crash it claims never
                # happened. Unreachable while every analysed build was <=5 days old;
                # reachable as soon as the nightly window widened to 21 days.
                "date": ">=" + _day_str(buildid),
                "product": info.get("product"),
                # `get_search_channel` -- see `get_info_helper`'s twin of this query. This
                # is the number that reaches the FILED bug ("There are N crashes from M
                # installations"), so under-counting it by a third is a needinfo that
                # understates the problem it is asking someone to look at.
                "release_channel": utils.get_search_channel(info.get("channel")),
                "_aggs.build_id": ["install_time", "_cardinality.install_time"],
                "_results_number": 0,
                "_facets": "release_channel",
                "_facets_size": 100,
            },
            handler=handler,
            handlerdata=got,
        ).wait()
        out = get_stats(got, int(buildid))
    except Exception:
        logger.warning("bug preview: signature stats lookup failed", exc_info=True)
    if sibs and out[1]:
        per = _sibling_counts(sibs, buildid, info)
        if per:
            out = (out[0], dict(out[1], siblings=per))
    _STATS_CACHE[key] = out
    return out


def _sibling_counts(siblings, buildid, info):
    """``{sibling_signature: reports}`` over the same builds, channel and product as the main
    count, ``{}`` when Socorro could not be asked. Its own request, on the rare family case
    only, so the main query keeps the shape every test of it pins."""
    got: dict = {}

    def handler(json, data):
        data.update(json)

    try:
        socorro.SuperSearch(
            params={
                "signature": ["=" + s for s in siblings],
                "build_id": ">=" + str(buildid),
                "date": ">=" + _day_str(buildid),
                "product": info.get("product"),
                "release_channel": utils.get_search_channel(info.get("channel")),
                "_results_number": 0,
                "_facets": "signature",
                "_facets_size": 50,
            },
            handler=handler,
            handlerdata=got,
        ).wait()
    except Exception:
        logger.warning("bug preview: sibling signature stats lookup failed", exc_info=True)
        return {}
    out = {}
    for row in ((got.get("facets") or {}).get("signature") or []):
        if row.get("term") in siblings and int(row.get("count") or 0) > 0:
            out[row["term"]] = int(row["count"])
    return out


_RECENT_CACHE: dict = {}
# Channel mapping after `config.channel_family`; unlisted values are ignored.
_RECENT_CHANNELS = {"nightly": "nightly", "beta": "beta", "aurora": "beta",
                    "release": "release", "esr": "esr"}
_RECENT_FACETS_SIZE = 50


def fetch_recent_channel_stats(info, days):
    """Return per-channel report counts, install-time cardinalities and optional reasons.

    Query this signature/product since UTC midnight ``days`` days ago, across builds.
    Sum beta/aurora and ESR labels without deduplicating installations.
    Omit ``reasons`` for missing or capped reason facets.

    Return ``None`` when disabled, inputs are missing, or the query fails.
    Cache by signature, product, window and UTC day."""
    signature = ((info or {}).get("signature") or "").strip()
    product = (info or {}).get("product")
    if not days or not signature or not product:
        return None
    today = datetime.now(timezone.utc).date()
    key = (signature, product, int(days), today)
    if key in _RECENT_CACHE:
        return _RECENT_CACHE[key]
    got: dict = {}

    def handler(json, data):
        data.update(json)

    try:
        socorro.SuperSearch(
            params={
                "signature": "=" + signature,
                "product": product,
                "date": ">=" + (today - timedelta(days=int(days))).isoformat(),
                "_results_number": 0,
                "_facets": "release_channel",
                "_facets_size": _RECENT_FACETS_SIZE,
                "_aggs.release_channel": ["_cardinality.install_time", "moz_crash_reason"],
            },
            handler=handler,
            handlerdata=got,
        ).wait()
    except Exception:
        logger.warning("bug preview: recent channel stats lookup failed", exc_info=True)
        return None
    if "facets" not in got:
        return None
    out: dict = {}
    incomplete = set()
    for row in got["facets"].get("release_channel") or []:
        channel = _RECENT_CHANNELS.get(config.channel_family(row.get("term")))
        if not channel:
            continue
        facets = row.get("facets") or {}
        agg = facets.get("cardinality_install_time") or {}
        entry = out.setdefault(channel, {"count": 0, "installs": 0})
        entry["count"] += int(row.get("count") or 0)
        entry["installs"] += int(agg.get("value") or 0)
        # A full facet list may be truncated.
        terms = facets.get("moz_crash_reason")
        if terms is None or len(terms) >= _RECENT_FACETS_SIZE:
            incomplete.add(channel)
            continue
        reasons = entry.setdefault("reasons", {})
        for t in terms:
            term = t.get("term")
            reasons[term] = reasons.get(term, 0) + int(t.get("count") or 0)
    for channel in incomplete:
        out[channel].pop("reasons", None)
    _RECENT_CACHE[key] = out
    return out


def channels_over_floor(recent, product):
    """Return sorted channels meeting their product/channel ``spike.real_installs`` floor."""
    return sorted(ch for ch, row in (recent or {}).items()
                  if (row.get("installs") or 0) >= config.get_spike("real_installs", product, ch))


_ONSET_CACHE: dict = {}


def _socorro_time(when):
    return when.strftime("%Y-%m-%dT%H:%M:%S")


def fetch_channel_onsets(info, hours, baseline_days, asof=None):
    """Return across-build channel counts ending at hour-rounded ``asof`` (default now).

    Count the preceding ``hours`` and find the busiest UTC day in the baseline window.
    Cache by hour; return None for missing inputs or unread query results.
    """
    signature = ((info or {}).get("signature") or "").strip()
    product = (info or {}).get("product")
    if not (hours and baseline_days and signature and product):
        return None
    now = (asof or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    key = (signature, product, int(hours), int(baseline_days), now)
    if key in _ONSET_CACHE:
        return _ONSET_CACHE[key]
    start = now - timedelta(hours=int(hours))
    base = {"signature": "=" + signature, "product": product, "_results_number": 0}
    window, days = {}, {}

    def handler(json, data):
        data.update(json)

    try:
        socorro.SuperSearch(
            params=dict(base, date=[">=" + _socorro_time(start), "<" + _socorro_time(now)],
                        _facets="release_channel",
                        **{"_aggs.release_channel": "_cardinality.install_time"}),
            handler=handler, handlerdata=window).wait()
        socorro.SuperSearch(
            params=dict(base, date=[
                ">=" + _socorro_time(start - timedelta(days=int(baseline_days))),
                "<" + _socorro_time(start)],
                **{"_histogram.date": "release_channel", "_histogram_interval.date": "1d"}),
            handler=handler, handlerdata=days).wait()
    except Exception:
        logger.warning("bug preview: channel onset lookup failed", exc_info=True)
        return None
    # Missing facets are unknown; explicit empty lists mean zero reports.
    if (window.get("errors") or days.get("errors")
            or "release_channel" not in (window.get("facets") or {})
            or "histogram_date" not in (days.get("facets") or {})):
        return None
    out: dict = {}
    for row in window["facets"]["release_channel"]:
        channel = _RECENT_CHANNELS.get(config.channel_family(row.get("term")))
        if not channel:
            continue
        entry = out.setdefault(channel, {"reports": 0, "installs": 0, "busiest_day": 0})
        entry["reports"] += int(row.get("count") or 0)
        entry["installs"] += int((((row.get("facets") or {}).get("cardinality_install_time")
                                   or {}).get("value")) or 0)
    for day in days["facets"]["histogram_date"]:
        per_day: dict = {}
        for row in (day.get("facets") or {}).get("release_channel") or []:
            channel = _RECENT_CHANNELS.get(config.channel_family(row.get("term")))
            if channel:
                per_day[channel] = per_day.get(channel, 0) + int(row.get("count") or 0)
        for channel, count in per_day.items():
            if channel in out:
                out[channel]["busiest_day"] = max(out[channel]["busiest_day"], count)
    _ONSET_CACHE[key] = out
    return out


def meets_onset(reports, installs, busiest_day, rule):
    """Whether a channel clears the volume and rise thresholds."""
    return (reports >= rule["reports"] and installs >= rule["installs"]
            and reports >= rule["ratio"] * busiest_day)


def channels_with_onset(onsets, rule):
    """Return sorted channels meeting the volume and rise thresholds."""
    if not onsets or not rule:
        return []
    return sorted(ch for ch, row in onsets.items() if meets_onset(
        row["reports"], row["installs"], row["busiest_day"], rule))


def recent_onsets(info, recent, rule):
    """Return (counts, rising channels); counts is ``{}`` for skipped queries, ``None`` on failure."""
    if not rule or not any((row.get("installs") or 0) >= rule["installs"]
                           for row in (recent or {}).values()):
        return {}, []
    onsets = fetch_channel_onsets(info, rule["hours"], rule["baseline_days"])
    return onsets, channels_with_onset(onsets, rule)


def build_onset_sentence(onsets, channels, product, rule):
    """Describe each channel's sudden rise, largest first; return ``None`` without one."""
    parts = []
    for ch in sorted(channels, key=lambda c: (-onsets[c]["reports"], c)):
        row = onsets[ch]
        label = "beta/DevEdition" if ch == "beta" and product == "Firefox" else ch
        before = ("none" if not row["busiest_day"] else
                  "at most {} a day".format(row["busiest_day"]))
        parts.append("On {}, this signature has {} crashes (from {} installation{}) in the last "
                     "{} hours, against {} over the previous {} days.".format(
                         label, row["reports"], row["installs"],
                         "" if row["installs"] == 1 else "s", rule["hours"], before,
                         rule["baseline_days"]))
    return " ".join(parts) or None


def _recent_adds(recent, stats, channel):
    """Whether the recent counts cover another channel, or more reports or installations
    than ``stats``."""
    own = config.channel_family(channel)
    stats = stats or {}
    for ch, row in (recent or {}).items():
        if not row.get("count"):
            continue
        more_reports = row["count"] > (stats.get("count") or 0)
        more_installs = (row.get("installs") or 0) > (stats.get("installs") or 0)
        if ch != own or more_reports or more_installs:
            return True
    return False


_STATIC_REASON = re.compile(r"(MOZ_[A-Z_]*(?:ASSERT|CRASH)\w*\(|assertion failed:)")
_DYNAMIC_NUMBERS = (
    (re.compile(r"^\[(\w+(?: \w+)*) \d+,"), r"[\1 #,"),             # process id
    (re.compile(r"\b(?:0x[0-9a-f]+|\d+)(?= bytes\b)", re.I), "#"),  # byte count
    (re.compile(r"\b(a[A-Z]\w* = )-?\d+"), r"\1#"),                 # argument value
    (re.compile(r"\b((?:len|index|length|size) is )\d+"), r"\1#"),  # bounds value
    (re.compile(r"#\d+"), "#"),                                     # object id
    (re.compile(r"\[\d+\]"), "[#]"),                                # bracketed number
    (re.compile(r"(\.\w+):\d+\b"), r"\1:#"),                        # source line
)


def _reason_key(text):
    """Normalize selected numeric fields; preserve assertion and MOZ_CRASH text."""
    text = (text or "").strip()
    if _STATIC_REASON.match(text):
        return text
    for pattern, repl in _DYNAMIC_NUMBERS:
        text = pattern.sub(repl, text)
    return text


def build_recent_channels_sentence(recent, product, days, reason=None):
    """Summarize channel counts, largest first; return ``None`` without reports.

    Include matching-reason counts when known and below the channel total."""
    rows = sorted(((ch, row) for ch, row in (recent or {}).items() if row.get("count")),
                  key=lambda kv: (-kv[1]["count"], kv[0]))
    if not rows:
        return None
    reason_key = _reason_key(reason) if reason else None
    parts = []
    for ch, row in rows:
        count, installs = row["count"], row.get("installs") or 0
        what = "1 crash" if count == 1 else "{} crashes".format(count)
        notes = []
        if count > 1:
            notes.append("from {} installation{}".format(installs, "" if installs == 1 else "s"))
        reasons = row.get("reasons")
        if reason_key is not None and reasons is not None:
            same = sum(n for term, n in reasons.items() if _reason_key(term) == reason_key)
            if same < count:
                notes.append("without this crash reason" if count == 1 else
                             "{} with this crash reason".format(same or "none"))
        if notes:
            what += " ({})".format("; ".join(notes))
        label = "beta/DevEdition" if ch == "beta" and product == "Firefox" else ch
        parts.append("{} on {}".format(what, label))
    listed = parts[0] if len(parts) == 1 else "{} and {}".format(", ".join(parts[:-1]), parts[-1])
    return "In the last {} days, {} has {} with this signature.".format(days, product, listed)


# How far above the crash-population rate a signature's hardware-error share has to be before
# the filed bug mentions it. 2x is a low bar on purpose: this paragraph never suppresses
# anything (`_apply_bit_flip_gate` does that, at bugbot's much higher thresholds), it only tells
# the reader something they would otherwise have to go and measure. Timothy Nikkel, on bug
# 2064600: "I always look for these two things in crash reports."
#
# Reused by `_cpu_spread_sentence` for the CPU-model concentration, against
# `sigage.POPULATION_TOP_CPU_SHARE_MEDIAN` (0.32) rather than against a rate, so that sentence
# appears at a top share >= 0.64 -- 58 of 200 sampled nightly signatures, 29% (measured
# 2026-08-21). Reusing the constant instead of adding a second one is the point: the alternative
# was a fresh tunable with nothing behind it, and this one at least says what the two rates say,
# "twice the population". It suppresses nothing either way.
_HARDWARE_NOTE_LIFT = 2.0


def fresh_origin_days(corroborations, limit):
    """Return the recorded origin age if it qualifies for the floor waiver, else ``None``.

    Shared by the filer and bug comment. Requires ``predates_signature``, a recorded age in
    ``[0, limit]``, and neither ``signature_novelty_unreliable`` nor ``signature_rename_suspected``.
    ``limit`` is ``autofile.fresh_origin_days``; ``0`` or ``None`` disables the waiver.
    This is a filing policy, not proof that the candidate introduced the crash."""
    c = corroborations or {}
    age = c.get("actionable_origin_age") or {}
    days = age.get("days_before_build")
    if not limit or not age.get("predates_signature") or days is None:
        return None
    if c.get("signature_novelty_unreliable") or c.get("signature_rename_suspected"):
        return None
    try:
        days, limit = float(days), float(limit)
    except (TypeError, ValueError):
        return None
    if days < 0 or days > limit:
        return None
    return days


def older_sibling_origin(corroborations):
    """Return the older sibling's signature if this signature has no pre-landing builds."""
    age = (corroborations or {}).get("actionable_origin_age") or {}
    if not age.get("predates_signature"):
        return None
    return (age.get("older_sibling") or {}).get("signature") or None


def _fresh_origin_clause(corroborations, limit):
    """Describe the landing and available first-seen builds, or return ``""`` if ineligible
    or the landing date is missing."""
    days = fresh_origin_days(corroborations, limit)
    if days is None:
        return ""
    landed = ((corroborations or {}).get("actionable_origin_age") or {}).get("landed")
    if not landed:
        return ""
    when = ("less than a day" if days < 1 else "1 day" if days < 2
            else "{:.0f} days".format(days))
    return (", which landed on {} ({} before this build); the available first-seen data "
            "contains no build from before that landing".format(landed, when))


def build_signature_since_note(corroborations, buildid=None):
    """The onset line of an ``actionable`` bug: the fact ``build_signature_age_note`` states,
    said affirmatively. That note says "not new", a true sentence about what the crash is NOT;
    this bug argues only from what the crash IS (Calixte, 2026-09-17: "no need to say what this
    bug isn't"). Same unbounded clock, same rename caveat, ``""`` when nothing is known."""
    from crashclouseau import sigage

    c = corroborations or {}
    buildid = utils.get_buildid(buildid)
    ever = c.get("signature_first_seen_ever")
    age_ever = c.get("signature_age_days_ever")
    drift = c.get("signature_clock_drift_days")
    if c.get("signature_predecessor"):
        # A RENAME (`sigfamily`): the crash's onset is the predecessor's, and the affirmative
        # sentence names both names -- what the reader will search crash-stats for.
        return _signature_rename_since(c, buildid)
    if c.get("signature_rename_suspected") and ever and drift is not None:
        return ("Socorro first recorded this signature in build {} ({}); crash-stats holds "
                "reports of the same crash on builds up to {:.0f} days older than that, under an "
                "earlier name.".format(ever, sigage.buildid_day(ever), abs(drift)))
    if ever and age_ever is not None:
        if str(ever) == str(buildid):
            return "This signature's first report anywhere is in the build above."
        when = ("less than a day" if age_ever < 1
                else "{:.0f} days".format(age_ever))
        return ("This signature has been reported since build {} ({}), {} before the build "
                "above.".format(ever, sigage.buildid_day(ever), when))
    return ""


def build_signature_age_note(corroborations, buildid=None):
    """Describe signature onset from recorded age facts, or return ``""`` if unknown.

    Prefer all-time first-seen data and explain discrepancies with the search window.
    ``buildid`` accepts a build ID or datetime; "the build above" requires an exact match.
    """
    from crashclouseau import sigage

    c = corroborations or {}
    buildid = utils.get_buildid(buildid)
    ever = c.get("signature_first_seen_ever")
    age_ever = c.get("signature_age_days_ever")
    windowed = c.get("signature_first_seen_windowed")
    age_win = c.get("signature_age_days_windowed")
    drift = c.get("signature_clock_drift_days")

    if c.get("signature_predecessor"):
        # THE NAME IS NEW, THE CRASH IS NOT (`sigfamily`): an older name of this crash stopped
        # reporting on the build this one started. Said first, because "This signature is new"
        # followed by the true age is the sentence 2071606's comment 0 should have led with.
        return _signature_rename_note(c, buildid)
    if c.get("signature_rename_suspected") and ever and drift is not None:
        # Never a novelty claim, only ever the withdrawal of one -- see `sigage.age_facts`.
        return ("Socorro first recorded this signature in build {} ({}), but crash-stats holds "
                "reports of it on builds up to {:.0f} days older than that, which means older "
                "crashes were re-signatured onto this name. The name is new; the crash may not "
                "be.".format(ever, sigage.buildid_day(ever), abs(drift)))
    if ever and age_ever is not None:
        note = ("This signature is {}: its first report anywhere is in build {} ({}), {}."
                .format("new" if age_ever <= sigage.NEW_SIGNATURE_DAYS else "not new",
                        ever, sigage.buildid_day(ever),
                        "the build above" if str(ever) == str(buildid)
                        else "less than a day before the build above" if age_ever < 1
                        else "{:.0f} days before the build above".format(age_ever)))
        if age_ever <= sigage.NEW_SIGNATURE_DAYS:
            note += _novelty_caveat(c)
        disagree = drift is not None and drift >= sigage.CLOCK_DISAGREEMENT_DAYS
        if windowed and age_win is not None and disagree:
            note += (" (A 364-day crash-stats search only reaches {}, because Socorro's search "
                     "index keeps about six months — which is why the signature looks much newer "
                     "there.)".format(sigage.buildid_day(windowed)))
        return note
    if windowed and age_win is not None and str(windowed) == str(buildid):
        # No row in `SignatureFirstDate`. Two plain facts and a hedge, rather than an inference:
        # the table has no row mainly when a signature is newer than the daily cron that fills it
        # (measured: 7.6% of dossiers analyse a crash within an hour of its signature's first
        # report ever) or when the signature has only ever produced one report.
        return ("Crash-stats has no report of this signature on any earlier build, and Socorro's "
                "all-time signature index has no entry for it yet — as far as we can tell it is "
                "new with this build.")
    return ""


def _predecessor_clause(c):
    """``since build B (day) the crash previously reported as `P` reports under it (change)``,
    the shared core of the two rename sentences, off the recorded family facts."""
    from crashclouseau import sigage

    p = c.get("signature_predecessor")
    build = c.get("signature_handoff_build")
    since = ("since build {} ({}) ".format(build, sigage.buildid_day(build)) if build else "")
    change = c.get("signature_predecessor_change") or ""
    return "{}the crash previously reported as `{}` reports under it{}".format(
        since, p, " ({})".format(change) if change else "")


def _rename_discriminators(c):
    """The catch-all and the date-alignment sentences, when the facts carry them."""
    from crashclouseau import sigage

    out = ""
    fan_in = int(c.get("signature_fan_in") or 0)
    others = [s for s in (c.get("signature_predecessors") or [])
              if s != c.get("signature_predecessor")]
    if fan_in >= 2:
        fix = ("symbols for that module or a Socorro skip-list entry"
               if c.get("signature_handoff_alignment") == "date"
               else "a Socorro skip-list entry for that frame")
        out += (" This name absorbed {} previously distinct signatures{}, so it is a catch-all "
                "minted by a generic frame; the durable fix is {}, not a crash bug.".format(
                    fan_in, " ({})".format(", ".join("`{}`".format(s) for s in others[:3]))
                    if others else "", fix))
    elif others:
        out += " Other spellings of the old name stopped on the same build: {}.".format(
            ", ".join("`{}`".format(s) for s in others[:3]))
    alignment = c.get("signature_handoff_alignment")
    build = c.get("signature_handoff_build")
    if alignment == "date":
        out += (" The old name stopped on every live build at once{}, which is what a Socorro "
                "skip-list change or a symbol gap does, not a code change.".format(
                    " on {}".format(sigage.buildid_day(build)) if build else ""))
    elif alignment == "build":
        out += " The old name kept reporting on older builds afterwards, so a change in this build renamed it."
    return out


def _signature_rename_note(c, buildid=None):
    """The age note of a RENAMED signature: not new, what it was called, since when, and how
    old the crash really is (`sigfamily`; bug 2071606, whose comment 0 said "renamed form of a
    longstanding SpiderMonkey OOM abort" and whose title said "new")."""
    from crashclouseau import sigage

    p = c.get("signature_predecessor")
    note = "This signature is a new NAME for an older crash: {}.".format(_predecessor_clause(c))
    before, after = c.get("signature_predecessor_before"), c.get("signature_predecessor_after")
    if before is not None and after is not None:
        note += (" `{}` had {} reports on the builds of the 28 days before and {} since."
                 .format(p, before, after))
    ever = c.get("signature_predecessor_first_seen_ever") or c.get("signature_family_first_seen_ever")
    if ever:
        age = sigage.signature_age_days(ever, buildid) if buildid else None
        note += " `{}` was first recorded in build {} ({}){}.".format(
            p, ever, sigage.buildid_day(ever),
            ", {:.0f} days before the build above".format(age) if age is not None and age >= 1
            else "")
    return note + _rename_discriminators(c)


def _signature_rename_since(c, buildid=None):
    """The onset line of an `actionable` bug on a RENAMED signature, said affirmatively."""
    from crashclouseau import sigage

    p = c.get("signature_predecessor")
    ever = c.get("signature_predecessor_first_seen_ever") or c.get("signature_family_first_seen_ever")
    build = c.get("signature_handoff_build")
    if ever:
        head = "This crash has been reported since build {} ({}), under the signature `{}`".format(
            ever, sigage.buildid_day(ever), p)
    else:
        head = "This crash was reported under the signature `{}`".format(p)
    if build:
        head += " until build {} ({}) and under the signature above since".format(
            build, sigage.buildid_day(build))
    else:
        head += " before it took the signature above"
    change = c.get("signature_predecessor_change") or ""
    return head + (" ({})".format(change) if change else "") + "." + _rename_discriminators(c)


def _novelty_caveat(c):
    """The sentence(s) that take "new" back when the NAME's age is not the crash's, or ``""``.

    ``signature_novelty_unreliable`` (``sigage.novelty_facts``) names the reason. Bug 2070554
    said "This signature is new: its first report anywhere is in build 20260903215306" about a
    name minted by a Windows update's symbol gap four days into 155.0.1's life; a reader with the
    two facts below would not have needed Ryan's comment 1 to see it."""
    reasons = str(c.get("signature_novelty_unreliable") or "").split(",")
    out = ""
    if "predecessor_handoff" in reasons and c.get("signature_predecessor"):
        out += " The name is new because the crash was renamed: {}.".format(_predecessor_clause(c))
    mods = c.get("signature_module_frames") or []
    if "module_frames" in reasons and mods:
        out += (" The name is not a reliable clock, though: it carries unsymbolicated module "
                "frames ({}), which Socorro writes only when it lacks that module's symbols — "
                "typically for a few days after an OS update — so the name's first appearance "
                "dates a symbol gap, and the same crash is likely older under a symbolicated "
                "name.".format(", ".join("`{}`".format(m) for m in mods)))
    if "late_first_report" in reasons and c.get("signature_first_report_date"):
        share = c.get("version_reports_before_first_report")
        lag = c.get("signature_first_report_lag_days")
        out += (" It did not appear with the build either: its first report is dated {}{}{}, so "
                "whatever started it changed on that date rather than in the build.".format(
                    c["signature_first_report_date"],
                    ", {} day{} after this version began reporting".format(
                        lag, "" if lag == 1 else "s") if lag is not None else "",
                    ", when {:.0f}% of the version's crash reports had already arrived".format(
                        100.0 * share) if share is not None else ""))
    return out


def build_stale_signature_note(corroborations):
    """One sentence saying the signature's onset runs AGAINST the changeset below, or ``""``.

    `build_signature_age_note` above says how old the signature is. This says what that number
    was USED for: ``_apply_signature_age_gate`` compared the signature's first report against the
    CANDIDATE's landing date, found the crash older, and lowered our own confidence one rung for
    it. Until this, that comparison had ONE writer and ZERO readers outside tests —
    ``stale_signature_clamped`` reached no prompt, no chip and no bug comment.

    THE PAIR IS THE POINT. A lead clamped for 202 days of staleness and then re-inflated by the
    blind second opinion ships at p_worth 0.7234, byte-identical to a clean rung-70 lead, and the
    recipient is told neither half — not that the timing evidence ran against the changeset, nor
    that the confidence they are reading rests on an independent blind agreement rather than on
    the first analysis. That is the bug-2065373 lesson (:jstutte, 2026-08-21): every claim he
    corrected was checkable against something the run already held and printed nowhere.

    SAYING IT IS NOT A REASON TO WITHHOLD THE REPORT, and the sentence must not read like one. Of
    the 11 stale filings of 2026-08, 4 were acted on (36%) against 9 of 39 fresh ones (23%), and
    bug 2062219 — 202.5 days stale, clamped, re-inflated, filed at 97% — is a topcrash, RESOLVED
    FIXED, with ``regressed_by`` set by :dveditz to exactly the bug of the changeset Clouseau
    named.

    WHAT IT MUST NOT SAY: "this changeset is not the cause", and the claim is scoped to the
    SIGNATURE for a measured reason rather than a stylistic one. The SAME POST that carries this
    paragraph sets ``regressed_by=[the candidate's bug]`` and ``keywords=[crash, regression]``
    whenever the candidate came from the build's pushlog window (``build_bug_preview``,
    report_bug.py:1328/1341) — so a sentence saying the changeset "cannot be what INTRODUCED this
    crash" contradicts our own structured field inside one filing, and on the counter-example it
    contradicts the human too: on bug 2062219 :dveditz kept the ``regressed_by`` we asserted and
    renamed the bug "(regression from bug 2043000)". SIGNATURE REUSE is why the gate downweights
    instead of abstaining — an old signature can acquire a new cause, and a rare crash can be
    made frequent by a change that did not create it. Landing late disproves the ORIGIN OF THE
    SIGNATURE, not relevance and not causation for this report, so the note states the dates and
    leaves the call to the reader, in the same voice as the crashstack.html chip.

    Three shapes, because all three get filed: flagged-only (strong-evidence is flagged and not
    moved), clamped, and clamped-then-restored. Rounds the gap the same way the chip does
    (half-to-even) so the two surfaces never print different numbers for one fact. Costs nothing:
    ``_apply_signature_age_gate`` already put every value in ``corroborations``."""
    c = corroborations or {}
    days = c.get("candidate_landed_after_first_seen_days")
    if not c.get("stale_signature") or days is None:
        return ""
    # NAME THE BUILD the gap was measured from. The paragraph immediately above this one
    # (`build_signature_age_note`) prints an age from ``signature_first_seen_ever``, Socorro's
    # all-time table; this gate measures from ``signature_first_seen_buildid``, the 364-day
    # SuperSearch answer, and the two are DOCUMENTED as disagreeing (`sigage.age_facts`,
    # `signature_clock_drift_days`, and the measured "five of the seven dossiers whose windowed
    # clock said 0 days old sat on signatures 1098 to 2255 days old" in the note above). Without
    # the buildid the filed bug prints two unexplained day counts a paragraph apart -- "3207 days
    # before the build above" and "202 days before the changeset" -- for what a reader takes to
    # be one fact. The crashstack chip already names the build for exactly this reason.
    seen = c.get("signature_first_seen_buildid")
    where = " in build {},".format(seen) if seen else ""
    if c.get("stale_signature_family_clock"):
        # The gap was measured from the PREDECESSOR's first build (`sigfamily`, the family clock
        # in `_apply_signature_age_gate`): name it, or the reader looks the build up under this
        # signature and finds nothing.
        where = " under its earlier name `{}`{}".format(c["stale_signature_family_clock"], where)
    note = (
        "Timing check: this signature was already being reported{} {:.0f} days before the "
        "changeset named below landed, so that changeset cannot be what INTRODUCED this "
        "SIGNATURE. It may still be relevant, and it may still be the cause of the crash in "
        "this particular report — an old signature can acquire a new cause, and a rare crash "
        "can be made frequent by a change that did not create it — but the signature's own "
        "history is not evidence that it is.".format(where, days)
    )
    if not c.get("stale_signature_clamped"):
        return note
    if c.get("second_opinion_boosted"):
        return note + (
            " Clouseau lowered its own confidence one step for that, and then put it back: an "
            "independent blind re-analysis, given none of the reasoning above, still agreed the "
            "changeset can cause this crash. The confidence stated below is that restored one.")
    return note + " Clouseau lowered its own confidence one step for that."


def _recent_nimbus_recipes(corroborations):
    """Nimbus recipes close enough to onset to mention or route a needinfo request."""
    onset = (corroborations or {}).get("nimbus_onset") or {}
    limit = 60 * config.get_agent_nimbus_onset()["note_hours"]
    return [r for r in onset.get("recipes") or []
            if r.get("minutes_before") is not None and r["minutes_before"] <= limit]


def build_nimbus_onset_note(corroborations):
    """Format recent Nimbus matches for the bug comment, or return an empty string."""
    from crashclouseau import nimbus

    rows = []
    for r in _recent_nimbus_recipes(corroborations):
        published = (r.get("published") or "")[:16].replace("T", " ")
        if not r.get("slug") or not published:
            continue
        prefs = r.get("prefs") or []
        sets = " (sets {})".format(", ".join("`{}`".format(p) for p in prefs)) if prefs else ""
        rows.append(
            "- {} [`{}`]({}) went live on {} UTC, {} before the first report. Feature {}{} "
            "shares {} with the top of the stack.".format(
                "Rollout" if r.get("rollout") else "Experiment", r["slug"],
                nimbus.SUMMARY_URL.format(r["slug"]), published,
                nimbus.gap_phrase(r["minutes_before"]),
                ", ".join("`{}`".format(f) for f in r.get("features") or []) or "(unknown)",
                sets, ", ".join("`{}`".format(t) for t in r.get("shared") or [])))
    if not rows:
        return ""
    head = "Nimbus recipes that went live shortly before this signature's first report:"
    tail = "Publication timing and shared terms alone do not establish causation."
    return "\n".join([head, *rows, tail])


def build_trend_note(corroborations):
    """"The rate went up Nx" — the sentence that IS the deliverable for this class, or ``None``.

    :aryx filed bug 2063336 with one line — "single digit crashes per version to 14 reports from 14
    installs of Firefox 155.0a1" — and baku fixed it five days later. No regressor was ever named,
    and none was needed: among the human-filed bugs on signatures that were ALREADY crashing,
    **15 of the 32 fixes (47%) named no regressor at all**, against 36 of 56 in the new-signature
    class. So on this class the observation is not the preamble to the finding, it is the finding,
    and it has to survive a report that names no changeset.

    Normalised for the channel's daily installation count, and INSTALLATIONS rather than reports,
    because a reader who checks will otherwise be right to object: nightly's distinct installs per
    day fell ~45% between June and August 2026, and one machine has produced 81,843 of 86,196
    reports in a past measurement here.

    No score, no p-value, no "statistically significant" — `sigtrend.tail_score` is an ordering
    statistic that is anti-conservative by orders of magnitude, and a bug comment is the last place
    to launder that into a confidence claim. Two counts and a ratio.

    Costs nothing: ``_record_signature_trend_facts`` already put this in ``corroborations``."""
    from crashclouseau import sigtrend

    c = corroborations or {}
    # Read LITERALLY, one `.get` per key, rather than by prefix. A comprehension over
    # `startswith("signature_trend_")` is invisible to the registry scanner in
    # tests/test_corroboration_registry.py, which is how five `sigage` keys sat live in prod
    # dossiers and undeclared for weeks. It also documents exactly what this note depends on.
    facts = {
        "signature_trend_installs": c.get("signature_trend_installs"),
        "signature_trend_reports": c.get("signature_trend_reports"),
        "signature_trend_expected_installs": c.get("signature_trend_expected_installs"),
        "signature_trend_ratio": c.get("signature_trend_ratio"),
        "signature_trend_window_days": c.get("signature_trend_window_days"),
        "signature_trend_baseline_days": c.get("signature_trend_baseline_days"),
    }
    if not sigtrend.is_rising(facts):
        return None
    # One arithmetic and one sentence, shared with the crash brief: the prose around them differs
    # between a model and a human, the numbers must not.
    sentence = sigtrend.describe(facts)
    if not sentence:
        return None
    return "Crash rate for this signature has risen: " + sentence


def build_hardware_note(corroborations, channel=None, product=None):
    """One paragraph on how much of this signature is hardware error, or ``""``.

    WHAT BUG 2064600 SHOULD HAVE SAID. We filed a display-list crash at 97% worth-investigating;
    Timothy Nikkel answered twenty minutes later with two facts about the signature that we had
    not looked up and he checks by hand every time — 50% of its crashes carry a bit-flip
    probability, and many of the rest are on the known-defective Raptor Lake CPU. Both were a
    single Socorro aggregation away, and printing them is worth more than the paragraph costs:
    it is the first thing the recipient will want to know, and if we are wrong about the crash
    it is also the fastest route to finding that out.

    Costs NOTHING to produce. ``_apply_bit_flip_gate`` already measured all of this and left it
    in ``corroborations`` (see ``sigage.hardware_noise``); a bug that gets filed at all is by
    construction one whose shares were UNDER the suppression thresholds, so this is the residual
    doubt rather than a contradiction of the filing.

    Says explicitly whether THIS report is implicated, because that is the distinction the
    numbers otherwise hide and the one that decides what the reader should do next: on bug
    2064600 the signature was mostly hardware — 60% bit flips and 20% Raptor Lake on Firefox
    nightly, re-measured 2026-08-21 over 5 reports — and the triaged report was clean, which is
    precisely the case Nikkel called "the next step". (The 71% quoted here before came from all
    products and all channels over 180 days, 29.3% + 42.6% of 331 reports: the denominator
    `sigage.hardware_noise` refuses, because it suppresses bug 2062219, FIXED.)

    THE CPU-MODEL SPREAD rides in the same paragraph when it clears `_HARDWARE_NOTE_LIFT`, so
    the human reads the number the crash brief gave the model (`triage._cpu_spread_line`). On
    bug 2065373 it is the WHOLE note — 58 of 58 reports on one AMD model, `broken_cpu_rate` 0.0,
    no bit flip — which is why it has to be able to stand alone: the signature's only unusual
    property is the one nothing else printed."""
    c = corroborations or {}
    sample = c.get("signature_hardware_sample")
    flip = c.get("signature_bit_flip_rate")
    cpu = c.get("signature_broken_cpu_rate")
    all_channels = _all_channel_raptor_note(c, product)
    if not sample or (flip is None and cpu is None):
        return all_channels
    from crashclouseau import sigage

    parts = []
    # THE POPULATION IS THE CRASH'S OWN CHANNEL'S, and the LIFT is measured against it: beta
    # runs 6.75% / 5.82% against nightly's 2.55% / 4.15%, so a beta signature at 6% is ORDINARY
    # and nightly's denominator would have published it as 2.6x the population in a bug comment.
    # An unmeasured population says nothing at all rather than borrowing nightly's -- this whole
    # paragraph exists to tell a reviewer the crash may be hardware, and a wrong denominator
    # there is the `hardware-noise-denominator` mistake with a Bugzilla comment attached.
    pop_flip = sigage.population_bit_flip_rate(channel, product)
    pop_cpu = sigage.population_broken_cpu_rate(channel, product)
    pop_name = sigage.population_label(channel, product)
    if flip is not None and pop_flip is not None and flip >= _HARDWARE_NOTE_LIFT * pop_flip:
        parts.append("{:.0f}% carry a possible-bit-flip annotation{} ({} population: "
                     "{:.0f}%)".format(100 * flip, sigage.flip_discount_phrase(
                         c.get("signature_bit_flip_aligned"), c.get("signature_bit_flip_shared")),
                     pop_name, 100 * pop_flip))
    if cpu is not None and pop_cpu is not None and cpu >= _HARDWARE_NOTE_LIFT * pop_cpu:
        parts.append(f"{cpu:.0%} come from the known-buggy Intel Raptor Lake "
                     f"({sigage.RAPTOR_LAKE_CPU}, bug {sigage.RAPTOR_LAKE_META}; "
                     f"{pop_name} population: {pop_cpu:.0%})")
    # Whether the crash we actually analysed is one of the suspect ones. Both flags are recorded
    # for every verdict, so an absent one means "not established" and is left unsaid.
    cpu_known = "report_on_broken_cpu" in c
    clean = cpu_known and not c["report_on_broken_cpu"]
    clean = clean and c.get("possible_bit_flip_confidence") is None
    tail = (" The report analysed above is not one of them — it has no bit-flip annotation and "
            "did not come from one of those CPUs — so if this signature is worth anything, it "
            "is worth it on crashes like that one." if clean else "")
    note = ""
    if parts:
        note = ("Hardware-error share of this signature: of its {} reports on this channel over "
                "the last year, {}.{}".format(sample, "; and ".join(parts), tail))
    spread = _cpu_spread_sentence(c, channel, product)
    return " ".join(s for s in (note, all_channels, spread) if s)


def _all_channel_raptor_note(corroborations, product):
    from crashclouseau import sigage

    note = sigage.all_channel_raptor_sentence(
        corroborations.get("signature_broken_cpu_reports_all_channels"),
        corroborations.get("signature_hardware_sample_all_channels"), product)
    if note and "report_on_broken_cpu" in corroborations:
        note += (" The report analysed above is one of them."
                 if corroborations["report_on_broken_cpu"]
                 else " The report analysed above is not one of them.")
    return note


def _cpu_spread_sentence(corroborations, channel=None, product=None):
    """The CPU-model concentration for the filed bug, when it is unusual, or ``""``.

    THE SAME NUMBER THE CRASH BRIEF GAVE THE MODEL (`triage._cpu_spread_line`), stated with the
    same 0.32 population median, because a bug comment and a prompt disagreeing about a figure
    is how a reviewer stops trusting both. :jstutte asked for exactly this on bug 2065373 —
    "could clouseau do some OS / install distribution checks on the socorro data?" — after a
    filing whose 58 reports all came from one AMD model and whose comment 0 said nothing about
    it.

    A SCOPE HINT, NEVER AN ACCUSATION, and the wording is the whole safeguard: 13% of nightly
    signatures sit on a single model, and of the 20 one-model signatures with >=20 reports in
    the background sample 8 carry a real Firefox bug. Every attempt to turn this into a
    suppression threshold ate a FIXED filing (`orchestrator._signature_is_mostly_hardware`), so
    the sentence has to carry its base rate or it becomes that suppressor in the reader's head.

    AND IT SAYS NOTHING UNDER `sigage.POPULATION_TOP_CPU_SHARE_MIN_REPORTS`. Unlike the two rate
    sentences this one has no sample floor of its own, and without one it would print on almost
    every filing for free: a one-report signature has one `cpu_info` string, so its share is
    1.00 by construction and clears any lift. Of the 27 filings among the canary's 52 whose
    share clears `_HARDWARE_NOTE_LIFT`, 19 have fewer than 5 reports and 17 have exactly one
    (measured 2026-08-21) -- so the floor is the difference between a fact about the population
    and a sentence in every bug comment saying 100% of one report is one model."""
    from crashclouseau import sigage

    c = corroborations or {}
    share = c.get("signature_top_cpu_share")
    seen = c.get("signature_cpu_reports")
    terms = c.get("signature_cpu_terms")
    if share is None or not seen or not terms:
        return ""
    if seen < sigage.POPULATION_TOP_CPU_SHARE_MIN_REPORTS:
        return ""
    # SILENT WHERE THE MEDIAN IS UNMEASURED. 0.32 is 200 Firefox-NIGHTLY signatures; there is no
    # beta equivalent, and both halves of this sentence are the comparison -- the lift that
    # decides whether to print at all, and the "the median signature sits at N%" clause. With no
    # median there is no claim to make, so the note is omitted rather than published against the
    # wrong population.
    median = sigage.population_top_cpu_share_median(channel, product)
    if median is None or share < _HARDWARE_NOTE_LIFT * median:
        return ""
    return ("CPU-model spread: {:.0f}% of the {} reports that carry a cpu_info string are on "
            "{}{}. The median {} signature sits at {:.0f}% and 13% of them are on "
            "a single model, so this is a hint about SCOPE — a driver, a distribution, an "
            "instruction set — and not a hardware verdict.".format(
                100 * share, seen, c.get("signature_top_cpu_term") or "one model",
                ", the only model seen" if terms == 1
                else ", one of {} models seen".format(terms),
                sigage.population_label(channel, product), 100 * median))


def build_exposer_note(corroborations):
    """One paragraph saying the fault address is freed/poisoned memory and the changeset below
    may only have EXPOSED an older defect, or ``""``.

    ``_classify_exposer`` has written ``exposer_suspected`` / ``exposer_signals`` /
    ``exposer_strong`` onto every dossier since 2026-07-22 and NOTHING has ever read them: not a
    prompt, not a bug comment, and not the UI either — ``crashstack.html`` renders 16 named
    corroboration keys and ``exposer_*`` is not among them, so they only ever rode the persisted
    JSONB. This is the first thing the recipient of a poison-fault filing needs, and it costs
    nothing: the classifier already measured it.

    IT IS THE HALF THAT SURVIVES THE RUNG CHANGE. ``_classify_exposer`` used to answer a poison
    fault by clamping the verdict to ``medium`` (50), under ``autofile.min_confidence`` (70) —
    a silent suppression. It now lands ON that floor, so these crashes become ELIGIBLE to be
    filed (the stale-signature, absent-thread, backout and hardware gates below it can each
    still take the rung away), and the honesty that used to live in the clamp has to live in
    the text instead.
    spike/STRATEGY_REPORT.md:146 asked for exactly that pairing: "never auto-upgrade a
    proximity hit to 'culprit' when exposer corroborators fire — emit `lead` + needinfo the
    owner".

    GATED ON ``exposer_strong``, NOT ON ``exposer_suspected``, and that is the whole scope of
    it. The strong signal is the poison fault address: it has in-tree provenance
    (``orchestrator._POISON_BYTES``) and a measured base rate — 2,971 of 158,285 nightly
    reports with a parseable address over 89 days, 1.88%. The WEAK signals that also set
    ``exposer_suspected`` — ``failure_class=uaf``, a PHC free stack, a ``data_flow.operation``
    of free/uaf — are true of essentially every lifetime crash we file on, so keying the note
    on them would print a hedge paragraph onto filings where nothing specific was measured.

    WHAT IT MUST NOT SAY, and does not: that the changeset is innocent. Of the 289-bug study's
    86 exposers, 84 (98%) carry an accepted ``regressed_by``, against 196/203 (97%) for its
    non-exposers, so nominating an exposer is the accepted answer — and four of the five study
    bugs whose evidence quotes a poison literal (2000421, 1991950, 1980730, 2000425) are not
    exposers at all, but genuine regressors that happen to crash on freed memory. Hence a
    paragraph that asks the reader to PLACE the changeset, never one that apologises for it."""
    c = corroborations or {}
    if not c.get("exposer_strong"):
        return ""
    addr = ""
    for signal in c.get("exposer_signals") or []:
        for token in str(signal).split():
            if token.startswith("0x"):
                addr = token
                break
        if addr:
            break
    return (
        "The fault address{} is a run of one poison byte — the fill a freed or "
        "never-initialised allocation is stamped with — so this is a use-after-free or an "
        "uninitialised read, and the lifetime bug behind it may be older than the changeset "
        "below. Worth deciding which: did that changeset INTRODUCE the defect, or only EXPOSE "
        "it by changing timing, ordering or allocation? Both are useful answers, and an "
        "exposer is still recorded as `regressed_by`.".format(" " + addr if addr else "")
    )


_MAX_AWAITED_FRAMES = 12
_MAX_BUCKET_TITLE = 200


def build_awaited_work_block(corroborations, max_frames=_MAX_AWAITED_FRAMES):
    """The stack of the thread the hung main thread is WAITING FOR, fenced, or ``None``.

    The half of a shutdown-hang bug its reader actually wants. The main thread's frames above
    it are the signature -- the same wait in every report under it -- and what :jstutte buckets
    by hand is what the awaited pool thread is doing (bug 1866944 comment 30, and the two bucket
    bugs he wrote from our reports, 2071528 and 2073426). Bug 2073349 printed ten frames of the
    wait and not one of thread 25's; this prints the awaited thread from the deterministic
    ``hang_awaited_work`` record the orchestrator stamped from the same minidump."""
    work = (corroborations or {}).get("hang_awaited_work") or {}
    thread = work.get("thread") or {}
    if not thread.get("frames"):
        return _main_subject_block(work, max_frames)
    from crashclouseau import hang

    what = work.get("name") or ("the thread pool" if work.get("kind") == "pool" else "it")
    notes = []
    others = (work.get("busy") or 1) - 1
    if others > 0:
        notes.append("{} other busy {} thread{}".format(others, what, "" if others == 1 else "s"))
    if work.get("idle"):
        notes.append("{} idle".format(work["idle"]))
    head = "The thread the main thread is waiting for -- thread {} `{}`{}:".format(
        thread.get("index"), thread.get("name") or "unnamed",
        " ({})".format(", ".join(notes)) if notes else "")
    return (head + "\n" + _fenced(hang.frames_text(thread["frames"], max_frames))
            + _unreliable_note(thread, max_frames))


def _unreliable_note(thread, max_frames):
    """A line naming the printed frames recovered by stack scanning, or ``""``."""
    shown = {f.get("stackpos") for f in (thread.get("frames") or [])[:max_frames]}
    positions = sorted(p for p in thread.get("unreliable") or [] if p in shown)
    if not positions:
        return ""
    runs = []
    for p in positions:
        if runs and p == runs[-1][1] + 1:
            runs[-1][1] = p
        else:
            runs.append([p, p])
    spans = ", ".join(str(a) if a == b else "{}-{}".format(a, b) for a, b in runs)
    if len(positions) == 1:
        text = "Frame {} is unreliable: the stack walker fell back to scanning the stack there, " \
               "so it may not be a real call."
    else:
        text = "Frames {} are unreliable: the stack walker fell back to scanning the stack " \
               "there, so they may not be real calls."
    return "\n" + text.format(spans)


def _main_subject_block(work, max_frames):
    """Describe an exited awaited thread or sampled main-thread work, or return ``None``."""
    exited = work.get("exited_thread") or {}
    main = work.get("main") or {}
    if exited.get("frames"):
        from crashclouseau import hang

        text = ("The thread the main thread is waiting for -- thread {} `{}` -- has finished "
                "its run loop. Its Windows NSPR stack is waiting to be joined, so the join has "
                "not completed:\n{}".format(
                    exited.get("index"), exited.get("name") or "unnamed",
                    _fenced(hang.frames_text(exited["frames"], max_frames))))
        text += _unreliable_note(exited, max_frames)
        if main.get("work"):
            text += ("\n\nThe main thread was not parked at sample time: the frames above show "
                     "code running inside `{}`.".format(
                         main.get("machinery") or "the shutdown machinery"))
        return text
    if main.get("work"):
        return ("The main thread is not parked in a wait: the frames above are live code the "
                "watchdog sampled during `{}`. They are an investigation lead; one sample does "
                "not prove which frame consumed the timeout.".format(
                    main.get("machinery") or "the shutdown machinery"))
    return None


_PROCESS_IMPACT = {
    "parent": "The parent process crashes, so the whole browser closes.",
    "content": "A content process crashes; the tabs it hosts show a crash page.",
}
_PROCESS_NAMES = {"gpu": "GPU", "rdd": "RDD", "gmplugin": "GMP plugin"}


def build_impact_section(details, verdict):
    """Render process impact, check scope and behavior without the check; ``None`` if empty."""
    details = details or {}
    process = str(details.get("process_type") or "").strip().lower()
    parts = []
    if process in _PROCESS_IMPACT:
        parts.append(_PROCESS_IMPACT[process])
    elif process:
        parts.append("The {} process crashes.".format(_PROCESS_NAMES.get(process, process)))
    scope = compiled_out.check_build_scope(details.get("moz_crash_reason"))
    if scope:
        parts.append(scope + ".")
    without = str((verdict or {}).get("without_check") or "").strip()
    if without:
        parts.append(utils.tag_code_fences(without))
    return "**Impact**\n\n" + " ".join(parts) if parts else None


def build_fix_sections(verdict):
    """Render supplied fixes and confirmation steps, or return ``None``."""
    v = verdict or {}
    out = []
    fixes = [str(f).strip() for f in v.get("fixes") or [] if str(f or "").strip()]
    if fixes:
        out.append("**Possible fixes**\n\n" + "\n".join(
            _list_item(utils.tag_code_fences(f)) for f in fixes))
    confirm = str(v.get("confirm") or "").strip()
    if confirm:
        out.append("**How to confirm**\n\n" + utils.tag_code_fences(confirm))
    return "\n\n".join(out) or None


def _list_item(text):
    """Prefix a bullet and indent nonblank continuation lines by two spaces."""
    first, *rest = text.split("\n")
    return "\n".join(["- " + first] + ["  " + ln if ln.strip() else "" for ln in rest])


def _first_sentence(text, limit=150):
    """Build a title from the first paragraph, stripping backticks and link destinations."""
    text = re.split(r"\n\s*\n", str(text or "").strip(), maxsplit=1)[0]
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = " ".join(text.replace("`", "").split())
    if not text:
        return ""
    m = re.search(r"[.;:]\s+(?=[A-Z`(])|\.$", text)
    if m and m.start() >= 20:
        text = text[:m.start()]
    text = text.rstrip(".")
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0]
        text = (cut if len(cut) >= 20 else text[:limit]).rstrip(",;:.- ") + "..."
    return text


def bucket_title(dossier):
    """Return a bucket-bug title, or ``""`` when the dossier cannot name the bucket.

    Actionable buckets use only the deterministic awaited-work title. Other verdicts retain the
    historical model-title, awaited-work and claim fallbacks."""
    d = dossier or {}
    v = d.get("verdict") or {}
    work = (d.get("corroborations") or {}).get("hang_awaited_work") or {}
    if v.get("decision") == "actionable":
        return str(work.get("title") or "")[:_MAX_BUCKET_TITLE]
    title = " ".join(str(v.get("title") or "").split())
    if title:
        return title[:_MAX_BUCKET_TITLE]
    if work.get("title"):
        return str(work["title"])[:_MAX_BUCKET_TITLE]
    for claim in (v.get("mechanism"), v.get("consistency")):
        sentence = _first_sentence(((claim or {}).get("statement") or ""))
        if len(sentence) >= 20:
            return sentence[:_MAX_BUCKET_TITLE]
    return ""


_RELATED_LEAD = " Other causes under the tracker mention the same code in "
_RELATED_TAIL = " A fix there may cover those causes too."
_RELATED_RE = re.compile(re.escape(_RELATED_LEAD) + r".*?" + re.escape(_RELATED_TAIL))


def strip_related_causes(text):
    """*text* without the related-causes sentences ``build_bucket_opener`` writes."""
    return _RELATED_RE.sub("", str(text or ""))


def build_bucket_opener(meta_bugs, signature, related=None):
    """The first line of a bucket bug: which tracker holds the signature and why this bug does
    not carry it. Jens's own opener on 2073426 reads "Bucket of bug 1866944, filed without
    signatures."; ours says the same and names the signature so the bug is still findable by
    text. Replaces the note that used to say "Filed here instead; please add it to the
    tracker if it belongs" -- the filer now blocks the tracker itself.

    ``related`` contains tracker dependents and the work symbols they mention."""
    ids = [int(b["id"]) for b in (meta_bugs or []) if (b or {}).get("id")]
    if not ids:
        return ""
    sig = (signature or "").strip()
    text = (
        "Bucket of {}, filed without the signature: {} the [meta] tracker holding "
        "`[@ {}]`, and every cause of that main-thread wait shares the signature, so a bug "
        "carrying it would claim them all. This bug blocks the tracker and is about the one "
        "cause below."
    ).format(", ".join("bug {}".format(i) for i in ids),
             "that is" if len(ids) == 1 else "those are", sig)
    if related:
        causes = ", ".join(
            "bug {} ({})".format(row["bug"], ", ".join("`{}`".format(s) for s in row["via"]))
            for row in related)
        text += _RELATED_LEAD + "{}.".format(causes) + _RELATED_TAIL
    return text


def build_actionable_comment(uuid_info, stack, dossier, details=None, stats=None, first=True,
                             version=None, needinfo=None, author_display=None,
                             max_frames=_MAX_PREVIEW_FRAMES, bucket_opener=None,
                             fresh_limit=None, stale_since=None, stale_bug=None,
                             recent_note=None, different_defect=None):
    """Build an actionable bug comment without a regressor claim.

    ``stale_since`` adds the activity date from ``_bug_activity`` and uses the comment footer.
    ``stale_bug`` identifies the current bug for origin wording.

    Publish the mechanism and optional filing sections. Omit consistency, skeptic and dissent;
    render age and volume from deterministic data."""
    uuid = (uuid_info or {}).get("uuid", "")
    channel = (uuid_info or {}).get("channel")
    info = dict(uuid_info or {})
    if version:
        info["version"] = version
    verdict = (dossier or {}).get("verdict") or {}
    candidate = (dossier or {}).get("candidate") or {}
    corroborations = (dossier or {}).get("corroborations") or {}
    mechanism = ((verdict.get("mechanism") or {}).get("statement") or "").strip()
    facts = [_list_item(utils.tag_code_fences(mechanism))] if mechanism else []
    if candidate.get("node"):
        link = changeset_links(candidate["node"], channel, candidate.get("git_commit") or "")
        own = bool(stale_bug) and str(candidate.get("bug") or "") == str(stale_bug)
        if candidate.get("bug") and not own:
            link += " (bug {})".format(candidate["bug"])
        who = author_display or _candidate_author(candidate)
        if who:
            link += " by {}".format(who)
        origin = corroborations.get("hang_awaited_origin") or {}
        age = corroborations.get("actionable_origin_age") or {}
        older = older_sibling_origin(corroborations)
        prior_reports = None
        if age.get("predates_signature") is False:
            prior_reports = "this signature is also reported"
        elif older:
            prior_reports = "`[@ {}]`, which shares frames with this signature, is reported".format(older)
        if origin.get("node") and str(origin["node"])[:12].lower() == str(
                candidate["node"])[:12].lower():
            # A hang bucket is routed by the blame of the awaited work's frame, and blame is
            # "last changed by", not "comes from": on vendored code it is the vendor bump.
            where = "`{}`".format(origin["function"]) if origin.get("function") else "its frame"
            if origin.get("path"):
                at = ":{}".format(origin["line"]) if origin.get("line") else ""
                where += " ({}{})".format(origin["path"], at)
            subject = ("The code the main thread was running" if origin.get("source") == "main"
                       else "The work the main thread waits for")
            facts.append("- {} -- {} -- was last changed by {}."
                         .format(subject, where, link))
        elif age.get("adds_crash_reason") and age.get("landed"):
            facts.append("- The check that fails was added in {}{}, which landed on {}{}."
                         .format("this bug: " if own else "", link, age["landed"],
                                 "; older reports under this signature are other crashes"
                                 if age.get("signature_older") else ""))
        elif age.get("landed") and prior_reports:
            facts.append("- The failing code was last changed in {}{}, which landed on {}; "
                         "{} on builds made before that date."
                         .format("this bug: " if own else "", link, age["landed"], prior_reports))
        elif own:
            facts.append("- The failing code was added in this bug: {}{}.".format(
                link, _fresh_origin_clause(corroborations, fresh_limit)))
        else:
            facts.append("- The failing code comes from {}{}.".format(
                link, _fresh_origin_clause(corroborations, fresh_limit)))
        disputed = corroborations.get("actionable_origin_disputed") or {}
        if disputed.get("node"):
            other = changeset_links(disputed["node"], channel)
            if disputed.get("bug"):
                other += " (bug {})".format(disputed["bug"])
            facts.append("- A second, independent analysis found the same failing line but "
                         "traced it to {}, so who owns this code is not settled.".format(other))
    because = ("**This bug looks actionable because:**\n\n" + "\n".join(facts)) if facts else None
    stale = ("This bug has had no comment from a person since {}. Clouseau analysed a recent "
             "crash report on its signature; the analysis is below.".format(stale_since)
             if stale_since else None)
    sections = [
        stale,
        bucket_opener,
        "Crash report: https://crash-stats.mozilla.org/report/index/{}".format(uuid),
        build_reason_block(details),
        build_frames_block(stack, max_frames=max_frames, details=details),
        build_awaited_work_block(corroborations),
        build_stats_sentence(first, stats, info),
        recent_note,
        build_signature_since_note(corroborations, info.get("buildid")),
        build_nimbus_onset_note(corroborations),
        _all_channel_raptor_note(corroborations, info.get("product")),
        because,
        build_impact_section(details, verdict),
        build_fix_sections(verdict),
        # Only publish references for the claim printed above.
        build_code_references({"mechanism": verdict.get("mechanism")}, channel),
        build_different_defect_note(different_defect),
        needinfo,
        _comment_provenance(channel) if stale_since else _provenance(channel),
    ]
    return _unbacktick_bug_refs("\n\n".join(s for s in sections if s))


def build_bug_comment(
    uuid_info,
    stack,
    dossier,
    details=None,
    stats=None,
    first=True,
    version=None,
    needinfo=None,
    author_display=None,
    incomplete_fix=None,
    related_bugs=None,
    landing_unresolved=False,
    other_app_bugs=None,
    meta_bugs=None,
    never_comment=False,
    max_frames=_MAX_PREVIEW_FRAMES,
    bucket_opener=None,
    different_defect=None,
):
    """The SINGLE comment the filed bug opens with, in the shape a triager expects from a
    hand-filed crash bug (cf. bug 2057432 comment 0):

    1. the crash-report link;
    2. the crash reason (``MOZ_CRASH Reason:`` for a panic, else the OS reason + address);
    3. the top ``max_frames`` frames, fenced, with the module column;
    4. one sentence on how much this signature is crashing;
    4a. when the signature first appeared, which is the onset anchor every hand-filed crash
        bug that names a regressor carries and ours did not;
    4b. whether that onset runs AGAINST the changeset in 5 — and, when it does, whether the
        blind second opinion is what put the stated confidence back;
    4c. how much of the signature is hardware error, when that is above background;
    4d. whether the fault address says this is freed/poisoned memory, in which case the
        changeset in 5 may only have EXPOSED a lifetime bug that is older than it;
    5. the Clouseau analysis + suspected regressor;
    6. searchfox/hg links for the code the analysis cites;
    7. why this is a new bug rather than a comment on ``related_bugs`` / ``other_app_bugs``,
       when there are any — two different reasons, never merged;
    8. the needinfo ask.

    A bug on a signature an open ``[meta]`` holds (``meta_bugs``) is a BUCKET bug and opens with
    ``bucket_opener`` instead (``build_bucket_opener``): it carries no signature and blocks the
    tracker, so there is no "why not the tracker" to explain. ``meta_bugs`` is kept as a
    parameter for the callers that still pass it; the opener is what renders.

    Sections with no data are dropped, never emitted empty."""
    uuid = (uuid_info or {}).get("uuid", "")
    channel = (uuid_info or {}).get("channel")
    info = dict(uuid_info or {})
    if version:
        info["version"] = version
    sections = [
        bucket_opener,
        "Crash report: https://crash-stats.mozilla.org/report/index/{}".format(uuid),
        build_reason_block(details),
        build_frames_block(stack, max_frames=max_frames, details=details),
        # On a hang: the thread the main thread waits for, which is what the bug is about.
        build_awaited_work_block((dossier or {}).get("corroborations")),
        build_stats_sentence(first, stats, info),
        build_signature_age_note((dossier or {}).get("corroborations"), info.get("buildid")),
        # Immediately after the age line, because the two answer opposite halves of the same
        # question a reader asks first: how long has this existed, and did it just get worse.
        build_trend_note((dossier or {}).get("corroborations")),
        build_stale_signature_note((dossier or {}).get("corroborations")),
        build_nimbus_onset_note((dossier or {}).get("corroborations")),
        build_hardware_note((dossier or {}).get("corroborations"), channel,
                            product=info.get("product")),
        build_exposer_note((dossier or {}).get("corroborations")),
        # ABOVE the analysis, because on this path it is the reason the bug exists at all and
        # the analysis below it may be an abstain with nothing in it.
        build_incomplete_fix_note(incomplete_fix, channel),
        utils.tag_code_fences(_explanation_comment(
            (dossier or {}).get("verdict"), (dossier or {}).get("candidate"), channel,
            corroborations=(dossier or {}).get("corroborations"),
            author_display=author_display,
        )),
        build_impact_section(details, (dossier or {}).get("verdict")),
        build_fix_sections((dossier or {}).get("verdict")),
        build_code_references((dossier or {}).get("verdict"), channel),
        build_skeptic_block(dossier),
        build_dissent_note(dossier),
        build_related_bugs_note(
            related_bugs, landing_unresolved=landing_unresolved,
            node=((dossier or {}).get("candidate") or {}).get("node"),
            never_comment=never_comment),
        build_different_defect_note(different_defect),
        build_other_app_bugs_note(other_app_bugs),
        needinfo,
        _provenance(channel),
    ]
    return _unbacktick_bug_refs("\n\n".join(s for s in sections if s))


# `bug 123456` in BACKTICKS is not a bug reference to Bugzilla — it is a code span, and BMO's
# linkifier leaves it as literal text, so the reader gets a bug number they cannot click. A
# developer complained about exactly that. Measured over the dossiers behind our filings:
# **33 of the 72 filed bugs (46%) carry at least one**, so it is nearly every other bug we file.
#
# DONE HERE AND NOT IN THE PROMPT, deliberately. A prompt line is a probabilistic fix for a
# deterministic formatting rule; it costs bytes on every run (the ledger in
# `tests/test_prompt_budget.py` exists because those grew unreviewed once already); and it
# cannot repair the dossiers already stored — this runs at render time, so a re-comment or a
# re-filing of an OLD dossier comes out right too. Same reasoning as
# `schema._normalize_citations`: normalise the model's output, do not ask it nicely.
#
# THE SPAN MUST BE NOTHING BUT THE REFERENCE, which is the whole delicacy. Two shapes in the
# real corpus have to survive untouched, and both would be mangled by a looser rule:
#   `Bug 2061686 Part 3` and `Bug 2064209 - Fix DeviceResetDetectPlace`   -- quoted COMMIT
#       TITLES, where the backticks are correct and the text is not a reference; and
#   `bug=2024012`                                                        -- a field/query
#       token, which BMO would not linkify unbackticked either.
# So: optional whitespace, `bug`/`bugs`, whitespace, then only digits and separators, then the
# closing backtick. Anything else inside the span and it is left alone.
_BUG_FENCE = re.compile(r"(```.*?```)", re.S)
_BACKTICKED_BUG_REF = re.compile(r"`\s*bugs?\s+(\d+(?:\s*(?:,|/|&|and)\s*\d+)*)\s*`", re.I)
_BUG_REF_SEP = re.compile(r"\s*(,|/|&|and)\s*", re.I)


def _unbacktick_bug_refs(text):
    """Strip the backticks off a code span that is ONLY a bug reference, so BMO linkifies it.

    A list keeps its separator and every member gets its own ``bug``, because "bug 1 / 2" only
    linkifies the first: ```bugs 1 / 2``` becomes "bug 1 / bug 2". (No plural form occurs in the
    corpus today — 0 of 601 — so that half is written to the requirement, not fitted to data.)

    Fenced blocks are skipped whole: a crash stack or a quoted diff is literal output, and a
    number in one is not a reference we may rewrite."""
    if not text or "`" not in text:
        return text

    def one(match):
        parts = _BUG_REF_SEP.split(match.group(1))
        return "".join(
            "bug " + p if i % 2 == 0
            # A comma hugs the number it follows; the word and symbol separators do not.
            else ("{} ".format(p) if p == "," else " {} ".format(p))
            for i, p in enumerate(parts))

    return "".join(
        chunk if chunk.startswith("```") else _BACKTICKED_BUG_REF.sub(one, chunk)
        for chunk in _BUG_FENCE.split(text)
    )


# Channel labels for the automated-filing footer; unknown channels use "Firefox crashes".
_PROVENANCE_SCOPE = {
    "nightly": "nightly crashes",
    "beta": "beta and Developer Edition crashes",
    "release": "release crashes",
    "esr": "ESR crashes",
}


def _provenance(channel=None):
    """Render the new-bug footer for the crash's channel."""
    return _PROVENANCE_TEMPLATE.format(scope=_provenance_scope(channel))


def _provenance_scope(channel):
    ch = (channel or "").lower()
    scope = _PROVENANCE_SCOPE.get(ch)
    if scope is None:
        scope = _PROVENANCE_SCOPE.get(config.channel_family(ch), "Firefox crashes")
    return scope


def _comment_provenance(channel=None):
    """Attribute an automated comment without asking the reader to resolve the existing bug."""
    return ("_Posted automatically by [Clouseau](https://github.com/mozilla/crash-clouseau), "
            "which analyses {} with an LLM. Nothing above was written or checked by a "
            "human._".format(_provenance_scope(channel)))


def existing_bug_comment(text, channel=None):
    """Replace the new-bug footer with the existing-bug comment footer."""
    return text.replace(_provenance(channel), _comment_provenance(channel))


_PROVENANCE_TEMPLATE = (
    # Keep automation and submitted-report attribution visible when collapsed.
    "<details>\n<summary>Filed automatically by Clouseau with an LLM, from a submitted crash "
    "report: not an independent Mozilla discovery</summary>\n\n"
    "_Filed automatically by [Clouseau](https://github.com/mozilla/crash-clouseau), which "
    "analyses {scope} with an LLM. Nothing above was written or checked by a human. "
    "Please close it as INVALID if it is wrong — that is useful feedback, not a nuisance._\n\n"
    # Ask readers to preserve the earlier reporter's credit when resolving duplicates.
    "_This is not an independent Mozilla discovery: the crash is known here only because "
    "somebody submitted the crash report linked at the top. If this duplicates an existing "
    "report, please resolve THIS bug as the duplicate and leave the credit with the earlier "
    "reporter._\n\n</details>"
)


def build_related_bugs_note(related_bugs, landing_unresolved=False, node=None,
                            never_comment=False):
    """Why this is a NEW bug when ``related_bugs`` are open on the same signature, or ``""``.

    Two reasons, two sentences, because they are not the same claim. Normally the filer skips
    past an open bug because that bug predates the suspected regressor
    (``bugzilla_apply._bug_for_this_regression``). Under ``landing_unresolved`` it skipped past
    it because it could not resolve when the changeset landed at all, and the ordinary wording
    — "they were filed before the changeset above landed" — would then be asserting the very
    thing the run failed to establish. That is the defect :jstutte flagged on bug 2065373,
    where the filed bug stated as fact something checkable against data the run already held
    and had not checked; a reader who cannot tell a verdict from a blind spot cannot overrule
    either. ``node`` names the changeset when we have it, and is omitted rather than guessed.

    KNOWN GAP, and it is the same class of defect: the SAME comment can carry section 4b
    (``build_stale_signature_note``), which says the signature was already being reported "N
    days before the changeset named below landed" — a sentence that only exists because
    ``_apply_signature_age_gate`` DID resolve that landing date, from the seed's free
    ``candidate_pushdates`` map rather than from hg (orchestrator.py:1568). The filer's
    ``_candidate_landed`` has no access to that map and asks hg, so on the poisoned-cache path
    one bug can state the gap in 4b and disclaim all knowledge of it here. Rare — it needs a
    stale filing (~24% of filings), an open same-application bug (~18%) and an hg blip (~2%) at
    once, so of order one filing a year — but it is not hypothetical, and the fix is the
    recommendation's unshipped adjunct: give the filer the pushdate the run already has.

    Said in the bug itself, where the triager deciding whether to duplicate it can see the
    reasoning: an unexplained second bug on a live signature just looks like a broken
    deduplicator."""
    bugs = [b for b in (related_bugs or []) if b]
    if not bugs:
        return ""
    if never_comment:
        # THE POLICY REASON, and it must be said, or this reads as a broken deduplicator. On a
        # channel configured `comment_on_existing: file_new` the open bug was not ruled out on
        # the evidence -- it may well be the right place -- we simply do not write on existing
        # bugs from here. Saying which of the two happened is the difference between "we checked
        # and it cannot be this" and "we did not check", and a reader who cannot tell cannot
        # overrule either.
        return (
            "Filed as a new bug rather than a comment on {} — {} open on this signature. This "
            "filer does not comment on existing bugs for crashes on this channel, so {} listed "
            "here instead of written on; {} may well be the right place for this report. Please "
            "duplicate if {}.".format(
                ", ".join("bug {}".format(b) for b in bugs),
                "which is" if len(bugs) == 1 else "which are",
                "it is" if len(bugs) == 1 else "they are",
                "it" if len(bugs) == 1 else "one of them",
                "it is" if len(bugs) == 1 else "one of them is",
            )
        )
    if landing_unresolved:
        return (
            "Filed as a new bug rather than a comment on {} — {} open on this signature, but "
            "we could not resolve when {} landed, so we could not tell whether {} about this "
            "regression. Please duplicate if {}.".format(
                ", ".join("bug {}".format(b) for b in bugs),
                "which is" if len(bugs) == 1 else "which are",
                "changeset {}".format(node) if node else "the changeset above",
                "it is" if len(bugs) == 1 else "they are",
                "it is" if len(bugs) == 1 else "one of them is",
            )
        )
    return (
        "Filed as a new bug rather than a comment on {} — {} open on this signature, but "
        "{} filed before the changeset above landed, so {} cannot be about this regression. "
        "Please duplicate if that is wrong.".format(
            ", ".join("bug {}".format(b) for b in bugs),
            "which is" if len(bugs) == 1 else "which are",
            "it was" if len(bugs) == 1 else "they were",
            "it" if len(bugs) == 1 else "they",
        )
    )


def build_different_defect_note(different_defect):
    """Explain different-defect rejections, omitting empty reasons."""
    rows = [d for d in different_defect or [] if d.get("bug")]
    if not rows:
        return ""
    one = len(rows) == 1
    head = ("Filed as a new bug rather than a comment on {}: {} open on this signature but {} "
            "a different defect.".format(", ".join("bug {}".format(d["bug"]) for d in rows),
                                         "it is" if one else "they are",
                                         "appears to track" if one else "appear to track"))
    reasons = ["- Bug {}: {}".format(d["bug"], d["reason"]) for d in rows if d.get("reason")]
    return "\n".join([head, *reasons, "Please duplicate if that is wrong."])


def build_other_app_bugs_note(other_app_bugs):
    """Cross-reference the open bugs on this signature that belong to ANOTHER application built
    on Gecko, or ``""``.

    Same purpose as ``build_related_bugs_note`` and a different reason: those bugs predate the
    cause, these ones are somebody else's product (``bugzilla_apply._split_by_application``).
    Worth saying rather than silently dropping, because the shared signature IS a real link —
    bug 2057980 spent a day settling whether ``nsDocShellLoadState`` was Thunderbird's or
    Gecko's — and a second bug on a live signature otherwise just looks like a broken
    deduplicator.

    Rows are ``{"id", "product", ...}`` as the lookup returns them; the application is named
    through its product, which is what BMO actually gives us."""
    bugs = [b for b in (other_app_bugs or []) if (b or {}).get("id")]
    if not bugs:
        return ""
    products = sorted({b.get("product") for b in bugs if b.get("product")})
    return (
        "{} {} this signature too, but {} filed in {} — {} built on the same Gecko, which "
        "shares the signature and not this crash. Filed here rather than commented there; "
        "please duplicate if it is the same defect.".format(
            ", ".join("bug {}".format(b["id"]) for b in bugs),
            "references" if len(bugs) == 1 else "reference",
            "it is" if len(bugs) == 1 else "they are",
            ", ".join(products) or "another product",
            "another application" if len(products) < 2 else "other applications",
        )
    )


def _bug_meta(bugids):
    """``{bug_id (int) -> bug dict}`` for the bugs among ``bugids``, ``{}`` for one we
    cannot read.

    ONE fetch behind both things the preview asks a regressor bug: where to file
    (``product``/``component``) and who to ask (``assigned_to``/``creator``). They used to
    be two requests for the same bug -- and this path runs on every crashstack page view,
    not just on a filing, so BMO's rate limiter is a real ceiling here (it answered 429 to
    a few hundred reads while this was being written).

    Unreadable is recorded as ``{}`` and cached: a security bug does not become readable
    later, and re-asking on every preview spends a request to learn nothing. It always
    arrives as ABSENCE rather than as an error, which is what makes one batched read able to
    answer "and if that bug is private, try another". Measured anonymously: a mixed batch
    (``id=2043188,2042379``) returns 200 carrying only 2042379, with no ``faults`` key, and
    -- the case that matters, because rung 2 asks for exactly one bug -- the restricted id
    ALONE also returns ``200 {"bugs":[]}`` in this query form. (``GET /rest/bug/2043188``,
    the path form, is the one that answers 401/code 102; libmozdata does not use it.)

    Best-effort: never raises."""
    want, out = [], {}
    for b in bugids:
        try:
            bid = int(b)
        except (TypeError, ValueError):
            continue
        if bid in _BUG_CACHE:
            out[bid] = _BUG_CACHE[bid]
        elif bid not in want:
            want.append(bid)
    if not want:
        return out
    got: dict = {}

    def handler(bug, data):
        data[int(bug["id"])] = bug

    try:
        Bugzilla(
            bugids=[str(b) for b in want],
            # ``assigned_to``/``creator``, NOT ``assigned_to_detail``. The detail hash is
            # emitted as a companion of the BASE field -- Bugzilla's `_bug_to_hash` sets
            # `assigned_to_detail` inside `if (filter_wants $params, 'assigned_to')` -- and
            # `assigned_to_detail` is not a token `filter_wants` recognises: its prefix
            # branch matches the literal `assigned_to.`, with a dot, not an underscore. Ask
            # for the companion alone and the field simply never appears, which reads as
            # "unreadable bug" and would silently kill rungs 2 and 3 while product/component
            # (whose tokens are exact) kept working. Confirmed on the wire too: a request
            # naming `creator` and not `creator_detail` came back carrying creator_detail.
            include_fields=["id", "product", "component", "assigned_to", "creator"],
            bughandler=handler,
            bugdata=got,
        ).get_data().wait()
    except Exception:
        # We could not ASK. Unlike "unreadable", this must NOT be cached as an empty answer:
        # one BMO blip would otherwise blind this process to that bug for its whole life.
        logger.warning("bug preview: bug metadata lookup failed", exc_info=True)
        return out
    for bid in want:
        bug = got.get(bid) or {}
        _BUG_CACHE[bid] = bug
        out[bid] = bug
    return out


def _bugs_product_component(bugids):
    """``{bug_id (int) -> (product, component)}`` for the READABLE bugs among ``bugids``.
    A security bug the token can't read is simply absent, which is what triggers the
    author-patches fallback below. Cached + best-effort (never raises)."""
    out = {}
    for bid, bug in _bug_meta(bugids).items():
        pc = (bug.get("product"), bug.get("component"))
        if pc[0] and pc[1]:
            out[bid] = pc
    return out


# product -> BMO's own default security group, memoised for the process. Not a hardcoded map:
# measured on production BMO 2026-08-24, `Core` is `core-security` while `Firefox`, `Toolkit` and
# `DevTools` are all `firefox-core-security`. A wrong or inapplicable group makes BMO refuse the
# create outright (401, code 120, no bug), so a hardcoded `core-security` would have silently
# stopped filing every non-Core bug -- and it looks right, because `core-security` IS accepted in
# every product on the allizom clone, whose group configuration is not production's.
_SEC_GROUP_CACHE = {}


def security_group(product):
    """BMO's ``default_security_group`` for *product*, or ``None`` if it cannot be determined.

    ``None`` is a REFUSAL, not a default: ``autofile_bug`` declines to file rather than filing
    a memory-safety analysis publicly. That matches Treeherder's own behaviour -- its filer
    answers HTTP 400 "Cannot file security bug for product without default security group"
    instead of falling through -- and it is the direction the asymmetry demands.

    The Android products ARE readable this way: measured anonymously 2026-09-15 (UA
    crash-clouseau), ``GET /rest/product/Firefox%20for%20Android`` answers
    ``default_security_group: mobile-core-security``, and so do ``GeckoView`` and ``Focus``
    (an earlier 2026-08-24 probe had returned nothing, which this docstring used to read as
    "Fenix must fail closed here"). So a future ARMED Fenix filer can restrict a memory-safety
    bug like desktop's does; the ``None`` -> refuse rule is unchanged and still what stops a
    product BMO does not answer for."""
    if not product:
        return None
    if product in _SEC_GROUP_CACHE:
        return _SEC_GROUP_CACHE[product]
    group = None
    try:
        # Same base as the writes, so the group is read from whichever Bugzilla the filing
        # will actually go to -- reading production's group and filing to allizom (or the
        # reverse) is the shape of mistake that files a bug into a group that does not exist.
        from crashclouseau.bugzilla_apply import _bz_rest
        # `_bz_rest()` is the BUG endpoint (".../rest/bug"), and `BUGZILLA_REST_URL` is set to
        # the same shape, so trim the suffix rather than assuming a base -- otherwise this reads
        # `/rest/bug/product/Core` and BMO answers 404 code 32614, which `security_group`'s
        # except-clause would quietly turn into "no group" and hence "do not file".
        base = re.sub(r"/bug/?$", "", _bz_rest())
        url = "{}/product/{}".format(base, quote(product))
        r = net.get(url, params={"include_fields": "name,default_security_group"}, timeout=30)
        for p in (r.json().get("products") or []):
            if (p.get("name") or "") == product:
                group = p.get("default_security_group") or None
    except Exception:                                       # noqa: BLE001
        logger.warning("autofile: could not read the security group for %r", product,
                       exc_info=True)
        group = None
    # A failure is NOT cached: unlike an unreadable bug (which stays unreadable), this is a
    # transient read of stable configuration, and caching None would make one blip disable
    # security filing for the life of the dyno.
    if group:
        _SEC_GROUP_CACHE[product] = group
    return group


def restrict_preview(preview):
    """Add the product's security group and prepend the requestee to existing CCs.

    Leave groups empty if no security group resolves; the filer checks this before creating."""
    group = security_group(preview.get("product"))
    account = preview.get("needinfo_email") or ""
    cc = ([account] if account else []) + [
        a for a in preview.get("cc") or [] if a and a.casefold() != account.casefold()]
    return dict(preview, groups=[group] if group else [], cc=cc)


def _candidate_author(candidate):
    c = candidate or {}
    return mailmap.author(c.get("author"), c.get("author_email"))


def _first_email(author):
    """Best-effort email from an ``hg`` author display string (``Real Name <email>`` or a
    bare address)."""
    if not author:
        return ""
    m = _EMAIL_RE.search(author)
    if m:
        return m.group(1)
    author = author.strip()
    return author if ("@" in author and " " not in author) else ""


def _product_components(product):
    """Read active components with the web timeout; None means unknown."""
    from crashclouseau.agent import spike_escalation

    return spike_escalation._components_of(product, timeout=net.SERVICE_TIMEOUT)


def _accepts_component(pair, components, *, allow_unknown=True):
    names = components(pair[0])
    return allow_unknown if names is None else pair[1] in names


def _code_component(file_components, foreign, accepts):
    """Prefer overlap, then matching stack and changeset components.

    Skip foreign products and known inactive pairs; return None if neither qualifies.
    """
    fc = file_components or {}
    stack, changeset = fc.get("stack"), fc.get("changeset")
    for pc in (fc.get("overlap"), stack if stack and stack == changeset else None):
        if pc and pc[0] not in foreign and accepts(pc):
            return tuple(pc)
    return None


def resolve_product_component(candidate, channel, product=None, file_components=None,
                              history_components=None, significant_frame=None, analysis=None):
    """Resolve a filing pair and refine General when possible (``refine_general``)."""
    # Cache unknown results too; retry them on the next resolution.
    components = functools.cache(_product_components)

    accepts = functools.partial(_accepts_component, components=components)
    pc = _resolve_product_component(candidate, channel, product, file_components, accepts)
    return refine_general(pc, product, file_components, history_components, significant_frame,
                          analysis, components=components)


def refine_general(pc, product=None, file_components=None, history_components=None,
                   significant_frame=None, analysis=None, components=None):
    """Replace a General filing pair with the first usable specific hint.

    Try the JVM frame and file history in the filing product, then in other products,
    then moz.build estimates, then the analysis's ``(product, component)`` once Bugzilla
    confirms it. Switching products requires a confirmed active component. ``product`` is
    the Socorro application.
    """
    if not pc or pc[1] != "General":
        return pc

    components = components or functools.cache(_product_components)

    filing_product = pc[0]
    frame = (significant_frame or {}).get("component") or ()
    frame = frame if len(frame) == 2 else ()
    history = history_components or {}
    files = file_components or {}
    code = [pair for key in ("overlap", "stack", "changeset") if (pair := files.get(key))]
    foreign = config.get_other_app_products(product)

    hints = [((filing_product, history.get(filing_product)), "the file history")]
    if frame:
        position = 0 if frame[0] == filing_product else 1
        hints.insert(position, (frame, "the significant frame"))

    # Order history by frame, moz.build, then remaining products.
    products = dict.fromkeys([pair[0] for pair in (frame, *code) if pair] + list(history))
    hints.extend(((name, history[name]), "the file history")
                 for name in products if name != filing_product and name in history)
    hints.extend((pair, "the moz.build components") for pair in code)

    for pair, source in hints:
        hint_product, component = pair
        if not component or component == "General" or hint_product in foreign:
            continue
        if _accepts_component(pair, components, allow_unknown=hint_product == filing_product):
            break
    else:
        if not analysis:
            return pc
        from crashclouseau.agent import spike_escalation

        pair = spike_escalation.named_component(*analysis, foreign=foreign, components_of=components)
        if not pair or pair[1] == "General":
            return pc
        source = "the analysis"

    logger.info("bug preview: filing in %s :: %s, from %s", pair[0], pair[1], source)
    return tuple(pair)


def _resolve_product_component(candidate, channel, product, file_components, accepts):
    """Prefer the regressor's pair; if inactive, try the changeset's component.

    Then try the author's most common pair if it matches file_components, followed by
    _code_component. Exclude other applications' products and known inactive pairs.
    Return (None, None) if unresolved. product is the Socorro application name.
    """
    if not candidate:
        return None, None
    foreign = config.get_other_app_products(product)
    try:
        bug = candidate.get("bug")
        if bug:
            pc = _bugs_product_component([bug]).get(int(bug))
            if pc and pc[0] in foreign:
                logger.info("bug preview: regressor bug %s lives in %s, another application's "
                            "product — not filing a %s crash there", bug, pc[0], product or "?")
                pc = None
            if pc and accepts(pc):
                return pc
            if pc:
                logger.info("bug preview: regressor bug %s lives in %s :: %s, which no longer "
                            "accepts bugs", bug, pc[0], pc[1])
                changeset = (file_components or {}).get("changeset")
                if changeset and changeset[0] not in foreign and accepts(changeset):
                    return tuple(changeset)
        node = candidate.get("node")
        info = models.Node.authors_for([node], channel).get(node, {}) if node else {}
        # Fall back to the candidate's stored email.
        email = info.get("email") or _first_email(candidate.get("author"))
        email = email or (candidate.get("author_email") or "").strip()
        if email:
            name = info.get("real") or (candidate.get("author") or "").split("<", 1)[0].strip()
            bugs = models.Node.recent_bugs_by_author(email, channel, name=name)
            pcs = {b: pc for b, pc in _bugs_product_component(bugs).items()
                   if pc[0] not in foreign and accepts(pc)}
            if pcs:
                # Preserve patch order so count ties favor the most recent patch.
                ordered = [pcs[b] for b in bugs if b in pcs]
                pc = Counter(ordered).most_common(1)[0][0]
                if pc in {tuple(v) for v in (file_components or {}).values() if v}:
                    return pc
                logger.info("bug preview: author's component %s matches no moz.build "
                            "component of the changeset or stack (%s)", pc, file_components)
    except Exception:
        logger.warning("bug preview: could not resolve product/component", exc_info=True)
    pc = _code_component(file_components, foreign, accepts)
    if pc:
        logger.info("bug preview: filing in %s, the crashing code's moz.build component", pc)
        return pc
    return None, None


def is_suspected_regression(corroborations, candidate=None):
    """May the filed bug call its candidate a REGRESSOR? Tri-state: ``True``/``False``/``None``.

    True when we verified that the candidate introduced the failing check, or when the
    candidate came from the crash build's own pushlog window
    (``orchestrator._record_window_membership``), because that is the only recency evidence the
    pipeline ever has. ``None`` means nobody recorded it -- old dossiers, and offline runs -- and
    is treated as "no" by every caller: an unproven regression claim is the thing being fixed, so
    silence must not license it.

    Held to a deliberately narrow standard because of what the claim COSTS. It is not a turn of
    phrase: it sets the ``regression`` keyword that release management triages on, links the bug
    into a stranger's blocks list, and points a needinfo at the person named. On bug 2062119 all
    three fired for a changeset from 2022 while the run's own skeptic pass was recording "a
    pre-existing latent race, not a new regression".

    WHAT THE FLAG GATES, exactly, because the paragraph above is now one release out of date:
    this prose, the ``regression`` KEYWORD, and the ``regressed_by`` field
    (``build_bug_preview``'s ``keywords`` and ``regressed_by``). It does NOT gate the needinfo
    or the ``blocked`` list — both are unconditional now, and the regressor's own bug was removed
    from ``blocked`` when ``regressed_by`` replaced it. And it deliberately does NOT gate the
    calibrated "N% worth investigating" number, which is a measured decision rather than an
    omission. Keying the number on it too — so the caveat and the number in the same comment
    could not disagree — was tried on 2026-08-21 and refuted: on
    corpus_ship the out-of-window arm is 8/21 = 0.381, but 12 of those 21 are culprit-DELETED
    negatives that cannot score ``worth`` at all, the informative rows read 8/9 = 0.889 against
    26/26 (Fisher p = 0.257), and all 12 reported rung-70+ negatives are out-of-window, so the
    flag is a proxy for the corpus's own ``is_negative`` label. Bug 2062806 is the wrong-direction
    case: out-of-window, this caveat printed, and hzhao confirmed the mechanism and backed the
    named changeset out. See ``config.get_agent_calibration``.

    A MERGE-WINDOW CANDIDATE IS NOT IN A WINDOW IN THIS SENSE, whatever
    ``candidate_in_pushlog_window`` says. On a release branch one push carries a whole cycle at
    one pushdate, so the flag degenerates from "landed in the 1-3 days before the build" to
    "landed on trunk some time in the last month" -- 5,192 changesets for the beta build after
    the 2026-08-13 merge, against 45/76/61 for the three builds after it, and against ~6,200
    for a whole month of mozilla-central. Recency evidence that admits a month is not recency
    evidence, and this function's entire job is to hold the claim to the narrow standard bug
    2062119 was filed for breaching. Returns ``False`` rather than ``None``: the run DID
    establish where the candidate came from, so this is a negative answer, not a silence."""
    corrob = corroborations or {}
    if added_crash_check(corrob, (candidate or {}).get("node")):
        return True
    if corrob.get("candidate_arrived_by_merge"):
        return False
    return corrob.get("candidate_in_pushlog_window")


def build_dissent_note(dossier):
    """What THIS RUN found that points against the analysis above, or ``""``.

    THE DEFECT THIS EXISTS FOR. Reviewing bug 2065373, :jstutte corrected three claims, and every
    one of them was checkable against a fact the run already held and had not checked. The general
    shape is measurable: on the 500-dossier prod snapshot of 2026-08-24, 27 of 496 runs carried
    `second_opinion_refuted` and in **27 of 27** the run's own skeptic had marked at least one
    claim `pass` -- 10 of them on a claim named `mechanism`. So "a pass sitting under a
    contradiction the run itself produced" is a ~5% population defect, and the reader of the bug
    could not see the contradiction at all: `second_opinion_refuted` reached crashstack.html and
    nothing else.

    WHY DISAGREEMENT AND NOT AGREEMENT. The mirror sentence -- "an independent blind review
    agreed" -- was measured and rejected. 17 of 17 filed bugs in the snapshot carry a
    corroborating second opinion, so the sentence is constant on the surface that would print it;
    worse, BOTH known-wrong filings carry one at confidence `high` with an SO mechanism restating
    the very claim a reviewer refuted (2065969, RESOLVED/INVALID, and 2065373 itself). Printing
    agreement there inflates authority against the one thing `_provenance` is written to invite.
    A refutation has the opposite profile: it is rare on this surface, it always points our way,
    and it is the strongest thing we know that we are currently withholding.

    Deliberately NOT listed here: `stale_signature` and `exposer_suspected`. Both already have
    their own note in this comment (`build_stale_signature_note`, `build_exposer_note`); a second
    copy grouped under a new heading is duplication, not disclosure. This block is for the
    contradictions that reach no other surface, and adding a flag to it is the one-line way to
    keep the next one from going quiet."""
    c = (dossier or {}).get("corroborations") or {}
    if not c.get("second_opinion_refuted"):
        return ""
    so = (dossier or {}).get("second_opinion") or {}
    line = ("- A second, independent analysis of this crash \u2014 a separate agent given the "
            "crash and the candidate changeset but **none** of the reasoning above \u2014 "
            "concluded that the candidate cannot explain it")
    conf = (so.get("confidence") or "").strip()
    if conf:
        line += " (its own confidence in that: {})".format(conf)
    why = (so.get("refutation") or "").strip()
    line += ". {}".format(why) if why else "."
    lines = [line]
    if c.get("second_opinion_clamped_strong") or c.get("second_opinion_downgraded_strong"):
        lines.append("- The confidence above was lowered a band because of it; it is not the "
                     "rung the primary analysis asked for.")
    return ("**This run also produced evidence against the analysis above.** It is reported "
            "rather than resolved, because the two passes disagree and neither was allowed to "
            "overrule the other:\n" + "\n".join(lines))


def build_skeptic_block(dossier, max_items=_MAX_SKEPTIC_ITEMS):
    """The skeptic pass's own findings, or ``""`` -- the caveats, in the bug, with the analysis.

    THE POINT OF THIS SECTION. Every claim below already existed, was already shown on
    crashstack.html, and was already dropped on the way to Bugzilla. Bug 2062119's run recorded
    "file_history ... shows no landings near 2026-08-08 touching the relevant lines ... This is a
    pre-existing latent race, not a new regression" and "all three seed changesets ... touch none
    of the crash-path files" -- and then filed a bug asserting a regressor at "confidence high".
    The reviewer's first reply disputed exactly that, and the feedback afterwards was to be more
    speculative about the unsure parts. The unsure parts were known; they just were not sent.

    ``unverifiable`` entries lead, because an open question is what a reader most needs and is
    the easiest thing for them to close. Statuses are printed verbatim rather than rewritten as
    prose: ``pass`` on a claim named ``no_recent_regressor`` means the skeptic CONFIRMED there is
    no recent regressor, which no automatic paraphrase gets right."""
    items = [s for s in (dossier or {}).get("skeptic") or [] if isinstance(s, dict)]
    if not items:
        return ""
    order = {"unverifiable": 0, "fail": 1, "pass": 2}
    items = sorted(items, key=lambda s: order.get(s.get("status"), 3))[:max_items]
    lines = []
    for item in items:
        note = (item.get("note") or "").strip()
        ref = (item.get("claim_ref") or "").strip() or "(unnamed check)"
        lines.append("- **{}** {}{}".format(
            item.get("status") or "?", ref, " — " + note if note else ""))
    # Separate </details> from the list so disclosure filtering preserves the closing tag.
    return ("<details>\n<summary>What the automated skeptic pass checked</summary>\n\n"
            "In its own words (a `pass` means the check succeeded, which is not always support "
            "for the conclusion):\n" + "\n".join(lines) + "\n\n</details>")


_MERGE_UPSTREAM = {"beta": "mozilla-central", "release": "mozilla-beta"}


def _explanation_comment(verdict, candidate, channel=None, corroborations=None,
                         author_display=None):
    """The Clouseau analysis comment we'd post to the filed bug: the crash mechanism (and,
    when present, why it is consistent with the crash) plus the candidate changeset -- the
    latter carrying an hg and a GitHub link when ``channel`` tells us which repo it is in.
    ``None`` when there is nothing substantive to say.

    Two things are deliberately NOT stated the way the pipeline stores them:

    * the rung. ``confidence high`` reads as "I am sure this is the cause"; the number the
      pipeline actually calibrated is ``p_worth_investigating``, and it was fit at PERSON level
      -- "worth someone's time", not "this changeset did it". crashstack.html has rendered it as
      "N% worth investigating" since the calibration landed; the bug said "confidence high".
    * the candidate. "Suspected regressor" is a causal claim, and one the pipeline earns only
      inside the build's pushlog window (``is_suspected_regression``). Outside it, the changeset
      is a place to start looking, and saying so is what invites the correction that makes these
      bugs work: on bug 2062119 the reviewer rejected the named changeset, found the real origin
      himself and attached two patches."""
    verdict = verdict or {}
    lines = []
    mech = ((verdict.get("mechanism") or {}).get("statement") or "").strip()
    cons = ((verdict.get("consistency") or {}).get("statement") or "").strip()
    if mech:
        lines.append("Clouseau analysis (automated{}). The mechanism below fits the evidence "
                     "but is not proven end-to-end:\n\n{}".format(
                         _worth_phrase(verdict), mech))
    if cons:
        lines.append(cons)
    c = candidate or {}
    if c.get("node"):
        link = changeset_links(c["node"], channel, c.get("git_commit") or "")
        if c.get("bug"):
            link += " (bug {})".format(c["bug"])
        # Reuse the needinfo display name from build_bug_preview; fall back to the
        # mapped commit author.
        author = (author_display or "").strip() or _candidate_author(c)
        if author:
            link += " by {}".format(author)
        if is_suspected_regression(corroborations, c):
            lines.append("Suspected regressor: {}.".format(link))
        elif (corroborations or {}).get("candidate_arrived_by_merge"):
            # Merge members are in the pushlog window but are not suspected regressors.
            upstream = _MERGE_UPSTREAM.get(config.channel_family(channel or ""))
            lines.append(
                "Starting point — NOT a suspected cause: {}.\n\nThis changeset reached this "
                "branch with the cycle merge{}, so it IS in this build's "
                "pushlog window — but that window is one push carrying a whole development "
                "cycle (thousands of changesets at a single push date), which is not evidence "
                "that the crash is a recent regression from this one. It was written on trunk "
                "earlier and shipped here now. If you know where this actually comes from, that "
                "correction is the most useful thing you could leave on this "
                "bug.".format(link, " from {}".format(upstream) if upstream else ""))
        else:
            # Everything the pipeline has here is "this code is on the crash path", which is a
            # starting point and not an origin. Ask for the correction outright -- it is the
            # single most useful thing the reader can give back, and on bug 2062119 it is what
            # produced the fix.
            lines.append(
                "Starting point — NOT a suspected cause: {}.\n\nThis changeset did not land in "
                "this build's pushlog window, so there is no evidence here that the crash is a "
                "recent regression from it; it is named only as the closest thing found on the "
                "crash path. If you know where this actually comes from, that correction is the "
                "most useful thing you could leave on this bug.".format(link))
    return "\n\n".join(lines) if lines else None


# BMO's `short_desc` column. A create whose summary is longer comes back
# `400 code 104 "The text you entered in the Summary field is too long"`.
_BMO_SUMMARY_MAX = 255


def bug_title(signature, prefix=""):
    """``Crash in [@ signature]`` -- or ``<prefix> Crash in [@ signature]`` -- capped at BMO's
    255-character summary limit.

    ``prefix`` is the channel's ``summary_prefix`` (``config.get_agent_autofile``): release files
    as ``[new in release] Crash in [@ ...]`` so its bugs read as what they are in any list. It
    counts against the same 255, so a long signature loses that many more characters of TITLE to
    it; the ``cf_crash_signature`` field still carries the whole signature (below).

    SOCORRO'S OWN CAP IS ALSO 255, so the wrapper's 13 characters are exactly what pushes a
    long signature over: every signature longer than 242 is unfileable without this. Measured
    over 1,770 analysed prod signatures, 23 (1.3%) are — 21 of them sitting at Socorro's cap,
    where it has already appended its own " ..." — and the whole class had NEVER produced a
    bug: of 27 runs on them, 3 reached a reported verdict, 2 of those at rung 70, and 0 were
    filed. Crash 86cbca8b (``AsyncShutdownTimeout | profile-change-teardown | Extension
    shutdown: <17 add-on ids>``, 268 characters of title) is the one that surfaced it; the
    other two were 2026-08-06 and 2026-08-13 and nobody noticed, because a rejected create
    leaves no row (see ``bugzilla_apply``'s ``filing_error``).

    ONLY THE SUMMARY IS TRUNCATED. ``cf_crash_signature`` keeps the signature whole, which is
    what makes the bug findable and dedupable — including by our own
    ``_open_bugs_for_signature``, whose ``cf_crash_signature`` clause still matches exactly.
    Its OTHER clause, the ``short_desc`` prefix search, cannot match a truncated summary, and
    that is a real if minor loss: a bug whose ``cf_crash_signature`` is empty and whose summary
    is truncated is invisible to the venue lookup. Only the cf field is ever written by us."""
    sig = (signature or "").strip()
    prefix = (prefix or "").strip()
    lead = "{} Crash in [@ ".format(prefix) if prefix else "Crash in [@ "
    room = _BMO_SUMMARY_MAX - len(lead) - len("]")
    if len(sig) > room:
        # Socorro truncates with a trailing " ..." of its own; do not stack a second one.
        sig = sig[:room - 3].rstrip().rstrip(".").rstrip() + "..."
    return "{}{}]".format(lead, sig)


def _flag_field(kind, major, esr=False):
    """BMO's per-train flag name: ``cf_<kind>_firefox<major>``, or ``cf_<kind>_firefox_esr<major>``
    for the ESR flag family. ``kind`` is ``tracking`` (an ask) or ``status`` (a statement)."""
    return "cf_{}_firefox{}{}".format(kind, "_esr" if esr else "", major)


def _train_flag(kind, version, channel=None):
    """``_flag_field`` for a Firefox version string on ``channel``, or ``None`` when the version
    is unknown or unparseable. The family comes from the CHANNEL, not the version string: an ESR
    line label (``esr140``) is the ESR family, everything else the release flags."""
    try:
        major = utils.get_major(str(version or "").strip())
    except (ValueError, IndexError):
        return None
    if major <= 0:
        return None
    return _flag_field(kind, major, esr=config.channel_family(channel) == "esr")


def _tracking_flag(version, channel=None):
    """``cf_tracking_firefox<major>`` for a Firefox version string (``"155.0.1"`` -> firefox155),
    or ``cf_tracking_firefox_esr<major>`` when the crash is on an ESR channel
    (``"140.15.0esr"`` on ``esr140`` -> firefox_esr140), or ``None`` when the version is unknown
    or unparseable. ESR uses a separate ``firefox_esr`` field family."""
    return _train_flag("tracking", version, channel)


def _status_flag(version, channel=None):
    """``cf_status_firefox<major>`` for the crash's own version (``cf_status_firefox_esr<major>``
    on an ESR line), or ``None``: the flag whose ``affected`` says this train HAS the bug. Named
    like ``_tracking_flag`` but represents a status rather than a tracking request."""
    return _train_flag("status", version, channel)


def status_flags_for_trains(trains):
    """``{"cf_status_firefox158": "affected", "cf_status_firefox_esr140": "affected"}`` for the
    ``{("firefox", 158), ("esr", 140)}`` that ``sigage.affected_trains`` answers."""
    return {_flag_field("status", major, esr=(family == "esr")): "affected"
            for family, major in (trains or ())}


def build_incomplete_fix_note(fix, channel=None):
    """The paragraph for a crash whose signature's OWN bug is already FIXED and shipped.

    This is the whole comment's reason to exist when there is no changeset to name, so it says
    the three checkable things and stops: which bug, which changeset fixed it and when, and
    that this crash's build is later than that. Everything else in the bug — the stack, the
    volume, the crash reason — is the evidence the reader needs to work out WHY it did not hold,
    and that is deliberately left to them: 15 of the 32 fixes among human-filed
    existing-signature crash bugs named no regressor at all, so the observation IS the
    deliverable (plan #19 step 2, spike/trend/REPORT.md section 12).

    Says nothing about WHY. "The patch was wrong", "another path reaches the same crash" and
    "a second syscall is missing" are all consistent with what we can see, and picking one
    would be inventing a mechanism to go with a fact."""
    fix = fix or {}
    bug = fix.get("id")
    node = fix.get("node")
    if not bug or not node:
        return None
    landed = fix.get("pushdate")
    when = landed.strftime("%Y-%m-%d") if hasattr(landed, "strftime") else str(landed or "")
    return (
        "**This crash was already fixed once, and it is still happening.** Bug {bug} was "
        "resolved FIXED for this same signature, and its patch {link} landed on {chan} on "
        "{when} — before the build this crash comes from. The fix is therefore present in "
        "this build and the signature is still crashing.\n\n"
        "Filed as a NEW bug rather than as a comment on bug {bug}, because it may not be the "
        "same defect: the patch may be incomplete, or another path may reach the same crash. "
        "Whichever it is, something here the earlier fix did not cover is worth a look. If it "
        "belongs on bug {bug} after all, please close this as a duplicate and reopen that "
        "one.".format(bug=bug, link=changeset_links(node, channel),
                      chan=channel or "trunk", when=when)
    )


def _worth_phrase(verdict):
    """`` — N% worth investigating`` from the calibrated probability, or ``""``.

    The rung name is deliberately not offered as a fallback: with no calibrated number the honest
    thing is to claim nothing, not to fall back on the word that caused the problem."""
    p = (verdict or {}).get("p_worth_investigating")
    try:
        pct = round(float(p) * 100)
    except (TypeError, ValueError):
        return ""
    return (", {}% worth investigating — a calibrated estimate that this is worth someone's "
            "time, not that the changeset below caused it".format(pct))


_USER_CACHE: dict = {}   # email -> {"exists", "nick"}

# A Bugzilla ``real_name`` is a plain name plus annotations in brackets: "Andreas Farre
# [:farre]", and often more than one and not always last — "[:jandem] (PTO until Monday)",
# "Foo Bar [:foo] ⌚UTC+1". Strip every bracketed group WHEREVER it appears, not just a nick
# tag at the end, or an author with a trailing note never matches their own hg name.
_BZ_ANNOTATION = re.compile(r"[\[(][^\])]*[\])]")
# Match "use <email or :nick> instead" in the display name.
_BZ_MOVED = re.compile(r"\buse\s+(?::[\w.-]+|[\w.+-]+@[\w.-]*)\s+instead\b", re.IGNORECASE)


def _norm_name(name):
    """A person's display name, normalised for comparison: bracketed annotations removed,
    whitespace collapsed, casefolded. ``""`` for anything unusable, and ``""`` NEVER matches
    ``""`` at the call sites -- an absent name must not make two strangers equal.

    Stripping annotations cannot merge two people: what remains still has to be an EXACT
    full-name match, and prod's own near-miss (``farre@mozilla.com`` "Andreas Farre" vs
    ``sfarre@mozilla.com`` "Simon Farre") differs in the part no annotation touches."""
    return re.sub(r"\s+", " ", _BZ_ANNOTATION.sub(" ", name or "")).strip().casefold()


def _askable(user):
    """May a needinfo actually REACH this account? ``user`` is a ``_bugzilla_user`` dict.

    ``False`` only when BMO SAID so -- an absent key means unknown, and unknown means yes. That
    polarity is the safety property: a token-less environment (a dev box, a test that stubs
    ``_bugzilla_user``) sees neither field, and reading that as "cannot be asked" would silently
    stop setting every needinfo we currently set."""
    return (user or {}).get("askable") is not False


def _bugzilla_user(email):
    """What Bugzilla knows about the login ``email``:
    ``{"exists": bool, "nick": str, "askable": bool, "moved": bool, "last_seen": str|None}``.

    ``moved`` indicates a display-name match for ``_BZ_MOVED``, not a verified replacement.
    ``last_seen`` is BMO's ``last_seen_date``, or ``None`` when absent.

    ``exists`` is the field the old nick-only lookup threw away. It is NOT ``bool(nick)`` --
    plenty of real accounts have no nick -- but whether ``/rest/user`` returned a user at all.
    BMO validates a needinfo requestee while CREATING a bug and rejects the WHOLE post with
    code 51 for an unknown one, so a requestee that is not an account costs the entire filing,
    not just the needinfo. That is not theoretical: crash f6fe186b's hg author is
    ``farre@mozilla.com``, which is nobody on BMO (the account is ``afarre@mozilla.com``), and
    the create came back 404.

    ``askable`` is the same problem one step in: BMO also refuses the flag for an account that
    DOES exist, for two unrelated reasons, and the retry in
    ``bugzilla_apply._create_bug_keeping_the_bug`` then drops the flag and files the bug anyway
    -- so the comment asks ``:nick, can you have a look please?`` and NOBODY is notified. Both
    reasons are one boolean each:

    * ``can_login: false`` -- the account is disabled, i.e. the person left. Reported by
      :egubler on bug 2065156, where we asked ``:jgilbert`` five days after filing.
    * ``requests.needinfo.blocked: true`` -- the user is not accepting needinfo requests
      (BMO's away/vacation setting, among others).

    Measured 2026-08-25 over the 61 bugs filed since 2026-08-05. 57 set a needinfo and **0 of
    those 39 distinct requestees is unaskable**, so this gate costs nothing that currently
    works. Of the 4 that set none, 3 printed a ``:nick`` ask that reached nobody --
    ``:jgilbert`` (2065156, disabled), ``:tschuster`` (2066354, blocked) and ``:bvandersloot``
    (2066051, blocked). So ``can_login`` alone would have caught 1 of the 3; do not drop the
    ``requests`` half. The 4th (2066201) resolved no account and printed the plain-NAME form,
    which is the deliberate behaviour ``_needinfo_line`` documents and not this bug.

    THIS READ CARRIES THE API KEY, alone among the reads in this module, because anonymously
    BMO returns neither field -- not even when they are named in ``include_fields`` (verified
    2026-08-25: ``name`` and ``nick`` come back, ``can_login`` and ``requests`` are simply
    absent). It stays off ``libmozdata.bugzilla.Bugzilla`` deliberately: those reads must remain
    anonymous, because ``buginfo.get_bugs`` infers "security bug" from a bug Socorro knows about
    that a Bugzilla search does not return (see ``config.get_bugzilla_token``). Sending no
    header at all when there is no token is likewise deliberate -- a BOGUS key is a hard 400
    (code 306), which arrives here as ``unverified``.

    ``permissive=1`` is what keeps the distinction trustworthy: BMO then answers 200 with the
    unknown name in ``faults`` instead of erroring, so a missing user is distinguishable from a
    network blip. Without it both arrive as an exception and we would drop a perfectly good
    needinfo every time BMO hiccups. ``exists`` is therefore only False when BMO SAID so.

    (``names=`` works this way; ``match=`` does not -- BMO replies 505, "Logged-out users
    cannot use the match argument" -- which is why account resolution goes through BUG metadata
    and not a user search.)

    Cached + best-effort (never raises)."""
    if not email:
        return {"exists": False, "nick": "", "real": "", "askable": False}
    if email in _USER_CACHE:
        return _USER_CACHE[email]
    try:
        # Same base as the writes, so "can this person be asked" is read from whichever
        # Bugzilla the filing will actually go to; `_bz_rest()` is the BUG endpoint, so trim
        # the suffix rather than assuming a base (see `security_group`).
        from crashclouseau.bugzilla_apply import _bz_rest
        token = config.get_bugzilla_token()
        r = net.get(
            "{}/user".format(re.sub(r"/bug/?$", "", _bz_rest())),
            headers={"X-Bugzilla-API-Key": token} if token else None,
            params={"names": email, "permissive": 1,
                    "include_fields": "name,nick,real_name,can_login,requests,last_seen_date"},
            timeout=net.SERVICE_TIMEOUT,
        )
        r.raise_for_status()
        users = r.json().get("users") or []
    except Exception as exc:
        # Could not ASK. Not the same as "no such user": leave the address usable and let
        # the create's own fallback carry the risk.
        logger.info("bug preview: bugzilla user lookup failed for %s: %s", email, exc)
        return {"exists": True, "nick": "", "real": "", "askable": True, "unverified": True}
    user = users[0] if users else None
    blocked = (((user or {}).get("requests") or {}).get("needinfo") or {}).get("blocked")
    real = ((user or {}).get("real_name") or "").strip()
    out = {"exists": user is not None,
           "nick": ((user or {}).get("nick") or "").strip(),
           # The account's CURRENT display name. hg records the name the person had when they
           # pushed and can never be corrected; Bugzilla is the one they maintain.
           "real": real,
           "askable": bool(user) and user.get("can_login") is not False and blocked is not True,
           "moved": bool(_BZ_MOVED.search(real)),
           "last_seen": (user or {}).get("last_seen_date")}
    _USER_CACHE[email] = out
    return out


def _bug_people(bugids):
    """``{bug_id -> [{"email", "real", "nick"}, ...]}``, assignee before creator, for the
    READABLE bugs among ``bugids`` -- a bug we cannot read yields an empty list, which is
    exactly the "then try another one" signal.

    ``nobody@mozilla.org`` is skipped: it is the unassigned placeholder, not a person.
    Shares ``_bug_meta``'s single fetch and cache; never raises.

    ``role`` is ``"assignee"`` or ``"creator"``. Position used to carry that and cannot: on an
    UNASSIGNED bug the first entry is the creator, so "people[0] is the assignee" is silently
    false exactly where it matters. ``_sole_bug_person`` needs to tell them apart."""
    out = {}
    for bid, bug in _bug_meta(bugids).items():
        people = []
        for key, role in (("assigned_to_detail", "assignee"), ("creator_detail", "creator")):
            d = bug.get(key) or {}
            mail = (d.get("email") or d.get("name") or "").strip()
            if not mail or mail.startswith("nobody@"):
                continue
            people.append({"email": mail,
                           "real": (d.get("real_name") or "").strip(),
                           "nick": (d.get("nick") or "").strip(),
                           "role": role})
        out[bid] = people
    return out


def _is_bot(email, name="", nick=""):
    """``agent.experts._is_bot``, imported on call. ``report_bug`` is pulled in by ``html``
    on the first web request, and ``crashclouseau/agent/__init__`` states that nothing in the
    agent package is imported at Flask-app startup; keeping that true costs one lazy import,
    the same shape and the same reason as ``orchestrator._crashing_area_experts``."""
    from .agent.experts import _is_bot as impl
    return impl(email, name, nick)


def _match_author(people, name, email=""):
    """The entry in ``people`` that IS the hg author, or ``None``.

    Three keys, each an EXACT comparison, strongest first. The strictness is the point:
    prod's hgauthors holds ``farre@mozilla.com`` "Andreas Farre" AND ``sfarre@mozilla.com``
    "Simon Farre", and needinfo-ing the wrong human is worse than needinfo-ing nobody.

    1. the same address. Conclusive.
    2. the same display name, annotations stripped. Carries most of the weight.
    3. the Bugzilla nick equals the hg address's local part -- ``longsonr@gmail.com`` is
       "Robert Longson [:longsonr]", and hg records that author's name as the bare
       ``longsonr``, so key 2 cannot see them.

    Measured over 189 recent (bug, hg author) pairs where the bug was readable: key 2 alone
    identifies 59%, adding key 3 takes it to 65%, and in ZERO cases did a weaker key point at
    a different person than a stronger one. A fourth key -- local part equal across
    DIFFERENT domains -- would reach 74%, and is deliberately not here: 10 of the 17 it adds
    are ``moz-wptsync-bot``, which we must never ask to investigate a crash, and across
    domains a bare local part is weak evidence that two addresses are one human.

    That paragraph was right about the hazard and wrong about the defence, so the defence is
    now here: an AUTOMATION account is dropped from ``people`` before any key is tried. The
    old ``_BOT_MARKERS`` substring rule did not match ``moz-wptsync-bot <wptsync@mozilla.com>``
    at all, and the hole it did leave is one space wide -- against the five real Updatebot bugs
    in our own filing windows (2059609, 2059649, 2059934, 2059935, 2064449) the hg name
    "Updatebot" matches nobody, but "Update Bot" resolves key 2 to ``update-bot@bmo.tld``
    "Update Bot" and the bare local part ``update-bot`` resolves key 3 to the same account.
    Updatebot lands 121 source changesets a year in vendored media/crypto code (security/nss,
    gfx/harfbuzz, third_party/aom, media/libvpx, media/libopus), so that is a real crash class,
    not a hypothetical. Measured cost: 0 of the 51 needinfo requestees our filings have
    actually set is dropped by this filter."""
    want_email = (email or "").strip().casefold()
    want_name = _norm_name(name)
    want_local = want_email.split("@")[0]
    # Never let ANY key land on a robot -- see the paragraph above.
    people = [p for p in (people or [])
              if not _is_bot(p.get("email") or "", p.get("real") or "", p.get("nick") or "")]
    for p in people:
        if want_email and (p.get("email") or "").strip().casefold() == want_email:
            return p
    for p in people:
        if want_name and _norm_name(p.get("real")) == want_name:
            return p
    for p in people:
        if want_local and (p.get("nick") or "").strip().casefold() == want_local:
            return p
    return None


def _sole_bug_person(people):
    """Return the sole non-bot account if it is the assignee, else ``None``."""
    humans = {}
    for p in people or []:
        email = (p.get("email") or "").strip()
        if not email or _is_bot(email, p.get("real") or "", p.get("nick") or ""):
            continue
        humans.setdefault(email.casefold(), p)
    if len(humans) != 1:
        return None
    only = next(iter(humans.values()))
    return only if only.get("role") == "assignee" else None


_NAME_WORD = re.compile(r"[a-z]+")


def _assignee_by_name(people, name, email):
    """Match the non-bot assignee using words from the author's name or email local part.

    Require at least four letters for an exact login/nick match, five for a login substring.
    Exclude the first word of a multiword name from both kinds of match."""
    assignee = next((p for p in people or [] if p.get("role") == "assignee" and not _is_bot(
        p.get("email") or "", p.get("real") or "", p.get("nick") or "")), None)
    if assignee is None:
        return None
    login = (assignee.get("email") or "").split("@")[0].casefold()
    nick = (assignee.get("nick") or "").strip().casefold()
    names = _NAME_WORD.findall((name or "").casefold())
    first = names[0] if len(names) > 1 else None
    local = _NAME_WORD.findall((email or "").split("@")[0].casefold())
    for word in set(names + local):
        if len(word) < 4 or word == first:
            continue
        if word in (login, nick) or (len(word) >= 5 and word in login):
            return assignee
    return None


def _drop_account(people, email):
    """Exclude an address using the same normalization as ``_match_author``."""
    key = (email or "").strip().casefold()
    return [p for p in people or [] if (p.get("email") or "").strip().casefold() != key]


_PHAB_UPLOADER_CACHE: dict = {}


def _phabricator_uploader(bug, revision):
    """Find the unique creator of matching attachments via an anonymous Bugzilla read."""
    if not re.fullmatch(r"D\d+", revision or ""):
        return ""
    key = (bug, revision)
    if key in _PHAB_UPLOADER_CACHE:
        return _PHAB_UPLOADER_CACHE[key]
    from crashclouseau.bugzilla_apply import _bz_rest

    try:
        r = net.get("{}/{}/attachment".format(_bz_rest(), bug),
                    params={"include_fields": "file_name,content_type,creator"},
                    timeout=net.SERVICE_TIMEOUT)
        if r.status_code == 401:
            return ""
        r.raise_for_status()
        attachments = r.json().get("bugs", {}).get(str(bug), [])
        expected = ("phabricator-{}-url.txt".format(revision), "text/x-phabricator-request")
        uploaders = {(a.get("creator") or "").strip() for a in attachments
                     if (a.get("file_name"), a.get("content_type")) == expected}
    except Exception as exc:
        logger.info("bug preview: attachment read failed for bug %s: %s", bug, exc)
        return ""
    uploaders.discard("")
    if len(uploaders) != 1:
        return ""
    login = uploaders.pop()
    _PHAB_UPLOADER_CACHE[key] = login
    return login


def _needinfo_account(candidate, channel, email, name):
    """Resolve a needinfo account as ``{email, nick, real}``.

    Try the hg login, the candidate bug, then exact matches on the author's recent bugs.
    On the candidate bug, an exact match takes priority because an attachment can retain
    its original uploader after a revision changes hands (bug 513421, comment 53).
    With no exact match, try the uploader, then assignee heuristics if the hg account is absent.

    Prefer a replacement for a moved account; fall back to an askable moved account
    or an hg address whose lookup failed. Otherwise return ``{"unaskable": True}``
    if identified accounts reject needinfo, or ``{}`` if none resolve."""
    if not email and not name:
        return {}
    user = _bugzilla_user(email)
    # Exclude moved accounts from bug lookups; retain only an askable fallback.
    moved = bool(user.get("moved"))
    retired = None
    if user.get("exists") and not user.get("unverified") and _askable(user):
        found = {"email": email, "nick": user.get("nick", ""), "real": user.get("real", "")}
        if not moved:
            return found
        retired = found
    unaskable = bool(user.get("exists")) and not _askable(user)

    c = candidate or {}
    try:
        bug = int(c.get("bug") or 0)
    except (TypeError, ValueError):
        bug = 0
    if bug > 0:
        people = _bug_people([bug]).get(bug)
        if moved:
            people = _drop_account(people, email)
        hit = _match_author(people, name, email)
        if not hit and (revision := c.get("phab_revision")):
            login = _phabricator_uploader(bug, revision)
            if login and not (moved and login.casefold() == email.casefold()):
                phab_user = _bugzilla_user(login)
                nick, real = phab_user.get("nick", ""), phab_user.get("real", "")
                if not _askable(phab_user):
                    unaskable = unaskable or bool(phab_user.get("exists"))
                elif phab_user.get("exists") is not False and not _is_bot(login, real, nick):
                    return {"email": login, "nick": nick, "real": real}
        if not hit and user.get("exists") is False:
            hit = _sole_bug_person(people) or _assignee_by_name(people, name, email)
        if hit and _askable(_bugzilla_user(hit["email"])):
            return {"email": hit["email"], "nick": hit["nick"],
                    "real": hit.get("real", "")}
        unaskable = unaskable or bool(hit)

    if email:
        try:
            others = models.Node.recent_bugs_by_author(email, channel)
        except Exception:
            others = []
        others = [b for b in others if b != bug]
        if others:
            people = _bug_people(others)
            # Use the author's newest bug first, regardless of cache order.
            for b in others:
                bug_people = people.get(b)
                hit = _match_author(_drop_account(bug_people, email) if moved else bug_people,
                                    name, email)
                if not hit:
                    continue
                if _askable(_bugzilla_user(hit["email"])):
                    return {"email": hit["email"], "nick": hit["nick"],
                            "real": hit.get("real", "")}
                unaskable = True
    if retired:
        return retired
    # A failed lookup does not rule out the hg address.
    if user.get("unverified") and email:
        return {"email": email, "nick": "", "real": ""}
    return {"unaskable": True} if unaskable else {}


def _needinfo_person(candidate, channel, *, include_unaskable=False):
    """Return the author's normalized identity and needinfo account.

    ``name``/``email`` use hg or candidate data, with mailmap applied.
    ``account``/``nick``/``account_name`` come from ``_needinfo_account``.
    An unresolved account retains the author's identity for a plain-name ask.

    Return ``{}`` for unknown or bot authors and unaskable accounts.
    ``include_unaskable`` preserves ``{"unaskable": True}`` for owner fallback."""
    c = candidate or {}
    info = {}
    node = c.get("node")
    if node:
        try:
            info = models.Node.authors_for([node], channel).get(node) or {}
        except Exception:
            info = {}
    author = (c.get("author") or "").strip()
    email = (
        (info.get("email") or "").strip() or _first_email(author) or (c.get("author_email") or "").strip())
    name = (info.get("real") or "").strip() or author.split("<", 1)[0].strip()
    name, email = mailmap.canonical(name, email)
    # Drop bot authors before lookup, including the unverified-address fallback.
    if not (email or name) or _is_bot(email, name, ""):
        return {}
    account = _needinfo_account(c, channel, email, name)
    if account.get("unaskable"):
        return account if include_unaskable else {}
    return {"nick": account.get("nick", ""), "name": name, "email": email,
            "account": account.get("email", ""),
            "account_name": account.get("real", "")}


def _person_for_account(email):
    """A ``_needinfo_person``-shaped dict for a Bugzilla LOGIN we already have — the assignee
    of the bug whose fix did not hold. ``{}`` when there is no address or BMO refuses the ask.

    No ladder to climb here: this address came off a bug's ``assigned_to``, so it IS an account
    by construction. What still has to be asked is whether the flag can LAND (a departed or
    away account takes the ask silently), and that is one cached ``_bugzilla_user``."""
    email = (email or "").strip()
    if not email or email.startswith("nobody@"):
        return {}
    user = _bugzilla_user(email)
    if not _askable(user):
        return {}
    return {"nick": user.get("nick", ""), "name": "", "email": email,
            "account": email, "account_name": user.get("real", "")}


_ACTIVITY_CACHE: dict = {}
_COMPONENT_OWNER_CACHE: dict = {}
_FIXED_CACHE: dict = {}


def _component_activity(account, product, component, days):
    """Check for a public comment by ``account`` within ``days`` on a bug currently in
    ``product``/``component``. Return ``None`` on read failure; cache answers per UTC day.

    The request is anonymous, so restricted bugs and private comments do not count."""
    key = (account.casefold(), product, component, int(days),
           datetime.now(timezone.utc).date())
    if key in _ACTIVITY_CACHE:
        return _ACTIVITY_CACHE[key]
    from crashclouseau.bugzilla_apply import _bz_rest

    try:
        # AND_G shares the comment join (BMO Search::ClauseGroup::update_search_args).
        r = net.get(_bz_rest(), params={
            "product": product, "component": component, "j_top": "AND_G",
            "f1": "longdesc", "o1": "changedby", "v1": account,
            "f2": "longdesc", "o2": "changedafter", "v2": "-{}d".format(int(days)),
            "include_fields": "id", "limit": 1,
        }, timeout=net.SERVICE_TIMEOUT)
        r.raise_for_status()
        bugs = (r.json() or {}).get("bugs")
    except Exception as exc:
        logger.info("bug preview: component activity lookup failed for %s: %s", account, exc)
        return None
    if bugs is None:
        return None
    _ACTIVITY_CACHE[key] = bool(bugs)
    return _ACTIVITY_CACHE[key]


def _component_triage_owner(product, component):
    """Return the component's triage owner login, ``""`` if absent, or ``None`` on read failure."""
    key = (product, component)
    if key in _COMPONENT_OWNER_CACHE:
        return _COMPONENT_OWNER_CACHE[key]
    from crashclouseau.bugzilla_apply import _bz_rest

    try:
        r = net.get("{}/component".format(re.sub(r"/bug/?$", "", _bz_rest())),
                    params={"product": product, "component": component},
                    timeout=net.SERVICE_TIMEOUT)
        r.raise_for_status()
        row = r.json() or {}
    except Exception as exc:
        logger.info("bug preview: triage owner lookup failed for %s :: %s: %s",
                    product, component, exc)
        return None
    if row.get("error"):
        return None
    _COMPONENT_OWNER_CACHE[key] = (row.get("triage_owner") or "").strip()
    return _COMPONENT_OWNER_CACHE[key]


def _recent_fixes(account, days):
    """Anonymously count FIXED bugs currently assigned to ``account`` with
    ``cf_last_resolved`` within ``days``. Cache counts per UTC day; return ``None``
    on a failed request or invalid count."""
    key = (account.casefold(), int(days), datetime.now(timezone.utc).date())
    if key in _FIXED_CACHE:
        return _FIXED_CACHE[key]
    from crashclouseau.bugzilla_apply import _bz_rest

    try:
        r = net.get(_bz_rest(), params={
            "assigned_to": account, "resolution": "FIXED", "count_only": 1,
            "f1": "cf_last_resolved", "o1": "greaterthaneq", "v1": "-{}d".format(int(days)),
        }, timeout=net.SERVICE_TIMEOUT)
        r.raise_for_status()
        count = (r.json() or {}).get("bug_count")
    except Exception as exc:
        logger.info("bug preview: fixed-bug count failed for %s: %s", account, exc)
        return None
    if not isinstance(count, int):
        return None
    _FIXED_CACHE[key] = count
    return count


def _inactive_author(person, days, minimum):
    """Whether the account's recent FIXED-bug count is below ``minimum``.

    Return ``False`` if either setting is off, the account is missing, or the count is unknown."""
    account = ((person or {}).get("account") or "").strip()
    if not days or not minimum or not account:
        return False
    count = _recent_fixes(account, days)
    return count is not None and count < minimum


def _away(person, days):
    """Return whether the account was last seen more than ``days`` days ago.

    Return ``False`` if ``days`` is off, the account is missing, or the date is unknown/invalid."""
    account = ((person or {}).get("account") or "").strip()
    if not days or not account:
        return False
    seen = (_bugzilla_user(account) or {}).get("last_seen")
    try:
        seen = datetime.fromisoformat(str(seen).replace("Z", "+00:00")) if seen else None
    except ValueError:
        return False
    if seen is None:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - seen > timedelta(days=int(days))


def _triage_owner_person(product, component, account="", away_days=None):
    """Return a verified, askable component owner other than ``account``, or ``None``.

    Exclude accounts past ``away_days`` when their last-seen date is known."""
    owner = _component_triage_owner(product, component)
    if not owner or owner.casefold() == (account or "").casefold():
        return None
    if _bugzilla_user(owner).get("unverified"):
        return None
    found = _person_for_account(owner)
    if not found.get("account") or _away(found, away_days):
        return None
    return found


def _nimbus_owner_person(corroborations, away_days=None):
    """Return the first verified, askable owner of a matching feature, or None."""
    for r in _recent_nimbus_recipes(corroborations):
        for fid, owners in (r.get("owners") or {}).items():
            for owner in owners or []:
                # Manifest owners may be aliases; require a verified Bugzilla account.
                if _bugzilla_user(owner).get("exists") is not True:
                    continue
                found = _person_for_account(owner)
                if found.get("account") and not _away(found, away_days):
                    return {"person": found, "feature": fid}
    return None


def _owner_for_old_origin(person, dossier, product, component, days, away_days=None):
    """Return a triage owner to ask, or ``None`` to keep the current requestee.

    With ``days`` enabled, require an origin age at build time above ``days`` or unknown,
    and no author account or no recent public component comment. Activity/owner read failures
    and an absent, unverified, unaskable or same-account owner leave the requestee unchanged."""
    if not days or not product or not component:
        return None
    corro = (dossier or {}).get("corroborations") or {}
    age = (corro.get("actionable_origin_age") or {}).get("days_before_build")
    try:
        if age is not None and float(age) <= float(days):
            return None
    except (TypeError, ValueError):
        pass
    account = ((person or {}).get("account") or "").strip()
    if account and _component_activity(account, product, component, days) is not False:
        return None
    return _triage_owner_person(product, component, account, away_days)


def _person_display(person):
    """Return ``:nick``, account name, author name, or email; ``""`` if all are empty."""
    person = person or {}
    nick = (person.get("nick") or "").strip()
    if nick:
        return ":{}".format(nick)
    for key in ("account_name", "name", "email"):
        who = (person.get(key) or "").strip()
        if who:
            return who
    return ""


def _needinfo_line(person, role=""):
    """Format ``:nick[, as role], can you have a look please?``; ``None`` without a name.

    ``_person_display`` can use a display name or email even without a verified account.
    This formats prose; it does not set a needinfo flag."""
    who = _person_display(person)
    if who and role:
        who = "{}, as {}".format(who, role)
    return "{}, can you have a look please?".format(who) if who else None


def _bug_version(channel):
    """The Bugzilla ``version`` FIELD value for a crash on ``channel`` — not the Firefox
    version string. A nightly crash is ``Trunk`` (verified present and active in Core,
    Firefox, Toolkit, DevTools and WebExtensions, i.e. every product
    ``resolve_product_component`` can return); anything else falls back to ``unspecified``,
    which exists in every product, rather than guessing at a "Firefox NNN" value that may
    not be active there. Bugzilla REJECTS a ``create_bug`` without this field."""
    return "Trunk" if (channel or "").lower() == "nightly" else "unspecified"


def build_bug_preview(uuid_info, stack, dossier, related_bugs=None, other_app_bugs=None,
                      landing_unresolved=False, meta_bugs=None, never_comment=False,
                      incomplete_fix=None, restrict=False, stale=None, different_defect=None,
                      pings=False, bucket_related=None):
    """Build the crashstack preview and automatic filer's bug fields.

    Return ``None`` without a candidate node or ``incomplete_fix``. The preview includes
    the title, full comment, routing, version, keywords, signatures, relations and needinfo.
    ``pings`` includes cached crash-ping counts without querying STMO.

    ``related_bugs`` and ``other_app_bugs`` explain unused venues. ``different_defect``
    adds the judge's ``{bug, reason}`` rejections. ``meta_bugs`` enables a bucket title,
    opener and dependencies when ``bucket_title`` supplies a name; ``bucket_related`` adds the
    tracker's other causes through the same code to the opener.

    Actionable previews omit regression claims. Other previews link a candidate bug in
    ``regressed_by`` only when ``is_suspected_regression`` accepts the corroborations.
    For actionable stale-bug comments, ``stale`` supplies ``since``, ``person``, ``bug``
    and optional ``role`` (default ``triage owner``).
    """
    from crashclouseau import sigfamily

    dossier = dossier or {}
    candidate = dossier.get("candidate")
    has_candidate = bool(candidate and candidate.get("node"))
    # A CANDIDATE IS NO LONGER THE ONLY REASON TO FILE. ``incomplete_fix``
    # (``bugzilla_apply._incomplete_fix_bug``) is a bug whose fix is already in this build on a
    # signature that bug owns, and the crash is still here — an OBSERVATION, with no changeset
    # to defend. The pipeline was built to defend a changeset, which is why this needed a second
    # entry point rather than a looser candidate: 15 of the 32 fixes among human-filed
    # existing-signature crash bugs (47%) named no regressor at all.
    if not has_candidate and not incomplete_fix:
        return None
    saved_facts = dossier.get("corroborations") or {}
    corro = sigfamily.drop_foreign_ipc_facts(saved_facts, uuid_info.get("signature"))
    if corro is not saved_facts:
        dossier = dict(dossier, corroborations=corro)
    channel = uuid_info.get("channel")
    uuid = uuid_info.get("uuid", "")
    author_unaskable = False
    verdict = dossier.get("verdict") or {}
    component_hints = {
        "file_components": corro.get("file_components"),
        "history_components": corro.get("history_components"),
        "significant_frame": corro.get("significant_frame"),
        "analysis": (verdict.get("product"), verdict.get("component")),
    }
    if has_candidate:
        product, component = resolve_product_component(
            candidate, channel, uuid_info.get("product"), **component_hints)
        person = _needinfo_person(candidate, channel, include_unaskable=True)
        author_unaskable = bool(person.get("unaskable"))
        if author_unaskable:
            person = {}
    else:
        # Use the fixed bug's component if it still accepts filings, and ask its assignee.
        product = incomplete_fix.get("product") or uuid_info.get("product") or "Core"
        component = incomplete_fix.get("component") or "General"
        components = functools.cache(_product_components)
        names = components(product)
        if names is not None and component not in names:
            logger.info("bug preview: fixed bug lives in %s :: %s, which no longer accepts bugs",
                        product, component)
            product = component = None
        else:
            product, component = refine_general((product, component), uuid_info.get("product"),
                                                components=components, **component_hints)
        person = _person_for_account(incomplete_fix.get("assigned_to"))
    # Version lives on the build row, not on the page's uuid_info; best-effort, and the
    # stats sentence simply omits it when unavailable.
    version = _crash_version(uuid, uuid_info)
    # The same crash's other LIVE spellings (`sigfamily`, recorded by the orchestrator) ride
    # along so the volume sentence can count what the signature search alone undercounts.
    first, stats = fetch_signature_stats(
        uuid, uuid_info,
        siblings=corro.get("signature_siblings_live") or ())
    if pings and stats:
        counts = fetch_ping_counts(uuid_info, version, cached_only=True)
        if counts:
            stats = dict(stats, pings=counts)
    # The channel's filing marks (`config.get_agent_autofile`): release titles its bugs
    # "[new in release] Crash in [@ ...]" and nominates the crash's version for tracking; every
    # other channel has neither. Read here so the page preview shows the bug the filer will post
    # -- for the crash's own product too, as the filer does (a product overlay carries no mark
    # today, so `product=` changes nothing for Firefox).
    policy = config.get_agent_autofile(channel, product=uuid_info.get("product"))
    actionable = verdict.get("decision") == "actionable"
    candidate_bug = (candidate or {}).get("bug")
    # Actionable bugs link a regressor only when we verified the origin of the failing check.
    if actionable:
        regression = bool(candidate_bug and added_crash_check(corro, candidate.get("node")))
    else:
        regression = is_suspected_regression(corro, candidate)
    # Does the crash report itself prove a memory-safety fault? Read from the PERSISTED flag the
    # deterministic gate wrote (`sensitive.py`), never recomputed and never from the model's
    # `failure_class` -- that label fires on 43 of 500 runs and on 2 of 11 new-bug filings, and
    # every human who read those bugs left them public, including one whose real fault address is
    # 0xffffffffffffffff (a hardware bit flip). The deterministic address fires on 1 of 57
    # filings, which is exactly the one a human restricted.
    # The filer may also request restriction for nonpublic bug references.
    withhold = restrict or sensitive.is_withheld(corro)
    # A BUCKET BUG (2026-09-18). The signature is held by an open `[meta]` tracker, so it is a
    # catch-all for every cause under one main-thread wait, and the bug filed for THIS cause is
    # named for the cause, carries no `cf_crash_signature` (the signature stays with the meta,
    # where BugBot's topcrash keyword and the volume belong) and `blocks` the tracker as its
    # dependencies do (:jstutte, bugs 2073349 c1 and 2069191 c5; the shape of his 2071528 retitle
    # and his 2073426). With no title material there is no bucket bug: the filer declines, and
    # the page preview shows the plain form.
    meta_ids = [int(b["id"]) for b in (meta_bugs or []) if (b or {}).get("id")]
    awaited = corro.get("hang_awaited_work") or {}
    bucket_name = bucket_title(dossier) if meta_ids else ""
    bucket = bool(meta_ids and bucket_name)
    opener = (build_bucket_opener(meta_bugs, uuid_info.get("signature"), bucket_related)
              if bucket else None)
    own_train = _status_flag(version, channel)
    stale = stale if actionable else None
    away = policy.get("needinfo_away_days")
    # For actionable filings, prefer an eligible owner of a matching Nimbus feature.
    nimbus = (_nimbus_owner_person(corro, away)
              if actionable and not stale else None)
    cc = []
    if stale:
        asked = stale.get("person") or {}
        role = stale.get("role", "triage owner")
    elif nimbus:
        asked = nimbus["person"]
        role = "the owner of the Nimbus feature `{}`".format(nimbus["feature"])
    else:
        owner = None
        disputed = actionable and has_candidate and bool(corro.get("actionable_origin_disputed"))
        prefer_owner = disputed or (actionable and has_candidate and bool(older_sibling_origin(corro)))
        if actionable and has_candidate and not prefer_owner:
            owner = _owner_for_old_origin(person, dossier, product, component,
                                          policy.get("author_active_days"), away)
        if not owner and (
                prefer_owner or author_unaskable or _inactive_author(
                    person, policy.get("author_fixed_days"), policy.get("author_fixed_min")) or _away(person, away)):
            owner = _triage_owner_person(product, component, person.get("account"), away)
        # Failed lookups retain the unverified hg address; exclude it from CC.
        account = person.get("account") or ""
        if account and (disputed or (owner and prefer_owner)) and not _bugzilla_user(account).get(
                "unverified"):
            cc.append(account)
        # Do not fall back to the disputed author when no triage owner is available.
        asked = owner or ({} if disputed else person)
        role = "triage owner" if owner else ""
    ask = _needinfo_line(asked, role=role)
    details = fetch_crash_reason(uuid)
    recent_note = None
    if actionable:
        days = policy.get("population_days")
        recent = fetch_recent_channel_stats(uuid_info, days)
        if _recent_adds(recent, stats, channel):
            recent_note = build_recent_channels_sentence(
                recent, uuid_info.get("product"), days,
                reason=details.get("moz_crash_reason"))
        rule = policy.get("onset")
        onsets, rising = recent_onsets(uuid_info, recent, rule)
        if rising:
            onset_note = build_onset_sentence(onsets, rising, uuid_info.get("product"), rule)
            recent_note = " ".join(n for n in (recent_note, onset_note) if n)
    preview = {
        # Match Socorro's crash-bug summary verbatim: "Crash in [@ signature]". The
        # ``[@ ...]`` is Bugzilla's crash-signature syntax, so an identical title keeps
        # these bugs searchable/dedupable alongside Socorro-filed ones. Capped at BMO's
        # 255-character limit, which 1.3% of signatures exceed — see ``bug_title``. A bucket
        # bug is the exception: its title is its cause, and the channel's `[new in release]`
        # mark -- a statement about the signature -- stays off it.
        "title": bucket_name if bucket else bug_title(
            r8.title_signature(uuid_info.get("signature"), uuid=uuid,
                               product=uuid_info.get("product")),
            prefix="" if actionable else (policy.get("summary_prefix") or "")),
        "comment": build_actionable_comment(
            uuid_info, stack, dossier, details=details, stats=stats,
            first=first, version=version, needinfo=ask,
            author_display=_person_display(person), bucket_opener=opener,
            fresh_limit=policy.get("fresh_origin_days"),
            stale_since=(stale or {}).get("since"), stale_bug=(stale or {}).get("bug"),
            recent_note=recent_note, different_defect=different_defect,
        ) if actionable else build_bug_comment(
            uuid_info,
            stack,
            dossier,
            details=details,
            stats=stats,
            first=first,
            version=version,
            needinfo=ask,
            # Retain author attribution when the ask goes to the triage owner.
            author_display=_person_display(person),
            incomplete_fix=incomplete_fix,
            related_bugs=related_bugs,
            landing_unresolved=landing_unresolved,
            other_app_bugs=other_app_bugs,
            meta_bugs=meta_bugs,
            never_comment=never_comment,
            bucket_opener=opener,
            different_defect=different_defect,
        ),
        "product": product,
        "component": component,
        # --- metadata a create_bug needs / a hand-filed crash bug carries ---
        "version": _bug_version(channel),
        "type": "defect",
        "keywords": ["crash", "regression"] if regression else ["crash"],
        # Bugzilla's crash-signature field, same `[@ ...]` syntax as the title. This is what
        # makes the bug show up against the signature in Socorro and in BMO's crash queries.
        # ...except on a bucket bug, where the signature belongs to the tracker (Jens moved the
        # signature and the topcrash keyword off 2071528 onto 1866944 by hand, 2026-09-14).
        "cf_crash_signature": "" if bucket else "[@ {}]".format(
            (uuid_info.get("signature") or "").strip()),
        # The `clouseau` tracking bug, and ONLY that. The regressor's own bug used to be added
        # here too, which said something we never meant: that the regressor bug cannot be closed
        # until this crash is fixed. It also put a crash bug in a stranger's blocks list — on bug
        # 2062119, a 2022 bug of Jens Stutte's that the run's own skeptic had ruled out.
        # `regressed_by` below is the relation that actually describes a regression. A bucket
        # bug ALSO blocks the [meta] tracker(s) holding its signature: that is what "bucket of
        # bug N" means on BMO, and what the tracker's dependency list is for.
        "blocked": ["clouseau"] + (meta_ids if bucket else []),
        # What made this a bucket bug, for the filer's record and the page: the tracker(s) and
        # the bucket key of the awaited work (`hang.bucket_key`), when the crash is a hang.
        "bucket": ({"meta_bugs": meta_ids, "key": awaited.get("bucket") or ""}
                   if bucket else None),
        # The regression relation BMO's own tooling reads, and the one a triager expects to find
        # on a regression bug. The pipeline only ever names a single regressor.
        "regressed_by": [candidate_bug] if regression and candidate_bug else [],
        "needinfo": ask,
        # Optional tracking nomination for the crash's own train.
        "tracking_flag": (_tracking_flag(version, channel)
                          if policy.get("nominate_tracking") and not actionable else None),
        # The preview states the crash's own train. The filer adds other live trains reported by
        # Socorro when creating a new bug; preview rendering does not run that SuperSearch.
        "status_flags": {own_train: "affected"} if own_train else {},
        # The VERIFIED Bugzilla login, not the hg commit address -- BMO rejects a whole
        # create for an unknown requestee, so an unresolved account means no flag (and the
        # prose above still names the person).
        "needinfo_email": (asked or {}).get("account") or "",
        # The filer checks for a security group after restrict_preview resolves it.
        "groups": [],
        "cc": cc,
    }
    return restrict_preview(preview) if withhold else preview
