# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Read Firefox desktop crash pings through STMO (Redash).

Mozilla's ingester samples one major version per channel per day. A utility ping with
multiple actors can enter multiple strata.
See https://github.com/mozilla/crash-ping-ingest/blob/main/download.sql
"""
import base64
import math
import re
import time
from collections import Counter
from datetime import date, timedelta

from urllib3.util import Timeout

from crashclouseau import config, net
from crashclouseau.logger import logger

_CHANNELS = ("nightly", "beta", "release")
_DESKTOP_OS = "('Windows', 'Mac', 'Linux')"
_SITE = "https://crash-pings.mozilla.org"
_POLL_S = 2
_CACHE: dict = {}
_CACHE_TTL_S = 3600


def _literal(text):
    """Encode arbitrary text as a BigQuery string expression."""
    encoded = base64.b64encode(str(text).encode("utf-8")).decode("ascii")
    return "SAFE_CONVERT_BYTES_TO_STRING(FROM_BASE64('{}'))".format(encoded)


def query(sql, max_age=None, timeout_s=None):
    """Return STMO rows, or ``None`` if queries are disabled or the query fails.

    ``timeout_s`` can shorten the deadline for starting requests and accepting results."""
    cfg = config.get_crash_pings()
    if not cfg["enabled"]:
        return None
    headers = {"Authorization": "Key " + cfg["key"]}
    base = cfg["url"].rstrip("/")
    wait = cfg["timeout_s"] if timeout_s is None else min(cfg["timeout_s"], timeout_s)
    deadline = time.monotonic() + wait

    def budget(cap):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return min(cap, left)

    def request(method, path, cap, **kwargs):
        response = method(base + path, headers=headers, timeout=Timeout(total=budget(cap)),
                          **kwargs)
        response.raise_for_status()
        body = response.json()
        budget(cap)
        return body

    try:
        body = request(net.post, "/api/query_results", 30, json={
            "data_source_id": cfg["data_source_id"], "query": sql, "parameters": {},
            "max_age": cfg["max_age_s"] if max_age is None else max_age})
        result = body.get("query_result")
        job = body.get("job") or {}
        while result is None:
            status = job.get("status")
            if status == 3:
                result = request(net.get, "/api/query_results/{}".format(job["query_result_id"]),
                                 60)["query_result"]
                break
            if status in (4, 5) or not job.get("id"):
                logger.warning("crashpings: query failed: %s", str(job.get("error"))[:300])
                return None
            time.sleep(budget(_POLL_S))
            job = request(net.get, "/api/jobs/{}".format(job["id"]), 30).get("job") or {}
        data = result.get("data") or {}
        rows = data.get("rows") or []
        logger.info("crashpings: %d rows, %s bytes scanned", len(rows),
                    (data.get("metadata") or {}).get("data_scanned"))
        return rows
    except TimeoutError:
        logger.warning("crashpings: query timed out after %ss", wait)
        return None
    except Exception:
        logger.warning("crashpings: STMO request failed", exc_info=True)
        return None


def _cached(key, compute, cached_only=False):
    """Cache non-``None`` results, including empty results."""
    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached is not None and now - cached[0] < _CACHE_TTL_S:
        return cached[1]
    if cached_only:
        return None
    value = compute()
    if value is not None:
        for old in [k for k, (at, _) in _CACHE.items() if now - at >= _CACHE_TTL_S]:
            _CACHE.pop(old, None)
        _CACHE[key] = (time.monotonic(), value)
    return value


def _sample_ctes(channel, major, start, end):
    """Weight sample rows by their stratum's population divided by its sample size.

    ``major`` ``None`` keeps whichever major the ingester sampled on each day.

    A utility ping with several stratified actors sits in one stratum per actor, each counted
    and sampled on its own; dividing its weight by that count keeps the estimate unbiased.
    ``rw`` is the stratum's weight alone and ``m`` the ping's stratum count: a count is exact
    only when every row has ``rw`` 1 and every ping shows in all of its ``m`` strata."""
    return """
cfg AS (
  SELECT id, date, version, count AS total, utility_actor
  FROM `moz-fx-data-shared-prod.crash_ping_ingest_external.ingest_config`
  WHERE channel = '{channel}' AND {version} AND os IN {os}
    AND date BETWEEN '{start}' AND '{end}'),
actors_by_day AS (
  SELECT date, ARRAY_AGG(DISTINCT utility_actor) AS actors
  FROM cfg WHERE utility_actor IS NOT NULL GROUP BY date),
io AS (
  SELECT document_id, signature, config_id, DATE(submission_timestamp) AS date
  FROM `moz-fx-data-shared-prod.crash_ping_ingest_external.ingest_output`
  WHERE DATE(submission_timestamp) BETWEEN '{start}' AND '{end}'),
