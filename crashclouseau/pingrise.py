# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Compare adjacent windows of crash pings per daily active user.

On same_major channels, both windows use the latest sampled major.

The baseline uses stored daily totals. The recent window clusters
pings by client across days.
"""

import time
from datetime import date, timedelta

from . import crashpings, models, spikes, utils
from .logger import logger

_RETRY_S = 3600
_SCANS: dict = {}


def scan(channel, today, cfg):
    """Keep the last result and retry at most hourly until skipped or the window ends
    yesterday.
    """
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
        if result.get("skipped") or result["window_end"] == today - timedelta(days=1):
            retry_at = float("inf")
    _SCANS[(channel, today)] = retry_at, kept
    return kept


def _scan(channel, today, cfg):
    bars = (cfg.get("bars") or {}).get(channel)
    if not bars:
        return None
    end = today - timedelta(days=1)
    start = end - timedelta(days=cfg["recent_days"] - 1)
    base_start = start - timedelta(days=cfg["baseline_days"])
    majors = crashpings.ingested_majors(channel, base_start, end)
    if not majors:
        return None
    out = {"channel": channel, "fires": [], "major": majors[max(majors)]}
    major = None
    if bars["same_major"]:
        major = out["major"]
        first = min(d for d, m in majors.items() if m == major)
        base_start, start = max(base_start, first), max(start, first)
    base_end = start - timedelta(days=1)
    if (base_end - base_start).days + 1 < cfg["min_baseline_days"]:
        return dict(out, skipped="fewer than {} baseline days on {}".format(
            cfg["min_baseline_days"], major or channel))
    recent = crashpings.major_rates(channel, major, start, end, cfg["min_units"])
    before = _baseline(channel, major, base_start, base_end, cfg["min_units"])
    if recent is None or before is None:
        return None
    fires = crashpings.score(before, recent, bars["z_min"], bars["ratio"], bars["min_clients"],
                             cfg["min_units"], new_min_clients=bars["new_min_clients"])
    large = (cfg.get("large") or {}).get(channel)
    for fire in fires:
        fire["large"] = is_large(fire, large)
    window_end = _day(recent["last_day"]) or end
    return dict(
        out, fires=fires, same_major=bars["same_major"],
        majors=sorted({m for d, m in majors.items() if base_start <= d <= window_end}),
        window_start=_day(recent["first_day"]) or start, window_end=window_end,
        days=recent["days"], baseline_start=_day(before["first_day"]) or base_start,
        baseline_end=_day(before["last_day"]) or base_end, baseline_days=before["days"],
        bars=dict(bars), large_bars=dict(large or {}))


def _baseline(channel, major, start, end, min_units):
    """Sum the stored days on ``[start, end]`` after reading the missing span in one query.

    Keep only ``major``'s days when given. ``None`` when a read fails or no day has DAU."""
    stored = models.PingDaily.days(channel, start, end)
    if stored is None:
        return None
    wanted = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    missing = [d for d in wanted if d not in stored]
    if missing:
        fetched = crashpings.daily_rates(channel, missing[0], missing[-1])
        if fetched is None:
            return None
        fresh = {d: row for d, row in fetched.items() if d in missing}
        # Retry recent days without DAU before caching them as missing.
        models.PingDaily.record(channel, {d: row for d, row in fresh.items()
                                          if row.get("dau") or (date.today() - d).days >= 7})
        stored.update(fresh)
    days = {d: row for d, row in stored.items()
            if start <= d <= end and (major is None or row.get("major") == major)}
    return crashpings.sum_days(days, min_units)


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
