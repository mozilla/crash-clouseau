# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Compare adjacent windows of crash pings per daily active user.

On same_major channels, both windows use the latest sampled major.

Persist daily estimates from the crash-ping site and read DAU separately.
Summing day-level squared weights ignores cross-day terms from repeat
clients. Group candidates across days before assigning a final score.
"""

import time
from datetime import date, timedelta

from . import crashpings, models, spikes, utils
from .logger import logger

_RETRY_S = 3600
# Days of DAU lag the stored range covers beyond the two windows.
_DAU_LAG_DAYS = 4
# Limit missing-day downloads per scan during backfill.
_MAX_DOWNLOADS = 8
_SCANS: dict = {}
# ``{day: site_pairs(day)}`` for the days of the current recent windows.
_PAIRS: dict = {}
# ``{day: (signatures, site_pairs(day, signatures=...))}`` for exact re-scoring.
_SIGNATURE_PAIRS: dict = {}
# Candidate pings of days older than this are dropped from memory.
_KEEP_DAYS = 60


def scan(channel, today, cfg):
    """Keep the last result and retry at most hourly until the requested days are complete."""
    for key in [k for k in _SCANS if k[1] != today]:
        del _SCANS[key]
    retry_at, kept = _SCANS.get((channel, today), (float("-inf"), None))
    now = time.monotonic()
    if now < retry_at:
        return kept
    result = _scan(channel, today, cfg)
    retry_at = now + _RETRY_S
    if result is not None:
        kept = result
        if result.get("complete"):
            retry_at = float("inf")
    _SCANS[(channel, today)] = retry_at, kept
    return kept


def _scan(channel, today, cfg):
    bars = (cfg.get("bars") or {}).get(channel)
    if not bars:
        return None
    yesterday = today - timedelta(days=1)
    first = yesterday - timedelta(
        days=cfg["recent_days"] + cfg["baseline_days"] + _DAU_LAG_DAYS - 1)
    days = _days(channel, first, yesterday)
    if days is None:
        return None
    landed = [d for d, row in days.items() if row["dau"] is not None]
    if not landed:
        return None
    ready = sorted(d for d, row in days.items()
                   if row["dau"] and (row.get("dau_share") or 0) >= cfg["min_dau_share"])
    out = {"channel": channel, "fires": [], "complete": _complete(days, first, yesterday)}
    if not ready or ready[-1] < max(landed) - timedelta(days=cfg["recent_days"] - 1):
        return dict(out, skipped="the ingested {} major has under {:.0%} of its DAU on its "
                    "recent days".format(channel, cfg["min_dau_share"]))
    end = ready[-1]
    start = end - timedelta(days=cfg["recent_days"] - 1)
    base_start = start - timedelta(days=cfg["baseline_days"])
    out["major"] = days[end]["major"]
    major = None
    if bars["same_major"]:
        major = out["major"]
        first_day = end
        while days.get(first_day - timedelta(days=1), {}).get("major") == major:
            first_day -= timedelta(days=1)
        base_start, start = max(base_start, first_day), max(start, first_day)
    base_end = start - timedelta(days=1)

    def kept(lo, hi):
        return [d for d in ready if lo <= d <= hi and (major is None or days[d]["major"] == major)]

    base_days = kept(base_start, base_end)
    if len(base_days) < cfg["min_baseline_days"]:
        return dict(out, skipped="fewer than {} usable baseline days on {}".format(
            cfg["min_baseline_days"], major or channel))
    recent = _recent(channel, {d: days[d] for d in kept(start, end)}, yesterday,
                     cfg["min_units"])
    before = crashpings.sum_days({d: days[d] for d in base_days}, cfg["min_units"])
    if recent is None or before is None:
        return None
    rise = (bars["z_min"], bars["ratio"], bars["min_clients"], cfg["min_units"])
    fires = crashpings.score(before, recent, *rise, new_min_clients=bars["new_min_clients"])
    if fires:
        # Without both candidate filters, omitted signatures would look new.
        candidates = {f["signature"] for f in fires}
        before = _exactly(channel, before, base_days, candidates, cfg["min_units"], yesterday)
        if before is None:
            return None
        screened = dict(recent, signatures={s: v for s, v in recent["signatures"].items()
                                            if s in candidates})
        fires = crashpings.score(before, screened, *rise,
                                 new_min_clients=bars["new_min_clients"])
    large = (cfg.get("large") or {}).get(channel)
    for fire in fires:
        fire["large"] = is_large(fire, large)
    return dict(
        out, fires=fires, same_major=bars["same_major"],
        majors=sorted({days[d]["major"] for d in kept(base_start, end)}),
        window_start=_day(recent["first_day"]), window_end=_day(recent["last_day"]),
        days=recent["days"], baseline_start=_day(before["first_day"]),
        baseline_end=_day(before["last_day"]), baseline_days=before["days"],
        bars=dict(bars), large_bars=dict(large or {}))


def _days(channel, first, last):
    """Load daily rows and refresh pending DAU for [first, last].

    Return None on a storage failure or while backfill is in progress.
    """
    stored = models.PingDaily.days(channel, first, last)
    if stored is None:
        return None
    missing = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    missing = [d for d in missing if d not in stored]
    # Defer scoring while the download cap leaves some days untried.
    complete = len(missing) <= _MAX_DOWNLOADS
    missing = missing[-_MAX_DOWNLOADS:]
    fresh = {}
    for day in missing:
        site = _site(day, last)
        for name, data in (site or {}).items():
            fresh[(name, day)] = {"major": data["major"],
                                  "signatures": crashpings.pair_rates([data["pairs"]])}
    if fresh:
        if not models.PingDaily.record(fresh):
            return None
        stored.update({d: dict(row, dau=None) for (name, d), row in fresh.items()
                       if name == channel})
    waiting = [d for d, row in stored.items() if row["dau"] is None]
    if waiting:
        # A DAU query supplies all channels for the requested days.
        dau = crashpings.daily_dau(waiting)
        if dau is not None:
            done = models.PingDaily.record_dau(dau, {d for (_name, d, _major) in dau})
            for (name, d), (value, share) in (done or {}).items():
                if name == channel and d in stored:
                    stored[d].update(dau=value, dau_share=share)
    return stored if complete else None


def _complete(days, first, last):
    """Whether every day on ``[first, last]`` is stored with its DAU."""
    return all(days.get(first + timedelta(days=i), {}).get("dau") is not None
               for i in range((last - first).days + 1))


def _exactly(channel, summed, days, signatures, min_units, last):
    """``summed`` with ``signatures`` re-summed exactly over ``days``; ``None`` if unreadable."""
    exact = _exact(channel, sorted(days), signatures, min_units, last)
    return None if exact is None else dict(summed, signatures=exact)


def _exact(channel, days, signatures, min_units, last):
    """Sum ``signatures``' site pings over ``days``, each client one cluster; ``None`` if a day
    cannot be read. Each day's pings for those signatures are kept until the day is too old."""
    for old in [d for d in _SIGNATURE_PAIRS if d < last - timedelta(days=_KEEP_DAYS)]:
        del _SIGNATURE_PAIRS[old]
    pairs = []
    for day in days:
        have, site = _SIGNATURE_PAIRS.get(day, (frozenset(), None))
        if site is None or not signatures <= have:
            have = frozenset(have | signatures)
            site = crashpings.site_pairs(day, signatures=have)
            if site is None:
                return None
            _SIGNATURE_PAIRS[day] = have, site
        pairs.append({k: v for k, v in (site.get(channel) or {}).get("pairs", {}).items()
                      if k[0] in signatures})
    return {s: {"units": u, "clients": c, "est": e, "var": v}
            for s, (u, c, e, v) in crashpings.pair_rates(pairs, min_units).items()}