k AS (SELECT config_id, date, COUNT(*) AS sampled FROM io GROUP BY 1, 2),
p AS (
  SELECT document_id, client_info.client_id AS cid, crash_app_build AS build,
    metrics.string_list.crash_utility_actors_name AS actors
  FROM `moz-fx-data-shared-prod.telemetry.firefox_crashes`
  WHERE DATE(submission_timestamp) BETWEEN '{start}' AND '{end}' AND normalized_app_id IS NULL),
weighted AS (
  SELECT io.document_id AS doc, io.signature, io.date, p.cid, p.build,
    cfg.total / k.sampled AS rw,
    IF(cfg.utility_actor IS NULL, 1, GREATEST(1, (
      SELECT COUNT(DISTINCT actor)
      FROM UNNEST(p.actors) AS actor
      WHERE actor IN UNNEST(actors_by_day.actors)
    ))) AS m
  FROM io
  JOIN cfg ON cfg.id = io.config_id AND cfg.date = io.date
  JOIN k ON k.config_id = io.config_id AND k.date = io.date
  LEFT JOIN p USING (document_id)
  LEFT JOIN actors_by_day ON actors_by_day.date = io.date),
s AS (SELECT *, rw / m AS w FROM weighted)""".format(
        channel=channel, version="TRUE" if major is None else "version = {}".format(int(major)),
        os=_DESKTOP_OS, start=start.isoformat(),
        end=end.isoformat())


def signature_counts(signature, channel, major, buildid, start, end, cached_only=False,
                     timeout_s=None):
    """Estimate pings for one signature on major builds at or after ``buildid``.

    Return ``None`` for missing data or a cache miss with ``cached_only``. The client count
    covers the sample."""
    if channel not in _CHANNELS or not re.fullmatch(r"\d{14}", str(buildid or "")):
        return None

    def compute():
        sql = """WITH {ctes}
SELECT COUNT(DISTINCT doc) AS sampled, SUM(w) AS est, COUNT(DISTINCT cid) AS clients,
  MIN(date) AS first_day, MAX(date) AS last_day, MAX(rw) AS max_weight,
  COUNT(DISTINCT CASE WHEN seen < m THEN doc END) AS partial
FROM (SELECT *, COUNT(*) OVER (PARTITION BY doc) AS seen
      FROM s WHERE signature = {sig} AND build >= '{buildid}')""".format(
            ctes=_sample_ctes(channel, major, start, end), sig=_literal(signature), buildid=buildid)
        rows = query(sql, timeout_s=timeout_s)
        if rows is None:
            return None
        row = rows[0] if rows else {}
        return {"sampled": int(row.get("sampled") or 0), "est": float(row.get("est") or 0),
                "clients": int(row.get("clients") or 0),
                "first_day": row.get("first_day"), "last_day": row.get("last_day"),
                "max_weight": float(row.get("max_weight") or 0),
                "partial": int(row.get("partial") or 0)}

    out = _cached(("sig", signature, channel, int(major), buildid, start, end), compute,
                  cached_only)
    return out if out and out["sampled"] else None


def stratum_counts(day):
    """Return desktop population counts by stratum, or None on a failed read."""
    def compute():
        sql = """SELECT channel, version, os, process_type, utility_actor, count
