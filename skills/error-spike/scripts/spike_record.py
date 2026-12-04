# Compares a Hostname's error rate with a reference period, from Akamai's
# delivery traffic report (Reporting API v2, delivery/traffic/current).
#
# Runs inside the Akamai MCP Server's `execute` sandbox, which provides
# call_tool(name, params). One run: two reference queries (5-minute totals and
# errors), a window query, then a cpcode x responseCode breakdown for up to two
# episodes. The analysis runs here, and only a validated summary comes back,
# never the raw rows.
#
# When `execute` isn't available (tools are exposed directly), this file
# is the spec: make the same tool calls and apply the same logic.

# ==================== EDIT ONLY THESE FIVE LINES ====================
HOSTNAME = "<paste the Hostname exactly as the user gave it>"
WINDOW_END = None     # None = now. Otherwise an ISO time ("2026-11-04T02:00:00Z") or Unix epoch seconds.
WINDOW_DAYS = 7       # How far back from WINDOW_END to look (max 85). Hours as a fraction: 6 h = 6/24.
ERROR_CLASS = "5xx"   # Response class to track: "5xx" or "4xx".
REFERENCE_END = None  # None on the first run. Follow-up runs: copy reference.end from the first run's record.
# ============== POLICY: CHANGE ONLY WHEN THE USER ASKS ===============
ELEVATED_FACTOR = 2.0     # elevated: rate >= ELEVATED_FACTOR x the baseline for that UTC hour of day ...
CHANCE = 0.0001           # ... and that many errors, at the baseline rate, happen by chance less often than this
IMPACT_DELTA_PCT = 1.0    # impact threshold: elevated and rate >= baseline + IMPACT_DELTA_PCT percentage points
# ============== DO NOT CHANGE ANYTHING BELOW THIS LINE ===============

import json, math, time
from datetime import datetime, timezone

REPORT = {"productFamily": "delivery", "reportingArea": "traffic", "report": "current"}
RETENTION_DAYS = 92
REFERENCE_DAYS = 7           # reference period, queried in 5-minute buckets and aggregated to the window's buckets
MAX_WINDOW_DAYS = RETENTION_DAYS - REFERENCE_DAYS  # older window starts leave no room for the reference
REF_STEP = 300
MIN_REFERENCE_HOURS = 24     # less reference data than this: no reliable baseline, the result is inconclusive
MIN_BAND_DAYS = 3            # an hour-of-day band seen on fewer days uses the all-hours baseline instead
FRESH_EXCLUDE_S = 15 * 60    # buckets ending in the last 15 min are not analyzed (Akamai target: 95% complete)
PROVISIONAL_S = 6 * 3600     # buckets ending in the last 6 h are provisional (Akamai target: 99% complete)
ROW_LIMIT = 50000
MAX_BREAKDOWNS = 2           # episodes that get a cpcode x responseCode breakdown (one query each)
BREAKDOWN_DEADLINE = 15      # seconds into the run after which no breakdown starts (execute: ~25 s of call time)
MAX_LISTED_EPISODES = 10
MAX_POINTS = 48
MAX_CODES = 8
MAX_CPCODES = 8
MAX_RANGES = 10
QUERIES = [0]


class Incomplete(Exception):
    pass


class Rejected(Exception):
    """A report call that the API refused: reported as status REJECTED with the API's error."""


# ---------- time ----------

def to_epoch(v):
    if v is None:
        return int(time.time())
    if isinstance(v, (int, float)) or str(v).strip().isdigit():
        return int(v)
    s = str(v).strip().replace("Z", "+00:00")
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def granularity(days):
    """Smallest bucket that keeps the response under the backend size limit."""
    if days <= 2:
        return "time5minutes", 300
    if days <= 14:
        return "time1hour", 3600
    return "time1day", 86400