def _site(day, last):
    """Reuse full ping downloads near the recent window."""
    if day in _PAIRS:
        return _PAIRS[day]
    site = crashpings.site_pairs(day)
    if site is not None and day > last - timedelta(days=_DAU_LAG_DAYS + 3):
        _PAIRS[day] = site
    return site


def _recent(channel, days, last, min_units):
    """Sum the recent days' pairs, so each client forms one cluster over the window.

    ``None`` when a day's pairs cannot be read again."""
    if not days:
        return None
    for old in [d for d in _PAIRS if d < min(days)]:
        del _PAIRS[old]
    pairs = []
    for day in sorted(days):
        site = _site(day, last)
        if site is None or channel not in site:
            return None
        pairs.append(site[channel]["pairs"])
    ordered = sorted(days)
    return {"days": len(ordered), "first_day": ordered[0].isoformat(),
            "last_day": ordered[-1].isoformat(),
            "dau_days": sum(days[d]["dau"] for d in ordered),
            "signatures": {s: {"units": u, "clients": c, "est": e, "var": v}
                           for s, (u, c, e, v) in crashpings.pair_rates(
                               pairs, min_units).items()}}


def _day(value):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def is_large(pings, bars):
    """Whether a ping rise clears the bars for analysing a report older than the rise.

    A rise from zero (``ratio`` ``None``) passes the ratio bar."""
    if not pings or not bars:
        return False
    ratio = pings.get("ratio")
    return ((pings.get("z") or 0) >= bars["z_min"]
            and (ratio is None or ratio >= bars["ratio"])
            and (pings.get("clients") or 0) >= bars["min_clients"])


