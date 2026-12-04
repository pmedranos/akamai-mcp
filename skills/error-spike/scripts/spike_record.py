# error-spike: a Hostname's error rate vs a reference week, in the Akamai MCP Server's `execute` sandbox.
# Kept compact to fit execute's code-size limit. README.md explains the method.

# ==================== EDIT ONLY THESE FIVE LINES ====================
HOSTNAME = "<paste the Hostname exactly as the user gave it>"
WINDOW_END = None     # None = now. Otherwise an ISO time ("2026-11-04T02:00:00Z") or Unix epoch seconds.
WINDOW_DAYS = 7       # How far back from WINDOW_END to look (max 85). Hours as a fraction: 6 h = 6/24.
ERROR_CLASS = "5xx"   # Response class to track: "5xx" or "4xx".
REFERENCE_END = None  # None on the main run. Follow-ups: copy REFERENCE_END from the main run's follow_ups.
# ============== POLICY: CHANGE ONLY WHEN THE USER ASKS ===============
ELEVATED_FACTOR = 2.0     # elevated: rate >= ELEVATED_FACTOR x the baseline for that UTC hour of day ...
CHANCE = 0.0001           # ... and that many errors, at the baseline rate, happen by chance less often than this
IMPACT_DELTA_PCT = 1.0    # impact threshold: elevated and rate >= baseline + IMPACT_DELTA_PCT percentage points
# ============== DO NOT CHANGE ANYTHING BELOW THIS LINE ===============

import json, math, time
from datetime import datetime, timezone

REPORT = {"productFamily": "delivery", "reportingArea": "traffic", "report": "current"}
RETENTION_DAYS, REFERENCE_DAYS = 92, 7
MAX_WINDOW_DAYS = RETENTION_DAYS - REFERENCE_DAYS
REF_STEP = 300
MIN_REFERENCE_HOURS = 24      # less reference traffic: no reliable baseline (inconclusive)
MIN_BAND_DAYS = 3             # an hour seen on fewer days uses the all-hours baseline
FRESH_EXCLUDE_S = 15 * 60     # not analyzed: Akamai's target is 95% complete within 15 min
PROVISIONAL_S = 6 * 3600      # provisional: 99% within 6 h
ROW_LIMIT = 50000
MAX_BREAKDOWNS, BREAKDOWN_DEADLINE = 2, 15  # breakdown queries; no new one after 15 s (execute: ~25 s of calls)
MAX_LISTED, MAX_POINTS, MAX_CODES, MAX_RANGES = 10, 48, 8, 10
QUERIES = [0]


class Incomplete(Exception):
  pass


class Rejected(Exception):
  pass


def to_epoch(v):
  if v is None:
    return int(time.time())
  if isinstance(v, (int, float)) or str(v).strip().isdigit():
    return int(v)
  d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
  return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