FROM `moz-fx-data-shared-prod.crash_ping_ingest_external.ingest_config`
WHERE date = '{day}' AND os IN {os}""".format(day=day.isoformat(), os=_DESKTOP_OS)
        rows = query(sql, max_age=86400)
        if rows is None:
            return None
        return {(r["channel"], int(r["version"]), r["os"], r["process_type"],
                 r["utility_actor"]): int(r["count"] or 0) for r in rows}

    return _cached(("strata", day), compute)


def _site_column(raw, name):
    column = raw.get(name)
    if isinstance(column, dict):
        strings = column["strings"]
        return [None if v is None else strings[v] for v in column["values"]]
    return column


def site_pairs(day, timeout_s=120, signatures=None):
    """Return channel majors and weighted (signature, client) pairs for a day.

    Limit pairs to signatures when supplied. Use (None, crash ID) as the
    client key for an unidentified client.
    Divide stratum weights by the number of sampled rows for the crash.
    This can differ from _sample_ctes when a multi-actor crash appears in
    only some of its strata. Return None if the read fails.
    """
    try:
        response = net.get("{}/ping_data/{}".format(_SITE, day.isoformat()), timeout=timeout_s)
        if response.status_code != 200:
            logger.info("crashpings: %s not on the site yet (%s)", day, response.status_code)
            return None
        raw = response.json()
    except Exception:
        logger.warning("crashpings: cannot read the site's pings of %s", day, exc_info=True)
        return None
    counts = stratum_counts(day)
    if counts is None:
        return None
    try:
        cols = {k: _site_column(raw, k) for k in (
            "channel", "process", "ipc_actor", "clientid", "crashid", "version", "os",
            "signature")}
    except (KeyError, IndexError, TypeError):
        logger.warning("crashpings: unexpected site data for %s", day, exc_info=True)
        return None
    actors = {key[4] for key in counts if key[4]}
    keys = []
    for i in range(len(cols["crashid"])):
        found = re.match(r"\d+", str(cols["version"][i] or ""))
        actor = cols["ipc_actor"][i]
        keys.append((cols["channel"][i], int(found.group()) if found else None, cols["os"][i],
                     cols["process"][i], actor if actor in actors else None))
    sampled = Counter(keys)
    rows_of = Counter(cols["crashid"])
    counted = set()
    out = {}
    for i, key in enumerate(keys):
        if key not in counts or key[0] not in _CHANNELS:
            continue
        channel = out.setdefault(key[0], {"major": key[1], "pairs": {}})
        signature = cols["signature"][i]
        # Postgres JSONB rejects NUL.
        if isinstance(signature, str):
            signature = signature.replace("\x00", "")
        if signatures is not None and signature not in signatures:
            continue
        crash = cols["crashid"][i]
        rows = rows_of[crash]
        pair = channel["pairs"].setdefault(
            (signature, cols["clientid"][i] or (None, crash)), [0, 0.0])
        if rows == 1:
            pair[0] += 1
        elif (signature, crash) not in counted:
            # A ping sampled in several actor strata is one crash.
            counted.add((signature, crash))
            pair[0] += 1
        pair[1] += counts[key] / sampled[key] / rows
    return out


def pair_rates(pairs_by_day, min_units=1):
    """Sum ``site_pairs`` pairs over days into ``{signature: [units, clients, est, var]}``.

    A client's pings over all the days form one cluster: repeat crashes from one client widen
    the spread. A ping without a client ID, keyed ``(None, crash ID)``, is its own cluster but
    not a client."""
    clients = {}
    for pairs in pairs_by_day:
        for key, (n, w) in pairs.items():
            acc = clients.setdefault(key, [0, 0.0])
            acc[0] += n
            acc[1] += w
    out = {}
    for (signature, client), (n, w) in clients.items():
        acc = out.setdefault(signature, [0, 0, 0.0, 0.0])
        acc[0] += n
        acc[1] += not isinstance(client, tuple)
        acc[2] += w
        acc[3] += w * w
    return {s: v for s, v in out.items() if v[0] >= min_units}


def daily_dau(days):
    """Return DAU by (channel, day, major), or None on a failed read."""
    if not days:
        return {}
    sql = """SELECT submission_date AS date, LOWER(channel) AS channel, app_version_major AS major,
  SUM(dau) AS dau
FROM `moz-fx-data-shared-prod.firefox_desktop.usage_reporting_active_users_aggregates`
WHERE submission_date IN ({days})
  AND LOWER(channel) IN ('nightly', 'beta', 'release')
GROUP BY 1, 2, 3""".format(days=", ".join("'{}'".format(d.isoformat()) for d in sorted(days)))
    rows = query(sql, max_age=0)
    if rows is None:
        return None
    return {(r["channel"], date.fromisoformat(str(r["date"])[:10]), int(r["major"])):
            float(r["dau"] or 0) for r in rows if r.get("major") is not None}


def major_rates(channel, major, start, end, min_units=3):
    """Estimate per-signature pings and DAU-days on dates present in both sources.

    With major=None, use the ingested major for each day.

    Use squared client totals as a variance proxy so repeat crashes from one client
    widen the estimated spread. Rows without a client ID are grouped by document ID.
    """
    if channel not in _CHANNELS or end < start:
        return None

    def compute():
        sql = """WITH {ctes},
days AS (
  SELECT a.submission_date AS date, SUM(a.dau) AS n_dau
  FROM `moz-fx-data-shared-prod.firefox_desktop.active_users_aggregates` AS a
  JOIN (SELECT DISTINCT date, version FROM cfg) AS v
    ON v.date = a.submission_date AND v.version = a.app_version_major
  WHERE LOWER(a.channel) = '{channel}' AND a.submission_date BETWEEN '{start}' AND '{end}'
  GROUP BY 1 HAVING SUM(a.dau) > 0),
exposure AS (
  SELECT SUM(n_dau) AS dau_days, COUNT(*) AS n_days,
    MIN(date) AS first_day, MAX(date) AS last_day
  FROM days),
by_client AS (
  SELECT signature, cid, COUNT(DISTINCT doc) AS n, SUM(w) AS w
  FROM s WHERE date IN (SELECT date FROM days)
  GROUP BY signature, cid, CASE WHEN cid IS NULL THEN doc END),