def utc_hour(t):
    return (t // 3600) % 24


# ---------- report calls ----------

def query(label, start, end, dimensions, filters, limit=ROW_LIMIT):
    QUERIES[0] += 1
    r = call_tool("report_get_report_data", dict(REPORT, start=iso(start), end=iso(end), dimensions=dimensions,
                                                 metrics=["edgeHitsSum", "originHitsSum"], filters=filters,
                                                 limit=limit))
    if not r.get("success"):
        raise Rejected({"query": label, "error": r.get("error") or r.get("message")})
    rows = r.get("data") or []
    if r.get("warning") or len(rows) >= limit:
        raise Incomplete(json.dumps({"query": label, "rows": len(rows), "warning": r.get("warning")})[:300])
    return rows


def host_filter(h):
    return {"dimensionName": "hostname", "operator": "IN_LIST", "expressions": [h]}


def class_filter():
    return {"dimensionName": "responseClass", "operator": "IN_LIST", "expressions": [ERROR_CLASS]}


def per_bucket(rows, tdim):
    out = {}
    for r in rows:
        out[int(r[tdim])] = out.get(int(r[tdim]), 0) + (r.get("edgeHitsSum") or 0)
    return out


# ---------- statistics ----------

def quantile(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0.0


def weighted_median(pairs):
    """Median of values weighted by request count, so a sparse bucket weighs less than a busy one."""
    pairs = sorted(p for p in pairs if p[1] > 0)
    total = sum(w for _, w in pairs)
    acc = 0
    for v, w in pairs:
        acc += w
        if acc * 2 >= total:
            return v
    return 0.0


def pct(x):
    """A rate as a percentage: 4 decimals, or 3 significant digits for rates too small for that (0.0000312)."""
    if x is None:
        return None
    v = 100.0 * x
    return round(v, max(4, 2 - math.floor(math.log10(abs(v))))) if v else 0.0


def rate(x):
    return x["errors"] / x["hits"] if x["hits"] else 0.0


def buckets(rows, tdim):
    """Bucket start -> counts. A bucket without rows is absent: missing data and no traffic look the same."""
    b = {}
    for r in rows:
        x = b.setdefault(int(r[tdim]), {"hits": 0, "errors": 0, "error_origin_hits": 0})
        x["hits"] += r.get("edgeHitsSum") or 0
        if r.get("responseClass") == ERROR_CLASS:
            x["errors"] += r.get("edgeHitsSum") or 0
            x["error_origin_hits"] += r.get("originHitsSum") or 0
    return b


# ---------- baseline profile ----------

def band(samples):
    """Baseline for one band of reference buckets: (bucket start, hits, errors) tuples at the window's bucket size.
    It is the request-weighted median rate. When that median is zero (most of the band's traffic had no errors),
    "2x of zero" would flag a single error, so the baseline falls back to the band's average rate, or, if the band
    had no errors at all, to 3 / its requests: the highest rate still consistent with seeing none (rule of three)."""
    if not samples:
        return {"baseline": None, "normal_hits": None, "samples": 0, "days": 0, "rates": [], "zero_bound": False}
    med = weighted_median([(e / h, h) for _, h, e in samples])
    hits, errs = sum(h for _, h, _ in samples), sum(e for _, _, e in samples)
    return {"baseline": med or (errs or 3.0) / hits, "zero_bound": not med,
            "normal_hits": quantile([h for _, h, _ in samples], 0.5),
            "samples": len(samples), "days": len({t // 86400 for t, _, _ in samples}),
            "rates": sorted(e / h for _, h, e in samples)}


def profile(samples, step):
    """UTC hour of day -> band. Each hour pools its neighbours (+-1 h), which also absorbs daylight-saving shifts
    in the audience. Daily buckets span every hour, so they get one all-hours band."""
    pooled = band(samples)
    hours = {}
    if step < 86400:
        for hh in range(24):
            b = band([s for s in samples if (utc_hour(s[0]) - hh) % 24 in (0, 1, 23)])
            hours[hh] = b if b["days"] >= MIN_BAND_DAYS else dict(pooled, pooled_fallback=True)
    return {"pooled": pooled, "hours": hours}


def band_at(prof, t):
    return prof["hours"][utc_hour(t)] if prof["hours"] else prof["pooled"]


def _z(p):
    """Standard normal quantile for an upper tail of p (bisection on erfc)."""
    lo, hi = 0.0, 10.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if 0.5 * math.erfc(mid / math.sqrt(2)) > p else (lo, mid)
    return hi


Z = _z(CHANCE)


def chance_errors(mu):
    """Smallest error count that, with `mu` errors expected, happens by chance with probability <= CHANCE.
    Exact Poisson tail below 50 expected errors; above that, the normal approximation with a skew correction,
    which matches the exact count from 50 up. Noise grows with the square root of the expected count, so on
    small volumes this asks for a large multiple of the baseline, and on large volumes it settles near it."""
    if mu >= 50:
        return math.ceil(mu + Z * math.sqrt(mu) + (Z * Z + 2) / 6)
    k, pmf = 0, math.exp(-mu)
    cdf = pmf
    while 1 - cdf > CHANCE:
        k += 1
        pmf *= mu / k
        cdf += pmf
    return k + 1


def errors_needed(x, b):
    """Errors bucket `x` needs to count as elevated: ELEVATED_FACTOR x the baseline, and not chance."""
    mu = (b["baseline"] or 0.0) * x["hits"]
    return max(math.ceil(ELEVATED_FACTOR * mu), chance_errors(mu))


def classify(x, b):
    if x is None:
        return "no_rows"
    if not x["hits"] or x["errors"] < errors_needed(x, b):
        return "normal"
    return "impact" if rate(x) >= (b["baseline"] or 0.0) + IMPACT_DELTA_PCT / 100.0 else "elevated"


def reference(h, ref_end, given, step, now):
    end = ref_end // REF_STEP * REF_STEP
    oldest = (now - RETENTION_DAYS * 86400) // 86400 * 86400 + 86400
    begin = max(end - REFERENCE_DAYS * 86400, oldest)
    out = {"start": iso(begin), "end": iso(end), "source": "given" if given else "before_window",
           "hours_with_traffic": 0, "hits": 0, "errors": 0, "pooled_rate_pct": None,
           "provisional": end > now - PROVISIONAL_S, "usable": False}
    if end - begin < 3600:
        return out, None
    tot = per_bucket(query("reference_totals", begin, end, ["time5minutes"], [host_filter(h)]), "time5minutes")
    err = per_bucket(query("reference_errors", begin, end, ["time5minutes"], [host_filter(h), class_filter()]),
                     "time5minutes")
    agg = {}
    for t, hits in tot.items():
        if hits > 0:
            x = agg.setdefault(t // step * step, [0, 0])
            x[0] += hits
            x[1] += err.get(t, 0)
    samples = [(t, hh, e) for t, (hh, e) in sorted(agg.items())]
    hits, errs = sum(s[1] for s in samples), sum(s[2] for s in samples)
    covered = sum(1 for v in tot.values() if v > 0) * REF_STEP
    out.update(hours_with_traffic=round(covered / 3600, 1), hits=hits, errors=errs,
               pooled_rate_pct=pct(errs / hits) if hits else None, usable=covered >= MIN_REFERENCE_HOURS * 3600)
    prof = profile(samples, step)
    # Buckets in the reference that would themselves count as elevated. Many of them mean the Hostname's errors
    # come in recurring bursts (the window's elevated_bucket_share can be compared with this share).
    out["elevated_buckets_in_reference"] = sum(
        1 for t, hh, e in samples
        if classify({"hits": hh, "errors": e}, band_at(prof, t)) in ("elevated", "impact"))
    out["elevated_bucket_share"] = round(out["elevated_buckets_in_reference"] / len(samples), 3) if samples else None
    return out, prof


def baseline_summary(prof, source, reliable, step):
    bands = list(prof["hours"].values()) if prof["hours"] else [prof["pooled"]]
    vals = [b["baseline"] for b in bands if b["baseline"] is not None]
    return {"method": ("request-weighted median of reference error rates per UTC hour of day (+-1 h), "
                       if prof["hours"] else "request-weighted median of reference error rates, all hours, ")
                      + f"at {step}-second buckets",
            "source": source, "reliable": reliable,
            "range_pct": [pct(min(vals)), pct(max(vals))] if vals else None,
            "all_hours_rate_pct": pct(prof["pooled"]["baseline"]),
            "hours_using_all_hours_baseline": sorted(hh for hh, b in (prof["hours"] or {}).items()
                                                     if b.get("pooled_fallback")),
            "hours_with_zero_error_median": sorted(hh for hh, b in (prof["hours"] or {}).items() if b["zero_bound"])
                                            if prof["hours"] else ([] if not prof["pooled"]["zero_bound"] else ["all"])}


# ---------- episodes ----------

def runs(grid, state):
    """Maximal runs of consecutive elevated buckets. A bucket without rows ends a run."""
    out, cur = [], None
    for i, t in enumerate(grid):
        if state[t] in ("elevated", "impact"):
            if cur is None:
                cur = [i, i]
                out.append(cur)
            else:
                cur[1] = i
        else:
            cur = None
    return out


def breakdown(h, first, last_end):
    rows = query("breakdown", first, last_end, ["cpcode", "responseCode"], [host_filter(h), class_filter()], 2000)
    codes, cps = {}, {}
    for r in rows:
        e, o = r.get("edgeHitsSum") or 0, r.get("originHitsSum") or 0
        c = codes.setdefault(r.get("responseCode"), [0, 0])
        c[0] += e
        c[1] += o
        cps[r.get("cpcode")] = cps.get(r.get("cpcode"), 0) + e
    top_codes = sorted(codes.items(), key=lambda kv: -kv[1][0])
    top_cps = sorted(cps.items(), key=lambda kv: -kv[1])
    return {"response_codes": [{"code": k, "edge_hits": v[0], "origin_hits": v[1],
                                "origin_to_edge_hits_ratio": round(v[1] / v[0], 3) if v[0] else None}
                               for k, v in top_codes[:MAX_CODES]],
            "response_codes_truncated": len(top_codes) > MAX_CODES,
            "affected_cpcodes": [{"cpcode": k, "errors": v} for k, v in top_cps[:MAX_CPCODES]],
            "affected_cpcodes_truncated": len(top_cps) > MAX_CPCODES}


def zoom_window(target, step, span, window_end):
    """A 5-minute follow-up covering `span` buckets ending one bucket after `target` (or at the window's end)."""
    end = min(target + step, window_end)
    begin = target - (span - 1) * step
    return {"end": iso(end), "days": round((end - begin) / 86400, 6), "covers": [iso(begin), iso(end)]}


def episode(grid, pts, state, prof, run, step, now, window_end, frac):
    i, j = run
    bend = lambda t: min(t + step, window_end)  # a bucket's end; only the last bucket can be partial
    ts_ = grid[i:j + 1]
    xs = [pts[t] for t in ts_]
    first = grid[i]
    impact = [t for t in ts_ if state[t] == "impact"]
    first_impact = impact[0] if impact else None
    before = state[grid[i - 1]] if i > 0 else None
    # The rise began between the start of the last normal bucket and the end of the first elevated one.
    # Before the window, or after a bucket without rows, the earliest bound is unknown.
    earliest = first - step if before == "normal" else None
    hits, errs = sum(x["hits"] for x in xs), sum(x["errors"] for x in xs)
    eo = sum(x["error_origin_hits"] for x in xs)
    peak_t = max(ts_, key=lambda t: rate(pts[t]))
    peak_band = band_at(prof, peak_t)
    normal = [(band_at(prof, t)["normal_hits"] or 0) * frac.get(t, 1.0) for t in ts_]
    anchor = bend(first_impact if first_impact is not None else first)
    e = {
        "possible_rise_start": iso(first),
        "first_impact_bucket": iso(first_impact) if first_impact is not None else None,
        "onset_interval": {"earliest": iso(earliest) if earliest is not None else None, "latest": iso(bend(first))},
        "onset_before_window": i == 0,
        "onset_after_missing_rows": before == "no_rows",
        "end": iso(bend(grid[j])),
        "ongoing_at_window_end": bend(grid[j]) >= window_end,
        "crossed_impact_threshold": first_impact is not None,
        "buckets": len(ts_), "elevated_buckets": len(ts_) - len(impact), "impact_buckets": len(impact),
        "hits": hits, "errors": errs,
        "error_rate_pct": pct(errs / hits) if hits else None,
        "peak_rate_pct": pct(rate(pts[peak_t])), "peak_at": iso(peak_t),
        "baseline_at_peak_pct": pct(peak_band["baseline"]),
        "peak_vs_baseline": round(rate(pts[peak_t]) / peak_band["baseline"], 1) if peak_band["baseline"] else None,
        "peak_errors": pts[peak_t]["errors"],
        "errors_needed_at_peak": errors_needed(pts[peak_t], peak_band),
        "peak_reference_percentile": round(100.0 * sum(1 for r in peak_band["rates"] if r < rate(pts[peak_t]))
                                           / len(peak_band["rates"]), 1) if peak_band["rates"] else None,
        "excess_errors": int(sum(pts[t]["errors"] - (band_at(prof, t)["baseline"] or 0) * pts[t]["hits"] for t in ts_)),
        "traffic_vs_reference_median": round(hits / sum(normal), 1) if all(normal) else None,
        "peak_bucket_traffic_vs_reference_median":
            round(max(x["hits"] / n for x, n in zip(xs, normal)), 1) if all(normal) else None,
        "origin_to_edge_hits_ratio": round(eo / errs, 3) if errs else None,
        "provisional": bend(grid[j]) > now - PROVISIONAL_S,
        "change_window": {"end": iso(anchor),
                          "days": round(1 + (anchor - (earliest if earliest is not None else first)) / 86400, 3)},
        "zoom": None,
    }
    if step > 300:
        # Follow-ups at 5-minute buckets. Onset: the last normal bucket and the first elevated one.
        # Impact (or, without one, the peak): the coarse bucket a short burst may be averaged into.
        z = {"onset": zoom_window(first, step, 2, window_end)}
        if first_impact is not None:
            z["impact"] = zoom_window(first_impact, step, 1, window_end)
        else:
            z["peak"] = zoom_window(peak_t, step, 1, window_end)
        e["zoom"] = z
    return e


def ranges(ts_, step, window_end):
    out = []
    for t in ts_:
        if out and out[-1][1] == t:
            out[-1][1] = min(t + step, window_end)
        else:
            out.append([t, min(t + step, window_end)])
    return [[iso(a), iso(b)] for a, b in out]


def downsample(grid, pts, step):
    n = max(1, -(-len(grid) // MAX_POINTS))
    out = []
    for k in range(0, len(grid), n):
        chunk = grid[k:k + n]
        xs = [pts[t] for t in chunk if t in pts]
        hits, errs = sum(x["hits"] for x in xs), sum(x["errors"] for x in xs)
        out.append([iso(chunk[0]), hits, errs, pct(errs / hits) if hits else None,
                    pct(max((rate(x) for x in xs), default=0.0)) if xs else None, len(chunk) - len(xs)])
    return {"point_seconds": n * step,
            "columns": ["start", "hits", "errors", "error_rate_pct", "max_bucket_rate_pct", "buckets_without_rows"],
            "points": out}


# ---------- record ----------

def spike_record(host, req_end, days, ref_end_input):
    h = host.strip().lower().rstrip(".")
    if "://" in h:
        h = h.split("://", 1)[1]
    h = h.split("/", 1)[0].split(":", 1)[0]
    if h.startswith("*."):
        return {"status": "WILDCARD", "hostname": h,
                "error": "Traffic is reported per requested Hostname. Ask for a concrete Hostname."}
    started = time.time()
    now = int(started)
    req_days = float(days)
    days = min(req_days, RETENTION_DAYS)
    tdim, step = granularity(days)
    req_start = req_end - int(req_days * 86400)
    latest = (now - FRESH_EXCLUDE_S) // REF_STEP * REF_STEP  # newest data that is analyzed
    fresh = min(req_end, latest) // REF_STEP * REF_STEP  # analyzed end
    end = fresh // step * step  # end of the last whole bucket; hourly and daily windows add a partial one after it
    oldest = (now - RETENTION_DAYS * 86400) // step * step + step
    if ref_end_input is None:
        # The reference is the REFERENCE_DAYS before the window and must itself be within retention.
        ref_oldest = (now - RETENTION_DAYS * 86400) // 86400 * 86400 + 86400
        oldest = max(oldest, -(-(ref_oldest + REFERENCE_DAYS * 86400) // step) * step)
    start = max(req_start // step * step, oldest)
    requested = {"start": iso(req_start), "end": iso(req_end), "days": req_days}
    limits = {"latest_analyzable_end": iso(latest), "earliest_analyzable_start": iso(oldest),
              "max_window_days": MAX_WINDOW_DAYS}
    if end - start < step:
        if req_end < oldest + step:
            return {"status": "OUT_OF_RETENTION", "hostname": h, "requested_window": requested, **limits,
                    "error": f"The traffic report keeps {RETENTION_DAYS} days of data, and the comparison needs the "
                             f"{REFERENCE_DAYS} days before the window, so a window can't start before "
                             f"{iso(oldest)}."}
        return {"status": "TOO_RECENT", "hostname": h, "requested_window": requested, **limits,
                "error": f"Data from the last {FRESH_EXCLUDE_S // 60} minutes is still arriving and is not analyzed. "
                         f"The newest analyzable data ends at {iso(latest)}."}

    ref_end = to_epoch(ref_end_input) if ref_end_input is not None else start
    ref, ref_prof = reference(h, ref_end, ref_end_input is not None, step, now)
    overlaps = to_epoch(ref["end"]) > start
    pts = buckets(query("window", start, end, [tdim, "responseClass"], [host_filter(h)]), tdim)
    grid = list(range(start, end, step))
    pts = {t: x for t, x in pts.items() if start <= t < end}
    # An hourly or daily bucket that the analyzed end cuts through: fill it from 5-minute data rather than drop
    # it, since that last stretch is often the one the user is asking about.
    frac, partial = {}, None
    if fresh > end:
        tail = buckets(query("window_tail", end, fresh, ["time5minutes", "responseClass"], [host_filter(h)]),
                       "time5minutes")
        tail = [x for t, x in tail.items() if end <= t < fresh]
        grid.append(end)
        frac[end] = (fresh - end) / step
        partial = {"start": iso(end), "end": iso(fresh), "covers_share": round(frac[end], 4)}
        if tail:
            pts[end] = {k: sum(x[k] for x in tail) for k in ("hits", "errors", "error_origin_hits")}
    total = sum(x["hits"] for x in pts.values())
    if not total:
        return {"status": "NO_TRAFFIC", "hostname": h, "requested_window": requested,
                "analyzed_window": {"start": iso(start), "end": iso(fresh)}}

    reasons = []
    if not ref["usable"]:
        reasons.append("insufficient_reference")
    if overlaps:
        reasons.append("reference_overlaps_window")
    reliable = not reasons
    if reliable:
        prof, source = ref_prof, "reference"
    else:  # A baseline from the window itself can't tell an incident from normal: never reliable.
        prof = profile([(t, x["hits"], x["errors"]) for t, x in pts.items() if x["hits"]], 86400)
        source = "window_fallback"

    state = {t: classify(pts.get(t), band_at(prof, t)) for t in grid}
    eps = [episode(grid, pts, state, prof, r, step, now, fresh, frac) for r in runs(grid, state)]
    ranked = sorted(eps, key=lambda e: (not e["crossed_impact_threshold"], -e["excess_errors"]))
    # Breakdowns go to the episodes that matter most: impact first, then by excess errors.
    for e in ranked[:MAX_BREAKDOWNS]:
        if time.time() - started > BREAKDOWN_DEADLINE:
            e["breakdown_skipped"] = "time budget"
            continue
        try:
            e.update(breakdown(h, to_epoch(e["possible_rise_start"]), to_epoch(e["end"])))
        except Incomplete as ex:
            e["breakdown_skipped"] = "incomplete: " + str(ex)[:200]
        except Exception as ex:
            e["breakdown_skipped"] = "time budget" if "time budget" in str(ex) else "error: " + str(ex)[:200]
    listed = sorted(ranked[:MAX_LISTED_EPISODES], key=lambda e: e["possible_rise_start"])

    impact_count = sum(1 for e in eps if e["crossed_impact_threshold"])
    if not reliable:
        conclusion = "inconclusive"
    elif impact_count:
        conclusion = "impact_threshold_crossed"
    elif eps:
        conclusion = "elevated_below_impact_threshold"
    else:
        conclusion = "no_increase_detected"
    missing = [t for t in grid if state[t] == "no_rows"]
    errs = sum(x["errors"] for x in pts.values())
    # The smallest rise each bucket could show, as a multiple of its baseline: at least ELEVATED_FACTOR, larger
    # where the bucket had too few requests for a smaller rise to stand out from chance.
    multiples = [errors_needed(pts[t], band_at(prof, t)) / (band_at(prof, t)["baseline"] * pts[t]["hits"])
                 for t in grid if t in pts and pts[t]["hits"] and band_at(prof, t)["baseline"]]
    with_rows = len(grid) - len(missing)
    return {
        "status": "OK",
        "hostname": h,
        "error_class": ERROR_CLASS,
        "conclusion": conclusion,
        "inconclusive_reasons": reasons,
        "requested_window": requested,
        "analyzed_window": {"start": iso(start), "end": iso(fresh), "days": round((fresh - start) / 86400, 3),
                            "granularity": tdim, "bucket_seconds": step, "buckets_expected": len(grid),
                            "buckets_with_rows": len(grid) - len(missing), "buckets_without_rows": len(missing),
                            "partial_last_bucket": partial,
                            "recent_buckets_excluded": req_end > fresh,
                            "start_clamped": req_start // step * step < start,
                            "provisional_after": iso(now - PROVISIONAL_S)},
        "no_rows_ranges": ranges(missing, step, fresh)[:MAX_RANGES],
        "granularity_may_hide_bursts": step > 300,
        "totals": {"hits": total, "errors": errs, "error_rate_pct": pct(errs / total)},
        "baseline": baseline_summary(prof, source, reliable, step),
        "reference": ref,
        "policy": {"elevated_factor": ELEVATED_FACTOR, "chance": CHANCE, "impact_delta_pct": IMPACT_DELTA_PCT,
                   "bucket_seconds": step, "hour_of_day": "UTC",
                   "smallest_detectable_multiple_range":
                       [round(min(multiples), 1), round(max(multiples), 1)] if multiples else None},
        "elevated_bucket_share": round(sum(e["buckets"] for e in eps) / with_rows, 3) if with_rows else None,
        "episode_count": len(eps),
        "impact_episode_count": impact_count,
        "episodes": listed,
        "episodes_not_listed": len(eps) - len(listed),
        "series": downsample(grid, pts, step),
        "queries_used": QUERIES[0],
        "limits": limits,
        "checked_at": iso(now),
    }


def validate(rec):
    """Internal consistency checks. A failed check means a bug in this script, not in the data."""
    p = []
    if rec.get("status") != "OK":
        return p
    eps = rec["episodes"]
    if rec["episode_count"] != len(eps) + rec["episodes_not_listed"]:
        p.append("episode count mismatch")
    if any(e["errors"] > e["hits"] for e in eps):
        p.append("episode errors exceed hits")
    if [e["possible_rise_start"] for e in eps] != sorted(e["possible_rise_start"] for e in eps):
        p.append("episodes not in time order")
    for e in eps:
        o = e["onset_interval"]
        if o["earliest"] and not o["earliest"] < e["possible_rise_start"] < o["latest"]:
            p.append("onset interval doesn't contain possible_rise_start")
        if e["first_impact_bucket"] and e["first_impact_bucket"] < e["possible_rise_start"]:
            p.append("impact before rise")
        if e["crossed_impact_threshold"] != (e["first_impact_bucket"] is not None):
            p.append("impact flag inconsistent")
        if (e["zoom"] is not None) != rec["granularity_may_hide_bursts"]:
            p.append("zoom windows inconsistent with granularity")
    expected = ("inconclusive" if rec["inconclusive_reasons"] else
                "impact_threshold_crossed" if rec["impact_episode_count"] else
                "elevated_below_impact_threshold" if rec["episode_count"] else "no_increase_detected")
    if rec["conclusion"] != expected:
        p.append("conclusion inconsistent with episodes")
    if rec["baseline"]["source"] == "window_fallback" and rec["baseline"]["reliable"]:
        p.append("window fallback marked reliable")
    aw = rec["analyzed_window"]
    if aw["buckets_with_rows"] + aw["buckets_without_rows"] != aw["buckets_expected"]:
        p.append("bucket counts don't add up")
    return p


# ---------- main ----------

if HOSTNAME.startswith("<"):
    result = {"status": "NO_HOSTNAME", "error": "HOSTNAME was not set. Ask the user for one."}
elif ERROR_CLASS not in ("5xx", "4xx"):
    result = {"status": "BAD_INPUT", "error": "ERROR_CLASS must be \"5xx\" or \"4xx\"."}
else:
    try:
        result = spike_record(HOSTNAME, to_epoch(WINDOW_END), WINDOW_DAYS, REFERENCE_END)
        problems = validate(result)
        if problems:
            result = {"status": "INVALID_RECORD", "problems": problems, "record": result}
    except Incomplete as ex:
        result = {"status": "INCOMPLETE", "hostname": HOSTNAME,
                  "error": "A report response was truncated, so no conclusion is drawn. " + str(ex),
                  "queries_used": QUERIES[0]}
    except Rejected as ex:
        result = {"status": "REJECTED", "hostname": HOSTNAME, **ex.args[0], "queries_used": QUERIES[0]}