def iso(e):
  return datetime.fromtimestamp(e, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def granularity(days):
  return ("time5minutes", 300) if days <= 2 else ("time1hour", 3600) if days <= 14 else ("time1day", 86400)


def utc_hour(t):
  return (t // 3600) % 24


def query(label, start, end, dims, filters, limit=ROW_LIMIT):
  QUERIES[0] += 1
  r = call_tool("report_get_report_data", dict(REPORT, start=iso(start), end=iso(end), dimensions=dims,
      metrics=["edgeHitsSum", "originHitsSum"], filters=filters, limit=limit))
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


def weighted_median(pairs):  # (value, weight): a sparse bucket weighs less than a busy one
  pairs = sorted(p for p in pairs if p[1] > 0)
  total, acc = sum(w for _, w in pairs), 0
  for v, w in pairs:
    acc += w
    if acc * 2 >= total:
      return v
  return 0.0


def pct(x):  # 4 decimals, or 3 significant digits for smaller rates
  if x is None:
    return None
  v = 100.0 * x
  return round(v, max(4, 2 - math.floor(math.log10(abs(v))))) if v else 0.0


def rate(x):
  return x["errors"] / x["hits"] if x["hits"] else 0.0


def buckets(rows, tdim):
  b = {}
  for r in rows:
    x = b.setdefault(int(r[tdim]), {"hits": 0, "errors": 0, "error_origin_hits": 0})
    x["hits"] += r.get("edgeHitsSum") or 0
    if r.get("responseClass") == ERROR_CLASS:
      x["errors"] += r.get("edgeHitsSum") or 0
      x["error_origin_hits"] += r.get("originHitsSum") or 0
  return b


def band(samples):
  # (start, hits, errors). Zero median: the average rate, or 3/requests (rule of three) with no errors at all
  if not samples:
    return {"baseline": None, "normal_hits": None, "samples": 0, "days": 0, "rates": [], "zero_bound": False}
  med = weighted_median([(e / h, h) for _, h, e in samples])
  hits, errs = sum(s[1] for s in samples), sum(s[2] for s in samples)
  hs = sorted(s[1] for s in samples)
  return {"baseline": med or (errs or 3.0) / hits, "zero_bound": not med, "normal_hits": hs[len(hs) // 2],
    "samples": len(samples), "days": len({t // 86400 for t, _, _ in samples}),
    "rates": sorted(e / h for _, h, e in samples)}


def profile(samples, step):  # daily buckets span all hours: one band
  pooled, hours = band(samples), {}
  if step < 86400:
    for hh in range(24):
      b = band([s for s in samples if (utc_hour(s[0]) - hh) % 24 in (0, 1, 23)])
      hours[hh] = b if b["days"] >= MIN_BAND_DAYS else dict(pooled, pooled_fallback=True)
  return {"pooled": pooled, "hours": hours}


def band_at(prof, t):
  return prof["hours"][utc_hour(t)] if prof["hours"] else prof["pooled"]


def _z(p):  # normal quantile for an upper tail p
  lo, hi = 0.0, 10.0
  for _ in range(60):
    mid = (lo + hi) / 2
    lo, hi = (mid, hi) if 0.5 * math.erfc(mid / math.sqrt(2)) > p else (lo, mid)
  return hi


Z = _z(CHANCE)


def chance_errors(mu):
  # fewest errors reached with probability <= CHANCE (Poisson; skew-corrected normal from mu = 50)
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
  begin = max(end - REFERENCE_DAYS * 86400, (now - RETENTION_DAYS * 86400) // 86400 * 86400 + 86400)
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
  states = [classify({"hits": hh, "errors": e}, band_at(prof, t)) for t, hh, e in samples]
  out["elevated_buckets_in_reference"] = sum(1 for x in states if x in ("elevated", "impact"))
  out["elevated_bucket_share"] = round(states.count("elevated") / len(samples), 3) if samples else None
  return out, prof


def baseline_summary(prof, source, reliable, step):
  hours = prof["hours"]
  vals = [b["baseline"] for b in (hours.values() if hours else [prof["pooled"]]) if b["baseline"] is not None]
  return {"method": ("request-weighted median of reference error rates per UTC hour of day (+-1 h), " if hours else
      "request-weighted median of reference error rates, all hours, ") + f"at {step}-second buckets",
    "source": source, "reliable": reliable,
    "range_pct": [pct(min(vals)), pct(max(vals))] if vals else None,
    "all_hours_rate_pct": pct(prof["pooled"]["baseline"]),
    "hours_using_all_hours_baseline": sorted(k for k, b in hours.items() if b.get("pooled_fallback")),
    "hours_with_zero_error_median": sorted(k for k, b in hours.items() if b["zero_bound"]) if hours
    else (["all"] if prof["pooled"]["zero_bound"] else [])}


def runs(grid, state):  # consecutive elevated buckets
  out, cur = [], None
  for i, t in enumerate(grid):
    if state[t] in ("elevated", "impact"):
      if cur is None:
        cur = [i, i]
        out.append(cur)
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
  tc = sorted(codes.items(), key=lambda kv: -kv[1][0])
  tp = sorted(cps.items(), key=lambda kv: -kv[1])
  return {"response_codes": [{"code": k, "edge_hits": v[0], "origin_hits": v[1],
      "origin_to_edge_hits_ratio": round(v[1] / v[0], 3) if v[0] else None}
      for k, v in tc[:MAX_CODES]],
    "response_codes_truncated": len(tc) > MAX_CODES,
    "affected_cpcodes": [{"cpcode": k, "errors": v} for k, v in tp[:MAX_CODES]],
    "affected_cpcodes_truncated": len(tp) > MAX_CODES}


def zoom_window(target, step, span, window_end):
  end = min(target + step, window_end)
  begin = target - (span - 1) * step
  return {"end": iso(end), "days": round((end - begin) / 86400, 6), "covers": [iso(begin), iso(end)]}


def episode(grid, pts, state, prof, run, step, now, window_end, frac):
  i, j = run
  bend = lambda t: min(t + step, window_end)  # only the last bucket can be partial
  ts_ = grid[i:j + 1]
  xs = [pts[t] for t in ts_]
  first = grid[i]
  impact = [t for t in ts_ if state[t] == "impact"]
  fi = impact[0] if impact else None
  before = state[grid[i - 1]] if i > 0 else None
  earliest = first - step if before == "normal" else None
  hits, errs = sum(x["hits"] for x in xs), sum(x["errors"] for x in xs)
  eo = sum(x["error_origin_hits"] for x in xs)
  pk = max(ts_, key=lambda t: rate(pts[t]))
  pb = band_at(prof, pk)
  normal = [(band_at(prof, t)["normal_hits"] or 0) * frac.get(t, 1.0) for t in ts_]
  anchor = bend(fi if fi is not None else first)
  e = {"possible_rise_start": iso(first), "first_impact_bucket": iso(fi) if fi is not None else None,
    "onset_interval": {"earliest": iso(earliest) if earliest is not None else None, "latest": iso(bend(first))},
    "onset_before_window": i == 0, "onset_after_missing_rows": before == "no_rows",
    "end": iso(bend(grid[j])), "ongoing_at_window_end": bend(grid[j]) >= window_end,
    "crossed_impact_threshold": fi is not None,
    "buckets": len(ts_), "elevated_buckets": len(ts_) - len(impact), "impact_buckets": len(impact),
    "hits": hits, "errors": errs, "error_rate_pct": pct(errs / hits) if hits else None,
    "peak_rate_pct": pct(rate(pts[pk])), "peak_at": iso(pk), "baseline_at_peak_pct": pct(pb["baseline"]),
    "peak_vs_baseline": round(rate(pts[pk]) / pb["baseline"], 1) if pb["baseline"] else None,
    "peak_errors": pts[pk]["errors"], "errors_needed_at_peak": errors_needed(pts[pk], pb),
    "peak_reference_percentile": round(100.0 * sum(1 for r in pb["rates"] if r < rate(pts[pk]))
      / len(pb["rates"]), 1) if pb["rates"] else None,
    "excess_errors": int(sum(pts[t]["errors"] - (band_at(prof, t)["baseline"] or 0) * pts[t]["hits"] for t in ts_)),
    "traffic_vs_reference_median": round(hits / sum(normal), 1) if all(normal) else None,
    "peak_bucket_traffic_vs_reference_median":
    round(max(x["hits"] / n for x, n in zip(xs, normal)), 1) if all(normal) else None,
    "origin_to_edge_hits_ratio": round(eo / errs, 3) if errs else None,
    "provisional": bend(grid[j]) > now - PROVISIONAL_S,
    "change_window": {"end": iso(anchor),
      "days": round(1 + (anchor - (earliest if earliest is not None else first)) / 86400, 3)},
    "zoom": None}
  if step > 300:
    e["zoom"] = {"onset": zoom_window(first, step, 2, window_end)}
    e["zoom"]["impact" if fi is not None else "peak"] = zoom_window(fi if fi is not None else pk, step, 1,
      window_end)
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
  n, out = max(1, -(-len(grid) // MAX_POINTS)), []
  for k in range(0, len(grid), n):
    chunk = grid[k:k + n]
    xs = [pts[t] for t in chunk if t in pts]
    hits, errs = sum(x["hits"] for x in xs), sum(x["errors"] for x in xs)
    out.append([iso(chunk[0]), hits, errs, pct(errs / hits) if hits else None,
        pct(max(rate(x) for x in xs)) if xs else None, len(chunk) - len(xs)])
  return {"point_seconds": n * step,
    "columns": ["start", "hits", "errors", "error_rate_pct", "max_bucket_rate_pct", "buckets_without_rows"],
    "points": out}


def follow_ups(listed, conclusion, reliable, step, ref, given, req_end, req_days, start, req_start):
  out = []
  if not reliable or given or not listed:
    return out
  if step > 300:
    imp = [e for e in listed if e["crossed_impact_threshold"]]
    e = imp[0] if imp else max(listed, key=lambda x: x["excess_errors"])
    w = "impact" if imp else "peak"
    out.append({"type": "zoom", "episode": e["possible_rise_start"], "window": w, "WINDOW_END": e["zoom"][w]["end"],
        "WINDOW_DAYS": e["zoom"][w]["days"], "REFERENCE_END": ref["end"]})
  if any(e["onset_before_window"] for e in listed) and req_start >= start and req_days < MAX_WINDOW_DAYS:
    out.append({"type": "widen", "WINDOW_END": iso(req_end), "WINDOW_DAYS": min(req_days * 2, MAX_WINDOW_DAYS),
        "REFERENCE_END": None})
  return out


def spike_record(host, req_end, days, ref_end_input):
  h = host.strip().lower().rstrip(".")
  h = (h.split("://", 1)[1] if "://" in h else h).split("/", 1)[0].split(":", 1)[0]
  if h.startswith("*."):
    return {"status": "WILDCARD", "hostname": h,
      "error": "Traffic is reported per requested Hostname. Ask for a concrete Hostname."}
  started = time.time()
  now = int(started)
  req_days = float(days)
  tdim, step = granularity(min(req_days, RETENTION_DAYS))
  req_start = req_end - int(req_days * 86400)
  latest = (now - FRESH_EXCLUDE_S) // REF_STEP * REF_STEP
  fresh = min(req_end, latest) // REF_STEP * REF_STEP  # analyzed end
  end = fresh // step * step  # a partial last bucket is filled from 5-minute data
  oldest = (now - RETENTION_DAYS * 86400) // step * step + step
  if ref_end_input is None:  # the reference must be within retention
    ref_oldest = (now - RETENTION_DAYS * 86400) // 86400 * 86400 + 86400
    oldest = max(oldest, -(-(ref_oldest + REFERENCE_DAYS * 86400) // step) * step)
  start = max(req_start // step * step, oldest)
  requested = {"start": iso(req_start), "end": iso(req_end), "days": req_days}
  limits = {"latest_analyzable_end": iso(latest), "earliest_analyzable_start": iso(oldest),
    "max_window_days": MAX_WINDOW_DAYS}
  if end - start < step:
    if req_end < oldest + step:
      return {"status": "OUT_OF_RETENTION", "hostname": h, "requested_window": requested, **limits,
        "error": f"Retention is {RETENTION_DAYS} days and the reference needs {REFERENCE_DAYS}."}
    return {"status": "TOO_RECENT", "hostname": h, "requested_window": requested, **limits,
      "error": f"The last {FRESH_EXCLUDE_S // 60} minutes are still arriving."}

  given = ref_end_input is not None
  ref, ref_prof = reference(h, to_epoch(ref_end_input) if given else start, given, step, now)
  pts = buckets(query("window", start, end, [tdim, "responseClass"], [host_filter(h)]), tdim)
  grid = list(range(start, end, step))
  pts = {t: x for t, x in pts.items() if start <= t < end}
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

  reasons = (["insufficient_reference"] if not ref["usable"] else []) + \
    (["reference_overlaps_window"] if to_epoch(ref["end"]) > start else [])
  reliable = not reasons
  # a baseline from the window itself is never reliable
  prof = ref_prof if reliable else profile([(t, x["hits"], x["errors"]) for t, x in pts.items() if x["hits"]], 86400)
  state = {t: classify(pts.get(t), band_at(prof, t)) for t in grid}
  eps = [episode(grid, pts, state, prof, r, step, now, fresh, frac) for r in runs(grid, state)]
  ranked = sorted(eps, key=lambda e: (not e["crossed_impact_threshold"], -e["excess_errors"]))
  for e in ranked[:MAX_BREAKDOWNS]:  # impact first, then by excess errors
    if time.time() - started > BREAKDOWN_DEADLINE:
      e["breakdown_skipped"] = "time budget"
      continue
    try:
      e.update(breakdown(h, to_epoch(e["possible_rise_start"]), to_epoch(e["end"])))
    except Incomplete as ex:
      e["breakdown_skipped"] = "incomplete: " + str(ex)[:200]
    except Exception as ex:
      e["breakdown_skipped"] = "time budget" if "time budget" in str(ex) else "error: " + str(ex)[:200]
  listed = sorted(ranked[:MAX_LISTED], key=lambda e: e["possible_rise_start"])
  n_imp = sum(1 for e in eps if e["crossed_impact_threshold"])
  conclusion = ("inconclusive" if not reliable else "impact_threshold_crossed" if n_imp else
    "elevated_below_impact_threshold" if eps else "no_increase_detected")
  missing = [t for t in grid if state[t] == "no_rows"]
  errs = sum(x["errors"] for x in pts.values())
  # smallest detectable rise per bucket, x baseline
  mult = [errors_needed(pts[t], band_at(prof, t)) / (band_at(prof, t)["baseline"] * pts[t]["hits"])
    for t in grid if t in pts and pts[t]["hits"] and band_at(prof, t)["baseline"]]
  with_rows = len(grid) - len(missing)
  w = round(sum(e["elevated_buckets"] for e in eps) / with_rows, 3) if with_rows else None
  r = ref.get("elevated_bucket_share")
  bursts = ("none" if not reliable or w is None or r is None or w < 0.05 else
    "recurring" if r >= 0.05 and w <= 2 * r else "more_frequent")
  return {"status": "OK", "hostname": h, "error_class": ERROR_CLASS, "conclusion": conclusion,
    "inconclusive_reasons": reasons, "requested_window": requested,
    "analyzed_window": {"start": iso(start), "end": iso(fresh), "days": round((fresh - start) / 86400, 3),
      "granularity": tdim, "bucket_seconds": step, "buckets_expected": len(grid),
      "buckets_with_rows": with_rows, "buckets_without_rows": len(missing),
      "partial_last_bucket": partial, "recent_buckets_excluded": req_end > fresh,
      "start_clamped": req_start // step * step < start,
      "provisional_after": iso(now - PROVISIONAL_S)},
    "no_rows_ranges": ranges(missing, step, fresh)[:MAX_RANGES],
    "granularity_may_hide_bursts": step > 300,
    "totals": {"hits": total, "errors": errs, "error_rate_pct": pct(errs / total)},
    "baseline": baseline_summary(prof, "reference" if reliable else "window_fallback", reliable, step),
    "reference": ref,
    "policy": {"elevated_factor": ELEVATED_FACTOR, "chance": CHANCE, "impact_delta_pct": IMPACT_DELTA_PCT,
      "bucket_seconds": step, "hour_of_day": "UTC",
      "smallest_detectable_multiple_range": [round(min(mult), 1), round(max(mult), 1)] if mult else None},
    "elevated_bucket_share": w, "recurring_bursts": bursts,
    "episode_count": len(eps), "impact_episode_count": n_imp,
    "episodes": listed, "episodes_not_listed": len(eps) - len(listed),
    "series": downsample(grid, pts, step),
    "follow_ups": follow_ups(listed, conclusion, reliable, step, ref, given, req_end, req_days, start, req_start),
    "queries_used": QUERIES[0], "limits": limits, "checked_at": iso(now)}


WORDS = {"impact_threshold_crossed": "the error rate rose above its baseline and crossed the impact threshold",
  "elevated_below_impact_threshold": "the error rate rose above its baseline but stayed below the impact threshold",
  "no_increase_detected": "no bucket passed the elevation test",
  "inconclusive": "inconclusive, because there is no reliable baseline"}


def _t(s):
  return f"{s[:10]} {s[11:16]}Z" if s else "unknown"


def _p(x):
  return "n/a" if x is None else ("%.10f" % x).rstrip("0").rstrip(".") + "%"


def _x(x):
  return "n/a" if x is None else f"{x:,}×"


def _row(e):
  o, s, tv = e["onset_interval"], _t(e["possible_rise_start"]), e["traffic_vs_reference_median"]
  end = ("still ongoing" if e["ongoing_at_window_end"] else _t(e["end"])) + (" (provisional)" * e["provisional"])
  return "| %s | %s to %s | %s | %s | %s vs %s | %s at %s (%s) | %s |" % (
    "**%s**" % s if e["crossed_impact_threshold"] else s, _t(o["earliest"]), _t(o["latest"]),
    _t(e["first_impact_bucket"]) if e["first_impact_bucket"] else "none", end, _p(e["error_rate_pct"]),
    _p(e["baseline_at_peak_pct"]), _p(e["peak_rate_pct"]), _t(e["peak_at"]), _x(e["peak_vs_baseline"]),
    "n/a" if tv is None else "%s× (%s×)" % (tv, e["peak_bucket_traffic_vs_reference_median"]))


def _codes(e):
  n = "1 bucket" if e["buckets"] == 1 else f"{e['buckets']} buckets"
  out = ["", f"**{_t(e['possible_rise_start'])} to {_t(e['end'])}** "
    f"({'impact' if e['crossed_impact_threshold'] else 'elevated'}, {n}): {e['errors']:,} errors, "
    f"{e['excess_errors']:,} above the baseline."]
  if "breakdown_skipped" in e:
    return out + [f"- Codes unknown (breakdown skipped: {e['breakdown_skipped']})."]
  rc = ", ".join(f"{c['code']} ({c['edge_hits']:,})" for c in e["response_codes"][:5])
  cp = ", ".join(f"{c['cpcode']} ({c['errors']:,})" for c in e["affected_cpcodes"])
  return out + [f"- Response codes: {rc}{' and more' * e['response_codes_truncated']}.",
    f"- CP codes: {cp}{', list truncated' * e['affected_cpcodes_truncated']}.",
    f"- Origin-to-edge hits ratio: {e['origin_to_edge_hits_ratio']}."]


def render(rec):
  aw, req, ref, base, pol = (rec[k] for k in ("analyzed_window", "requested_window", "reference", "baseline", "policy"))
  eps, zoom, ok = rec["episodes"], ref["source"] == "given", rec["conclusion"] != "inconclusive"
  bk = {300: "5-minute", 3600: "hourly", 86400: "daily"}[aw["bucket_seconds"]]
  win, words = f"{_t(aw['start'])} to {_t(aw['end'])}", WORDS[rec["conclusion"]]
  top = max(eps, key=lambda e: (e["crossed_impact_threshold"], e["excess_errors"])) if eps else None
  why = f" ({', '.join(rec['inconclusive_reasons'])})" if rec["inconclusive_reasons"] else ""
  if zoom:
    out = [f"## Follow-up: {bk} zoom, {win}",
      f"Against the main run's reference ({_t(ref['start'])} to {_t(ref['end'])}): {words}{why}."]
  else:
    line = f"**{rec['hostname']}, {win} ({bk} buckets), {rec['error_class']}: {words}.**"
    if top and ok:
      line += (f" Largest peak: {_p(top['peak_rate_pct'])} at {_t(top['peak_at'])} vs "
        f"{_p(top['baseline_at_peak_pct'])} ({_x(top['peak_vs_baseline'])}).")
    pb, rg, sm = aw["partial_last_bucket"], base["range_pct"], pol["smallest_detectable_multiple_range"]
    dq = [(1, f"{aw['days']} days, {aw['buckets_with_rows']} of {aw['buckets_expected']} buckets with data."),
      (aw["recent_buckets_excluded"], f"Data after {_t(aw['end'])} is still arriving, not analyzed."),
      (aw["start_clamped"], f"Start moved from {_t(req['start'])} to fit the reference in retention."),
      (pb, pb and f"Last bucket ({_t(pb['start'])} to {_t(pb['end'])}): {pb['covers_share']:.0%}, 5-minute data."),
      (aw["buckets_without_rows"], f"{aw['buckets_without_rows']} buckets without rows (missing data or no "
        "traffic): " + ", ".join(f"{_t(a)} to {_t(b)}" for a, b in rec["no_rows_ranges"]) + "."),
      (aw["end"] > aw["provisional_after"], f"Provisional after {_t(aw['provisional_after'])}."),
      (1, f"Baseline (an estimate): {base['method']}, {_t(ref['start'])} to {_t(ref['end'])}, "
        f"{ref['hours_with_traffic']} h with traffic, {ref['hits']:,} requests"
        + (f", {_p(rg[0])} to {_p(rg[1])} across hours" if rg else "") + "."),
      (base["hours_using_all_hours_baseline"], f"UTC hours {base['hours_using_all_hours_baseline']}: all-hours "
        "baseline."),
      (base["hours_with_zero_error_median"], f"UTC hours {base['hours_with_zero_error_median']}: mostly "
        "error-free in the reference."),
      (ref["provisional"], "The reference is provisional."),
      (why, f"No reliable baseline{why}: nothing is called elevated."),
      (ref.get("elevated_buckets_in_reference"),
        f"The reference had {ref.get('elevated_buckets_in_reference') or 0:,} elevated buckets."),
      (1, f"Elevated: ≥ {pol['elevated_factor']}× the UTC-hour baseline and errors beyond chance (1 in "
        f"{round(1 / pol['chance']):,}). Impact: also ≥ baseline + {pol['impact_delta_pct']} point."
        + (f" Quietest buckets: rises below {_x(sm[1])} undetectable." if sm and sm[1] > 5 else ""))]
    out = [line, "", "## Data quality"] + [f"- {t}" for c, t in dq if c]
  if eps and ok:
    n = rec["episodes_not_listed"]
    out += ["", "" if zoom else "## Episodes",
      f"{rec['episode_count']} episodes, {rec['impact_episode_count']} of them crossed the impact threshold."
      + (f" {n} smaller ones not listed." if n else ""), "",
      "| Possible rise start | Onset interval | First impact bucket | End | Error rate vs baseline | Peak | "
      "Traffic vs reference median (busiest bucket) |", "|---|---|---|---|---|---|---|"]
    out += [_row(e) for e in eps]
    bd = [x for e in eps if "response_codes" in e or "breakdown_skipped" in e for x in _codes(e)]
    if bd:
      out += bd + ["", "Codes: top 2 episodes only. The origin-to-edge ratio divides two aggregate counts; it "
        "doesn't show which side produced the codes."]
    w, r, kind = rec["elevated_bucket_share"], ref.get("elevated_bucket_share"), rec["recurring_bursts"]
    if kind != "none":
      out += ["", (f"**Recurring bursts:** {w:.1%} of this window's buckets were elevated below the impact "
          f"threshold, vs {r:.1%} in the reference week: already there, still real errors.")
        if kind == "recurring" else
        f"**More frequent bursts:** {w:.1%} of buckets elevated below impact, vs {r:.1%} in the reference."]
  nxt = "" if not (eps and ok) else "\n".join(
    ["## Next step", "To check what changed, run the change-history skill with these windows (onset interval "
      "and first impact bucket, not an exact onset):",
      "", "| Episode | `WINDOW_END` | `WINDOW_DAYS` |", "|---|---|---|"]
    + [f"| {_t(e['possible_rise_start'])} | {e['change_window']['end']} | {e['change_window']['days']} |"
      for e in ([e for e in eps if e["crossed_impact_threshold"]] or [top])])
  return {"head": "\n".join(out), "next_step": nxt,
    "record_heading": f"### Follow-up record: zoom, {win}" if zoom else "## Spike record"}


if HOSTNAME.startswith("<"):
  result = {"status": "NO_HOSTNAME", "error": "HOSTNAME was not set. Ask the user for one."}
elif ERROR_CLASS not in ("5xx", "4xx"):
  result = {"status": "BAD_INPUT", "error": "ERROR_CLASS must be \"5xx\" or \"4xx\"."}
else:
  try:
    result = spike_record(HOSTNAME, to_epoch(WINDOW_END), WINDOW_DAYS, REFERENCE_END)
    if result["status"] == "OK":  # the record stays plain JSON in execute's output: paste it as shown
      result = {"status": "OK", "report": render(result), "record": result}
  except Incomplete as ex:
    result = {"status": "INCOMPLETE", "hostname": HOSTNAME, "queries_used": QUERIES[0],
      "error": "A report response was truncated, so no conclusion is drawn. " + str(ex)}
  except Rejected as ex:
    result = {"status": "REJECTED", "hostname": HOSTNAME, **ex.args[0], "queries_used": QUERIES[0]}