by_signature AS (
  SELECT signature, SUM(n) AS units, COUNT(DISTINCT cid) AS clients,
    SUM(w) AS est, SUM(w * w) AS var
  FROM by_client GROUP BY signature HAVING SUM(n) >= {min_units})
SELECT * FROM by_signature CROSS JOIN exposure""".format(
            ctes=_sample_ctes(channel, major, start, end), channel=channel,
            start=start.isoformat(), end=end.isoformat(), min_units=int(min_units))
        rows = query(sql, max_age=86400 if end < date.today() - timedelta(days=2) else None)
        if not rows:
            return None
        head = rows[0]
        if not head.get("dau_days"):
            return None
        return {"days": int(head.get("n_days") or 0), "first_day": head.get("first_day"),
                "last_day": head.get("last_day"), "dau_days": float(head["dau_days"]),
                "signatures": {r["signature"]: {k: float(r[k] or 0) if k in ("est", "var")
                                                else int(r[k] or 0)
                                                for k in ("units", "clients", "est", "var")}
                               for r in rows if r.get("signature")}}

    key_major = None if major is None else int(major)
    return _cached(("major", channel, key_major, start, end, int(min_units)), compute)


def sum_days(days, min_units=3):
    """Sum days with DAU for scoring, or return None if none qualify.

    Client counts and variance use one cluster per client per day.
    """
    kept = sorted(d for d, row in days.items() if row.get("dau"))
    if not kept:
        return None
    totals = {}
    for d in kept:
        for signature, values in days[d]["signatures"].items():
            acc = totals.setdefault(signature, [0, 0, 0.0, 0.0])
            for i, value in enumerate(values):
                acc[i] += value
    return {"days": len(kept), "first_day": kept[0].isoformat(),
            "last_day": kept[-1].isoformat(), "dau_days": sum(days[d]["dau"] for d in kept),
            "signatures": {s: {"units": u, "clients": c, "est": e, "var": v}
                           for s, (u, c, e, v) in totals.items() if u >= min_units}}


def score(before, now, z_min, ratio, min_clients, min_units, new_min_clients=None):
    """Find ping-rate increases that meet the scoring thresholds.

    Without a usable baseline, new_min_clients enables a z-score and client
    count test. Those rises have ratio=None.
    """
    ea, eb = before.get("dau_days") or 0, now.get("dau_days") or 0
    if ea <= 0 or eb <= 0:
        return []
    out = []
    for signature, b in (now.get("signatures") or {}).items():
        a = (before.get("signatures") or {}).get(signature)
        if not a or a["units"] < min_units or a["est"] <= 0:
            if new_min_clients is None or b["clients"] < new_min_clients or b["var"] <= 0:
                continue
            a = a or {"clients": 0, "est": 0.0, "var": 0.0}
            ra, rb = a["est"] / ea, b["est"] / eb
            z = (rb - ra) / math.sqrt(b["var"] / eb ** 2 + a["var"] / ea ** 2)
            if z >= z_min:
                out.append(_fire(signature, a, b, ra, rb, None, z))
            continue
        if b["clients"] < min_clients:
            continue
        ra, rb = a["est"] / ea, b["est"] / eb
        spread = math.sqrt(b["var"] / eb ** 2 + a["var"] / ea ** 2)
        if spread <= 0:
            continue
        z, r = (rb - ra) / spread, rb / ra
        if z >= z_min and r >= ratio:
            out.append(_fire(signature, a, b, ra, rb, r, z))
    return sorted(out, key=lambda f: -f["z"])


def _fire(signature, a, b, ra, rb, r, z):
    return {"signature": signature, "clients": b["clients"], "from_clients": a["clients"],
            "est": round(b["est"]), "from_est": round(a["est"]),
            "per_million": round(1e6 * rb, 2), "from_per_million": round(1e6 * ra, 2),
            "ratio": None if r is None else round(r, 2), "z": round(z, 2)}


def version_step(channel, major, from_major, release_day, from_release_day, today, cfg):
    """Compare the new major through yesterday with the previous major before the release."""
    yesterday = today - timedelta(days=1)
    now = major_rates(channel, major, release_day, yesterday, cfg["min_units"])
    before = major_rates(channel, from_major, from_release_day,
                         release_day - timedelta(days=1), cfg["min_units"])
    if now is None or before is None:
        return None
    return {"days": now["days"], "first_day": now["first_day"], "last_day": now["last_day"],
            "from_days": before["days"], "from_first_day": before["first_day"],
            "from_last_day": before["last_day"],
            "fires": score(before, now, cfg["z_min"], cfg["ratio"], cfg["min_clients"],
                           cfg["min_units"])}


def round_estimate(value):
    """Round to an integer, keeping two significant digits for estimates of 100 or more."""
    value = float(value or 0)
    if value < 100:
        return int(round(value))
    digits = int(math.floor(math.log10(value))) - 1
    return int(round(value, -digits))