def spike_facts(product, result, fire, report):
    """The escalation's ``spike`` payload for one ping rise."""
    bars = result.get("bars") or {}
    return {
        "kind": "ping_rise", "product": product, "channel": result["channel"],
        "source": "pings", "pings": dict(fire), "major": result["major"],
        "majors": result.get("majors"), "same_major": result.get("same_major"),
        "ratio": fire.get("ratio"), "z": fire.get("z"), "clients": fire.get("clients"),
        "large": bool(fire.get("large")),
        "z_min": bars.get("z_min"), "ratio_min": bars.get("ratio"),
        "min_clients": bars.get("min_clients"), "new_min_clients": bars.get("new_min_clients"),
        "window_start": result["window_start"].isoformat(),
        "window_end": result["window_end"].isoformat(), "window_days": result["days"],
        "baseline_start": result["baseline_start"].isoformat(),
        "baseline_end": result["baseline_end"].isoformat(),
        "baseline_days": (result["window_start"] - result["baseline_start"]).days,
        "baseline_shared_days": result["baseline_days"],
        "report": report,
    }


def sample_report(product, channel, signatures, since, older_since=None, major=None):
    """Return the newest report on or after since, restricted to major if set.

    With older_since, fall back to [older_since, since) across majors. Return
    None when neither search finds a report or a read fails.
    """
    params = {"product": product, "release_channel": utils.get_search_channel(channel),
              "signature": ["=" + s for s in signatures],
              "_columns": ["uuid", "build_id", "date", "version"], "_sort": "-date",
              "_results_number": 1}
    queries = [(dict(params, date=">=" + since.isoformat(),
                     **({"major_version": str(major)} if major else {})), True)]
    if older_since is not None:
        queries.append((dict(params, date=[">=" + older_since.isoformat(),
                                           "<" + since.isoformat()]), False))
    for query, recent in queries:
        try:
            hits = (spikes._search(query) or {}).get("hits") or []
        except Exception:
            logger.warning("pingrise: cannot sample a report of %s", signatures[:1],
                           exc_info=True)
            return None
        hit = hits[0] if hits else {}
        if hit.get("uuid") and hit.get("build_id"):
            return {"uuid": str(hit["uuid"]), "buildid": str(hit["build_id"]),
                    "date": str(hit.get("date") or "")[:10] or None,
                    "version": hit.get("version"), "recent": recent}
    return None
