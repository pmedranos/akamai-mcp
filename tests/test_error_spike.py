"""Synthetic cases for skills/error-spike/scripts/spike_record.py.

The script runs in the Akamai MCP Server's `execute` sandbox, which injects
call_tool(). Here a fake call_tool serves report rows generated from a
per-5-minute traffic model, so each case controls exactly what the report
contains. Run from the repo root:

    python3 -m unittest tests/test_error_spike.py -v
"""

import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "skills/error-spike/scripts/spike_record.py"
NOW = int(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp())
STEP = {"time5minutes": 300, "time1hour": 3600, "time1day": 86400}


def ts(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


class FakeReport:
    """Serves delivery/traffic/current from model(t) -> (hits, errors, error_origin_hits) or None (no rows)."""

    def __init__(self, model, truncate=False):
        self.model, self.truncate, self.calls = model, truncate, []

    def __call__(self, name, p):
        assert name == "report_get_report_data", name
        self.calls.append(p)
        start, end = ts(p["start"]), ts(p["end"])
        dims = p["dimensions"]
        cls_filter = [f for f in p.get("filters") or [] if f["dimensionName"] == "responseClass"]
        err_cls = cls_filter[0]["expressions"][0] if cls_filter else None
        rows = []
        if dims[0] in STEP:
            step = STEP[dims[0]]
            agg = {}
            for t in range(start, end, 300):
                m = self.model(t)
                if m is None:
                    continue
                b = agg.setdefault(t // step * step, [0, 0, 0])
                for i in range(3):
                    b[i] += m[i]
            for t, (hits, errs, eo) in sorted(agg.items()):
                if hits - errs and not err_cls:
                    rows.append({dims[0]: str(t), "responseClass": "2xx", "edgeHitsSum": hits - errs,
                                 "originHitsSum": (hits - errs) // 10})
                if errs:
                    rows.append({dims[0]: str(t), "responseClass": err_cls or "5xx", "edgeHitsSum": errs,
                                 "originHitsSum": eo})
        else:  # breakdown: cpcode x responseCode over the range, error class only
            errs = eo = 0
            for t in range(start, end, 300):
                m = self.model(t)
                if m:
                    errs, eo = errs + m[1], eo + m[2]
            if errs:
                rows = [{"cpcode": "111", "responseCode": "503", "edgeHitsSum": errs * 7 // 10, "originHitsSum": 0},
                        {"cpcode": "222", "responseCode": "502", "edgeHitsSum": errs - errs * 7 // 10,
                         "originHitsSum": eo}]
        out = {"success": True, "data": rows}
        if self.truncate:
            out["warning"] = "Result truncated"
        return out


# Detection-logic cases and DefaultPolicy cases both run the shipped POLICY block unchanged.
LOGIC_POLICY = {}


def run(model, hostname="www.example.com", window_end=None, days=1, error_class="5xx", reference_end=None,
        truncate=False, policy=LOGIC_POLICY):
    src = SCRIPT.read_text()
    for name, val in (("HOSTNAME", hostname), ("WINDOW_END", window_end), ("WINDOW_DAYS", days),
                      ("ERROR_CLASS", error_class), ("REFERENCE_END", reference_end), *policy.items()):
        src, n = re.subn(rf"^{name} = .*$", f"{name} = {val!r}", src, count=1, flags=re.M)
        assert n == 1, name
    fake = FakeReport(model, truncate)
    g = {"call_tool": fake}
    with mock.patch("time.time", return_value=NOW):
        exec(compile(src, str(SCRIPT), "exec"), g)
    fake.result = r = g["result"]
    if r["status"] == "OK":  # {"status", "report", "record"}: flatten so cases read the record's fields
        assert set(r) == {"status", "report", "record"}, set(r)
        r = dict(r["record"], report=r["report"])
    return r, fake


def steady(hits=100_000, rate=0.0001):
    """Normal traffic: `hits` requests and `rate` errors per 5 minutes, half the errors with origin hits."""
    e = int(hits * rate)
    return lambda t: (hits, e, e // 2)


def with_events(base, events):
    """events: list of (start_iso, end_iso, fn(t, base_tuple) -> tuple or None)."""
    ev = [(ts(a), ts(b), f) for a, b, f in events]

    def m(t):
        x = base(t)
        for a, b, f in ev:
            if a <= t < b:
                x = f(t, x)
        return x
    return m


def invariants(rec):
    """Consistency checks every OK record must pass (moved out of the script to fit execute's size limit)."""
    eps, aw, b = rec["episodes"], rec["analyzed_window"], rec["baseline"]
    st = [e["possible_rise_start"] for e in eps]
    checks = [(rec["episode_count"] != len(eps) + rec["episodes_not_listed"], "episode count"),
        (st != sorted(st), "episode order"),
        (rec["conclusion"] != ("inconclusive" if rec["inconclusive_reasons"] else "impact_threshold_crossed"
            if rec["impact_episode_count"] else "elevated_below_impact_threshold"
            if rec["episode_count"] else "no_increase_detected"), "conclusion"),
        (b["source"] == "window_fallback" and b["reliable"], "fallback marked reliable"),
        (aw["buckets_with_rows"] + aw["buckets_without_rows"] != aw["buckets_expected"], "bucket counts")]
    for e in eps:
        o, f = e["onset_interval"], e["first_impact_bucket"]
        checks += [(e["errors"] > e["hits"], "errors > hits"),
            (o["earliest"] and not o["earliest"] < e["possible_rise_start"] < o["latest"], "onset interval"),
            (f and f < e["possible_rise_start"], "impact before rise"),
            (e["crossed_impact_threshold"] != (f is not None), "impact flag"),
            ((e["zoom"] is not None) != rec["granularity_may_hide_bursts"], "zoom windows")]
    return sorted({m for c, m in checks if c})


class ErrorSpikeCases(unittest.TestCase):

    def assertValid(self, r):
        self.assertIn(r["status"], ("OK", "INCOMPLETE"), r)
        if r["status"] == "OK":
            self.assertEqual(invariants(r), [])

    def test_normal_traffic_has_no_increase(self):
        r, _ = run(steady(), window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["conclusion"], "no_increase_detected")
        self.assertEqual(r["episodes"], [])
        self.assertTrue(r["baseline"]["reliable"])
        self.assertEqual(r["baseline"]["source"], "reference")

    def test_short_burst_crosses_impact_threshold(self):
        # a flash-sale-like surge: 50x traffic, 14% errors in one 5-minute bucket
        burst = lambda t, x: (5_000_000, 700_000, 300_000)
        r, _ = run(with_events(steady(), [("2026-12-02T01:30:00Z", "2026-12-02T01:35:00Z", burst)]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")
        ep = r["episodes"][0]
        self.assertTrue(ep["crossed_impact_threshold"])
        self.assertEqual(ep["first_impact_bucket"], "2026-12-02T01:30:00Z")
        self.assertEqual(ep["traffic_vs_reference_median"], 50.0)
        # origin numbers are a ratio of counts, never an attribution
        self.assertIn("origin_to_edge_hits_ratio", ep)
        self.assertNotIn("errors_reaching_origin_pct", ep)
        self.assertEqual({c["cpcode"] for c in ep["affected_cpcodes"]}, {"111", "222"})
        self.assertEqual(ep["change_window"]["end"], "2026-12-02T01:35:00Z")

    def test_elevated_below_impact_is_reported_separately(self):
        # 0.01% -> 0.5%: 50x the reference, but under baseline + 1 point
        bump = lambda t, x: (x[0], 500, 0)
        r, _ = run(with_events(steady(), [("2026-12-02T02:00:00Z", "2026-12-02T02:30:00Z", bump)]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["conclusion"], "elevated_below_impact_threshold")
        ep = r["episodes"][0]
        self.assertFalse(ep["crossed_impact_threshold"])
        self.assertIsNone(ep["first_impact_bucket"])
        self.assertEqual(ep["possible_rise_start"], "2026-12-02T02:00:00Z")

    def test_precursor_rise_is_kept_apart_from_impact_onset(self):
        creep = lambda t, x: (x[0], 300, 0)              # 0.3%: elevated, below impact
        burst = lambda t, x: (1_000_000, 100_000, 5_000)  # 10% at 10x traffic: impact
        r, _ = run(with_events(steady(), [("2026-12-02T01:00:00Z", "2026-12-02T02:00:00Z", creep),
                                          ("2026-12-02T02:00:00Z", "2026-12-02T02:10:00Z", burst)]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        ep = r["episodes"][0]
        self.assertEqual(ep["possible_rise_start"], "2026-12-02T01:00:00Z")
        self.assertEqual(ep["first_impact_bucket"], "2026-12-02T02:00:00Z")
        # the episode mean dilutes the surge; the peak bucket keeps it
        self.assertEqual(ep["peak_bucket_traffic_vs_reference_median"], 10.0)
        self.assertEqual(ep["traffic_vs_reference_median"], 2.3)  # (12 x 1 + 2 x 10) / 14
        self.assertEqual(ep["onset_interval"], {"earliest": "2026-12-02T00:55:00Z", "latest": "2026-12-02T01:05:00Z"})
        # change window ends after the impact crossing and reaches a day before the earliest onset
        self.assertEqual(ep["change_window"]["end"], "2026-12-02T02:05:00Z")
        self.assertEqual(ep["change_window"]["days"], round(1 + (ts("2026-12-02T02:05:00Z") - ts("2026-12-02T00:55:00Z")) / 86400, 3))

    def test_zero_baseline(self):
        base = lambda t: (100_000, 0, 0)
        blip = lambda t, x: (x[0], 300, 0)  # 0.3%: errors where there were none
        r, _ = run(with_events(base, [("2026-12-02T03:00:00Z", "2026-12-02T03:05:00Z", blip)]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(len(r["baseline"]["hours_with_zero_error_median"]), 24)
        self.assertEqual(r["conclusion"], "elevated_below_impact_threshold")
        # Against a week without a single error, the baseline is the rule-of-three bound (3 / the band's requests):
        # one stray error can be chance, a handful can't.
        for errors, conclusion in ((1, "no_increase_detected"), (5, "elevated_below_impact_threshold")):
            ev = lambda t, x, n=errors: (x[0], n, 0)
            r, _ = run(with_events(base, [("2026-12-02T03:00:00Z", "2026-12-02T03:05:00Z", ev)]),
                       window_end="2026-12-02T06:00:00Z")
            self.assertEqual(r["conclusion"], conclusion, errors)

    def test_sustained_incident_spanning_window(self):
        hot = lambda t, x: (x[0], 5_000, 2_500)  # 5% for the whole window and beyond
        r, _ = run(with_events(steady(), [("2026-12-01T00:00:00Z", "2026-12-03T00:00:00Z", hot)]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")
        self.assertTrue(r["baseline"]["reliable"])  # reference week is before the incident
        ep = r["episodes"][0]
        self.assertTrue(ep["onset_before_window"])
        self.assertIsNone(ep["onset_interval"]["earliest"])

    def test_sparse_reference_is_inconclusive(self):
        # Hostname existed only for the last 30 hours: reference has 6 valid hours
        def m(t):
            return (100_000, 10, 5) if t >= ts("2026-12-01T00:00:00Z") else None
        r, _ = run(with_events(m, [("2026-12-02T01:30:00Z", "2026-12-02T01:35:00Z", lambda t, x: (x[0], 20_000, 0))]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["conclusion"], "inconclusive")
        self.assertFalse(r["baseline"]["reliable"])
        self.assertEqual(r["baseline"]["source"], "window_fallback")
        self.assertIn("insufficient_reference", r["inconclusive_reasons"])

    def test_missing_buckets_are_not_zero_errors(self):
        hot = lambda t, x: (x[0], 5_000, 0)
        gap = lambda t, x: None
        r, _ = run(with_events(steady(), [("2026-12-02T02:00:00Z", "2026-12-02T02:30:00Z", hot),
                                          ("2026-12-02T02:10:00Z", "2026-12-02T02:20:00Z", gap)]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["analyzed_window"]["buckets_without_rows"], 2)
        self.assertEqual(r["no_rows_ranges"], [["2026-12-02T02:10:00Z", "2026-12-02T02:20:00Z"]])
        eps = r["episodes"]
        self.assertEqual(len(eps), 2)  # the gap splits the run; it is not read as normal
        self.assertTrue(eps[1]["onset_after_missing_rows"])
        self.assertIsNone(eps[1]["onset_interval"]["earliest"])

    def test_truncated_response_is_incomplete(self):
        r, _ = run(steady(), window_end="2026-12-02T06:00:00Z", truncate=True)
        self.assertEqual(r["status"], "INCOMPLETE")
        self.assertNotIn("conclusion", r)

    def test_burst_hidden_by_hourly_aggregation(self):
        # 10% errors for 5 minutes: ~0.85% over its hour, under the impact threshold at hourly granularity
        burst = lambda t, x: (x[0], 10_000, 0)
        r, _ = run(with_events(steady(), [("2026-11-30T10:00:00Z", "2026-11-30T10:05:00Z", burst)]),
                   window_end="2026-12-02T06:00:00Z", days=7)
        self.assertValid(r)
        self.assertEqual(r["analyzed_window"]["granularity"], "time1hour")
        self.assertTrue(r["granularity_may_hide_bursts"])
        self.assertEqual(r["conclusion"], "elevated_below_impact_threshold")
        ep = r["episodes"][0]
        self.assertEqual(ep["possible_rise_start"], "2026-11-30T10:00:00Z")
        # downsampled series keeps the peak bucket rate
        self.assertGreaterEqual(max(p[4] for p in r["series"]["points"]), ep["peak_rate_pct"])

    def test_recent_data_excluded_and_flagged(self):
        r, _ = run(steady(), window_end=None, days=1)
        self.assertValid(r)
        self.assertEqual(r["requested_window"]["end"], "2026-12-02T12:00:00Z")
        self.assertEqual(r["analyzed_window"]["end"], "2026-12-02T11:45:00Z")
        self.assertTrue(r["analyzed_window"]["recent_buckets_excluded"])
        self.assertEqual(r["analyzed_window"]["provisional_after"], "2026-12-02T06:00:00Z")

    def test_zoom_keeps_reference(self):
        burst = lambda t, x: (x[0], 10_000, 0)
        model = with_events(steady(), [("2026-11-30T10:00:00Z", "2026-11-30T10:05:00Z", burst)])
        first, _ = run(model, window_end="2026-12-02T06:00:00Z", days=7)
        zoom, _ = run(model, window_end="2026-11-30T13:00:00Z", days=0.25,
                      reference_end=first["reference"]["end"])
        self.assertValid(zoom)
        self.assertEqual(zoom["reference"]["start"], first["reference"]["start"])
        self.assertEqual(zoom["reference"]["end"], first["reference"]["end"])
        self.assertEqual(zoom["reference"]["source"], "given")
        self.assertEqual(zoom["conclusion"], "impact_threshold_crossed")
        self.assertEqual(zoom["episodes"][0]["first_impact_bucket"], "2026-11-30T10:00:00Z")

    def test_reference_overlapping_window_is_inconclusive(self):
        r, _ = run(steady(), window_end="2026-12-02T06:00:00Z", reference_end="2026-12-02T03:00:00Z")
        self.assertEqual(r["conclusion"], "inconclusive")
        self.assertIn("reference_overlaps_window", r["inconclusive_reasons"])

    def test_query_budget_is_reported(self):
        burst = lambda t, x: (x[0], 10_000, 0)
        r, fake = run(with_events(steady(), [("2026-12-02T01:00:00Z", "2026-12-02T01:05:00Z", burst),
                                             ("2026-12-02T03:00:00Z", "2026-12-02T03:05:00Z", burst),
                                             ("2026-12-02T05:00:00Z", "2026-12-02T05:05:00Z", burst)]),
                      window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["queries_used"], len(fake.calls))
        self.assertLessEqual(r["queries_used"], 5)  # 2 reference + window + 2 breakdowns
        self.assertEqual(sum(1 for e in r["episodes"] if "affected_cpcodes" in e), 2)

    # ---- detection rule: UTC hour-of-day baseline, doubling, not chance ----

    def test_daily_pattern_is_normal_and_night_anomaly_is_caught(self):
        def m(t):  # 0.5% errors by day (08-20 UTC), 0.01% at night, same traffic
            day = 8 <= (t // 3600) % 24 < 20
            return (100_000, 500 if day else 10, 0)
        r, _ = run(with_events(m, [("2026-12-02T02:00:00Z", "2026-12-02T02:15:00Z", lambda t, x: (x[0], 600, 0))]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        starts = [e["possible_rise_start"] for e in r["episodes"]]
        self.assertEqual(starts, ["2026-12-02T02:00:00Z"])  # no daytime false alarms; the night bump is caught
        self.assertEqual(r["conclusion"], "elevated_below_impact_threshold")

    def test_recurring_bursts_on_big_hostname_are_flagged_and_shown_as_recurring(self):
        def m(t):  # 5M requests, 0.05% errors, 2.5x bursts in 1 bucket of 37
            return (5_000_000, 6_250 if (t // 300) % 37 == 0 else 2_500, 0)
        r, _ = run(m, window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["conclusion"], "elevated_below_impact_threshold")  # the bursts are real errors
        # ... and the record shows they're a pattern: the reference week had them at the same share
        self.assertAlmostEqual(r["elevated_bucket_share"], 1 / 37, delta=0.01)
        self.assertAlmostEqual(r["reference"]["elevated_bucket_share"], 1 / 37, delta=0.01)
        self.assertEqual(r["recurring_bursts"], "none")  # under 5% of buckets: too rare to call a pattern
        self.assertEqual(r["policy"]["smallest_detectable_multiple_range"], [2.0, 2.0])

    def test_frequent_bursts_are_called_recurring_in_the_report(self):
        def m(t):  # 1M requests, 0.05% errors, 3x bursts in 1 bucket of 8 (12.5%), the same in the reference
            return (1_000_000, 1_500 if (t // 300) % 8 == 0 else 500, 0)
        r, _ = run(m, window_end="2026-12-02T06:00:00Z")
        self.assertEqual(r["recurring_bursts"], "recurring")
        self.assertIn("**Recurring bursts:** 12.5% of this window's buckets", r["report"]["head"])

    def test_incident_in_reference_does_not_hide_a_new_one(self):
        inc = lambda t, x: (x[0], 5_000, 0)
        r, _ = run(with_events(steady(), [("2026-11-28T03:00:00Z", "2026-11-28T05:00:00Z", inc),
                                          ("2026-12-02T03:00:00Z", "2026-12-02T03:30:00Z", inc)]),
                   window_end="2026-12-02T06:00:00Z")
        self.assertValid(r)
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")
        self.assertEqual(r["episodes"][0]["possible_rise_start"], "2026-12-02T03:00:00Z")
        self.assertGreater(r["reference"]["elevated_buckets_in_reference"], 0)

    # ---- follow-up selection (zoom) ----

    def test_daily_bucket_burst_is_found_by_peak_zoom(self):
        # A day at 0.3%, then 30 minutes at 20% at 18:00 the next day: both under the impact threshold once
        # averaged over a day. The rise is on the 19th; the peak, where the burst hides, is on the 20th.
        model = with_events(steady(), [("2026-11-19T00:00:00Z", "2026-11-20T00:00:00Z",
                                        lambda t, x: (x[0], 300, 0)),
                                       ("2026-11-20T18:00:00Z", "2026-11-20T18:30:00Z",
                                        lambda t, x: (x[0], 20_000, 0))])
        main, _ = run(model, window_end="2026-12-01T00:00:00Z", days=30)
        self.assertValid(main)
        self.assertEqual(main["analyzed_window"]["granularity"], "time1day")
        self.assertEqual(main["conclusion"], "elevated_below_impact_threshold")
        self.assertEqual(main["episodes"][0]["possible_rise_start"], "2026-11-19T00:00:00Z")
        z = main["episodes"][0]["zoom"]["peak"]
        self.assertEqual(z["covers"], ["2026-11-20T00:00:00Z", "2026-11-21T00:00:00Z"])
        zoom, _ = run(model, window_end=z["end"], days=z["days"], reference_end=main["reference"]["end"])
        self.assertValid(zoom)
        self.assertEqual(zoom["analyzed_window"]["granularity"], "time5minutes")
        self.assertEqual(zoom["reference"]["start"], main["reference"]["start"])
        self.assertEqual(zoom["conclusion"], "impact_threshold_crossed")
        self.assertEqual(zoom["episodes"][0]["first_impact_bucket"], "2026-11-20T18:00:00Z")

    def test_late_impact_after_long_precursor_gets_its_own_zoom(self):
        creep = lambda t, x: (x[0], 300, 0)                 # 0.3% from 02:00
        burst = lambda t, x: (x[0], 20_000, 0)              # 20% at 09:00 for 10 minutes
        model = with_events(steady(), [("2026-11-29T02:00:00Z", "2026-11-29T10:00:00Z", creep),
                                       ("2026-11-29T09:00:00Z", "2026-11-29T09:10:00Z", burst)])
        main, _ = run(model, window_end="2026-12-02T06:00:00Z", days=7)
        self.assertValid(main)
        ep = main["episodes"][0]
        self.assertEqual(ep["possible_rise_start"], "2026-11-29T02:00:00Z")
        self.assertEqual(ep["first_impact_bucket"], "2026-11-29T09:00:00Z")
        self.assertEqual(ep["zoom"]["onset"]["covers"], ["2026-11-29T01:00:00Z", "2026-11-29T03:00:00Z"])
        self.assertEqual(ep["zoom"]["impact"]["covers"], ["2026-11-29T09:00:00Z", "2026-11-29T10:00:00Z"])
        zi = ep["zoom"]["impact"]
        zoom, _ = run(model, window_end=zi["end"], days=zi["days"], reference_end=main["reference"]["end"])
        self.assertEqual(zoom["episodes"][0]["first_impact_bucket"], "2026-11-29T09:00:00Z")
        zo = ep["zoom"]["onset"]
        zoom, _ = run(model, window_end=zo["end"], days=zo["days"], reference_end=main["reference"]["end"])
        self.assertEqual(zoom["episodes"][0]["possible_rise_start"], "2026-11-29T02:00:00Z")
        self.assertEqual(zoom["episodes"][0]["onset_interval"]["earliest"], "2026-11-29T01:55:00Z")

    def test_five_minute_windows_have_no_zoom(self):
        r, _ = run(with_events(steady(), [("2026-12-02T01:30:00Z", "2026-12-02T01:35:00Z",
                                           lambda t, x: (x[0], 20_000, 0))]), window_end="2026-12-02T06:00:00Z")
        self.assertIsNone(r["episodes"][0]["zoom"])

    # ---- the last, partial bucket of an hourly or daily window ----

    def test_daily_window_analyzes_today_up_to_the_freshness_cut(self):
        # An incident today, 02:00-11:00 UTC, asked about over 30 days at 12:00: the daily grid's last whole
        # bucket ends at midnight, so today is filled from 5-minute data instead of being dropped.
        inc = lambda t, x: (x[0], x[0] // 5, 0)
        r, fake = run(with_events(steady(), [("2026-12-02T02:00:00Z", "2026-12-02T11:00:00Z", inc)]),
                      window_end=None, days=30, policy={})
        self.assertValid(r)
        aw = r["analyzed_window"]
        self.assertEqual(aw["granularity"], "time1day")
        self.assertEqual(aw["end"], "2026-12-02T11:45:00Z")
        self.assertEqual(aw["partial_last_bucket"], {"start": "2026-12-02T00:00:00Z", "end": "2026-12-02T11:45:00Z",
                                                     "covers_share": round(11.75 / 24, 4)})
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")
        ep = r["episodes"][-1]
        self.assertEqual(ep["possible_rise_start"], "2026-12-02T00:00:00Z")
        self.assertEqual(ep["end"], "2026-12-02T11:45:00Z")
        self.assertTrue(ep["ongoing_at_window_end"])
        self.assertLessEqual(ep["zoom"]["impact"]["end"], aw["end"])
        self.assertEqual(r["queries_used"], len(fake.calls))
        self.assertLessEqual(r["queries_used"], 6)

    def test_hourly_window_ending_mid_hour_keeps_the_partial_hour(self):
        burst = lambda t, x: (x[0], 10_000, 0)
        r, _ = run(with_events(steady(), [("2026-12-01T10:15:00Z", "2026-12-01T10:30:00Z", burst)]),
                   window_end="2026-12-01T10:30:00Z", days=7)
        self.assertValid(r)
        self.assertEqual(r["analyzed_window"]["end"], "2026-12-01T10:30:00Z")
        self.assertFalse(r["analyzed_window"]["recent_buckets_excluded"])
        self.assertEqual(r["episodes"][-1]["possible_rise_start"], "2026-12-01T10:00:00Z")
        self.assertEqual(r["episodes"][-1]["end"], "2026-12-01T10:30:00Z")

    def test_aligned_window_has_no_partial_bucket(self):
        r, fake = run(steady(), window_end="2026-12-02T06:00:00Z", days=7)
        self.assertIsNone(r["analyzed_window"]["partial_last_bucket"])
        self.assertEqual(len(fake.calls), 3)

    def test_rejected_report_call_is_a_status(self):
        bad = lambda name, p: {"success": False, "error": {"status": 403, "title": "Forbidden"}}
        src = SCRIPT.read_text().replace('HOSTNAME = "<paste the Hostname exactly as the user gave it>"',
                                         'HOSTNAME = "www.example.com"')
        g = {"call_tool": bad}
        with mock.patch("time.time", return_value=NOW):
            exec(compile(src, str(SCRIPT), "exec"), g)
        self.assertEqual(g["result"]["status"], "REJECTED")
        self.assertEqual(g["result"]["error"]["status"], 403)
        self.assertEqual(g["result"]["query"], "reference_totals")

    def test_input_statuses(self):
        r, _ = run(steady(), hostname="<paste the Hostname exactly as the user gave it>")
        self.assertEqual(r["status"], "NO_HOSTNAME")
        r, _ = run(steady(), hostname="*.example.com")
        self.assertEqual(r["status"], "WILDCARD")
        r, _ = run(steady(), error_class="3xx")
        self.assertEqual(r["status"], "BAD_INPUT")
        r, _ = run(lambda t: None, window_end="2026-12-02T06:00:00Z")
        self.assertEqual(r["status"], "NO_TRAFFIC")
        r, _ = run(steady(), window_end="2026-08-01T00:00:00Z")
        self.assertEqual(r["status"], "OUT_OF_RETENTION")
        r, _ = run(steady(), window_end=None, days=0.005)
        self.assertEqual(r["status"], "TOO_RECENT")

    def test_default_window_is_one_week(self):
        self.assertRegex(SCRIPT.read_text(), r"(?m)^WINDOW_DAYS = 7 ")
        r, _ = run(steady(), days=7)
        self.assertValid(r)
        self.assertEqual(r["analyzed_window"]["granularity"], "time1hour")
        self.assertEqual(r["analyzed_window"]["start"], "2026-11-25T12:00:00Z")

    def test_too_recent_says_where_the_data_ends(self):
        for days in (5 / 1440, 15 / 1440):  # "past 5 minutes", "past 15 minutes"
            r, _ = run(steady(), days=days)
            self.assertEqual(r["status"], "TOO_RECENT")
            self.assertEqual(r["latest_analyzable_end"], "2026-12-02T11:45:00Z")
        r, _ = run(steady(), days=1 / 24)  # "past hour": 45 minutes, all of it provisional
        self.assertValid(r)
        self.assertEqual(r["analyzed_window"]["buckets_expected"], 9)
        self.assertTrue(r["analyzed_window"]["recent_buckets_excluded"])

    def test_long_window_is_clamped_so_the_reference_stays_in_retention(self):
        for days in (92, 100):
            r, _ = run(steady(), days=days)
            self.assertValid(r)
            self.assertNotEqual(r["conclusion"], "inconclusive")
            self.assertTrue(r["analyzed_window"]["start_clamped"])
            self.assertEqual(r["analyzed_window"]["start"], r["limits"]["earliest_analyzable_start"])
            self.assertEqual(r["reference"]["hours_with_traffic"], 168.0)
        r, _ = run(steady(), days=30)
        self.assertFalse(r["analyzed_window"]["start_clamped"])

    def test_window_too_old_for_a_reference(self):
        r, _ = run(steady(), window_end="2026-09-07T00:00:00Z", days=1)  # 86 days ago: reference out of retention
        self.assertEqual(r["status"], "OUT_OF_RETENTION")
        self.assertEqual(r["earliest_analyzable_start"], "2026-09-09T00:00:00Z")


class Report(unittest.TestCase):
    """The ready-made answer text, and the follow-up runs the record asks for."""

    def model(self):
        return with_events(steady(), [("2026-12-02T03:00:00Z", "2026-12-02T03:15:00Z", lambda t, x: (x[0], 3_000, 0)),
                                      ("2026-12-02T04:00:00Z", "2026-12-02T04:05:00Z", lambda t, x: (x[0], 60, 0))])

    def test_report_matches_the_record(self):
        import json
        r, fake = run(self.model(), window_end="2026-12-02T06:00:00Z")
        rep = r["report"]
        self.assertTrue(rep["head"].startswith("**www.example.com, 2026-12-01 06:00Z to 2026-12-02 06:00Z (5-minute "
                                               "buckets), 5xx: the error rate rose above its baseline and crossed"))
        rows = [l for l in rep["head"].splitlines() if l.startswith("| ") and "Possible rise start" not in l]
        self.assertEqual(len(rows), len(r["episodes"]))
        self.assertIn("| **2026-12-02 03:00Z** | 2026-12-02 02:55Z to 2026-12-02 03:05Z | 2026-12-02 03:00Z |", rep["head"])
        # one change-history window per impact episode, copied from the record
        nxt = [l for l in rep["next_step"].splitlines() if l.startswith("| 2026")]
        impact = [e for e in r["episodes"] if e["crossed_impact_threshold"]]
        self.assertEqual(nxt, [f"| 2026-12-02 03:00Z | {impact[0]['change_window']['end']} | "
                               f"{impact[0]['change_window']['days']} |"])
        # the record is returned as its own JSON value, next to the report text
        self.assertEqual(rep["record_heading"], "## Spike record")
        self.assertEqual(json.loads(json.dumps(fake.result["record"])), {k: v for k, v in r.items() if k != "report"})

    def test_hourly_run_asks_for_a_zoom_with_ready_inputs_and_the_zoom_renders_as_follow_up(self):
        first, _ = run(self.model(), window_end="2026-12-02T06:00:00Z", days=7)
        self.assertEqual(len(first["follow_ups"]), 1)
        z = first["follow_ups"][0]
        self.assertEqual((z["type"], z["REFERENCE_END"]), ("zoom", first["reference"]["end"]))
        zoom, _ = run(self.model(), window_end=z["WINDOW_END"], days=z["WINDOW_DAYS"], reference_end=z["REFERENCE_END"])
        self.assertEqual(zoom["follow_ups"], [])
        self.assertTrue(zoom["report"]["head"].startswith("## Follow-up: 5-minute zoom"))
        self.assertTrue(zoom["report"]["record_heading"].startswith("### Follow-up record: zoom"))
        self.assertEqual(zoom["conclusion"], "impact_threshold_crossed")  # 3% for 15 minutes, hidden in the hour

    def test_episode_at_window_start_asks_for_a_widen(self):
        m = with_events(steady(), [("2026-12-01T00:00:00Z", "2026-12-01T08:00:00Z", lambda t, x: (x[0], 3_000, 0))])
        r, _ = run(m, window_end="2026-12-02T06:00:00Z", days=1)
        self.assertTrue(r["episodes"][0]["onset_before_window"])
        self.assertEqual(r["follow_ups"], [{"type": "widen", "WINDOW_END": "2026-12-02T06:00:00Z", "WINDOW_DAYS": 2.0,
                                            "REFERENCE_END": None}])

    def test_no_increase_has_no_episodes_or_next_step(self):
        r, _ = run(steady(), window_end="2026-12-02T06:00:00Z")
        self.assertIn("no bucket passed the elevation test", r["report"]["head"])
        self.assertNotIn("## Episodes", r["report"]["head"])
        self.assertEqual(r["report"]["next_step"], "")

    def test_inconclusive_calls_nothing_elevated(self):
        new = lambda t: self.model()(t) if t >= ts("2026-12-01T00:00:00Z") else None  # no traffic before the window
        r, _ = run(new, window_end="2026-12-02T06:00:00Z")
        self.assertEqual(r["conclusion"], "inconclusive")
        self.assertNotIn("## Episodes", r["report"]["head"])
        self.assertIn("No reliable baseline (insufficient_reference)", r["report"]["head"])
        self.assertEqual(r["follow_ups"], [])
        self.assertEqual(r["report"]["next_step"], "")


class DefaultPolicy(unittest.TestCase):
    """The shipped policy: rate >= 2x the UTC-hour baseline, with more errors than chance gives 1 time in 10,000."""

    def small_noisy(self, t):  # 22k requests per 5 min at ~1% errors, swinging to 2.5% one bucket in 20
        return (22_000, 550 if (t // 300) % 20 == 0 else 220, 0)

    def test_small_noisy_hostname_swings_are_flagged_as_impact(self):
        r, _ = run(self.small_noisy, window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")  # 1% -> 2.5% is 2.5x and +1.5 points
        # Impact episodes are never folded into "recurring bursts", which count only below-impact buckets.
        self.assertEqual(r["elevated_bucket_share"], 0)
        self.assertEqual(r["recurring_bursts"], "none")

    def test_a_smaller_swing_is_not_flagged(self):
        swing = lambda t: (22_000, 400 if (t // 300) % 20 == 0 else 220, 0)  # 1.8x: below doubling
        r, _ = run(swing, window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["conclusion"], "no_increase_detected")

    def test_small_hostname_outage_is_flagged(self):
        outage = lambda t, x: (x[0], 2_200, 0)  # 10% for 15 minutes
        r, _ = run(with_events(self.small_noisy, [("2026-12-02T03:00:00Z", "2026-12-02T03:15:00Z", outage)]),
                   window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")
        outage_ep = [e for e in r["episodes"] if e["possible_rise_start"] == "2026-12-02T03:00:00Z"]
        self.assertEqual(len(outage_ep), 1)
        self.assertEqual(outage_ep[0]["buckets"], 3)
        self.assertEqual(outage_ep[0]["peak_vs_baseline"], 10.0)

    def test_outage_on_a_small_hostname_is_flagged(self):
        # 300 requests per 5 minutes: no fixed error count stands in the way of a full outage.
        small = steady(hits=300, rate=0.001)
        r, _ = run(with_events(small, [("2026-12-02T03:00:00Z", "2026-12-02T05:00:00Z", lambda t, x: (x[0], x[0], 0))]),
                   window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["status"], "OK", r)
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")

    def test_routine_blips_on_a_tiny_hostname_are_not_flagged(self):
        # 30 requests per 5 min, a 3-error blip in 1 bucket of 7: the median rate is 0, so the baseline is the
        # average rate (about 1.4%), and the routine blips stay within chance. A real failure still shows.
        tiny = lambda t: (30, 3 if (t // 300) % 7 == 0 else 0, 0)
        r, _ = run(tiny, window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["status"], "OK", r)
        self.assertEqual(r["conclusion"], "no_increase_detected")
        r, _ = run(with_events(tiny, [("2026-12-02T03:00:00Z", "2026-12-02T03:05:00Z", lambda t, x: (30, 20, 0))]),
                   window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["conclusion"], "impact_threshold_crossed")

    def test_big_hostname_doubling_of_a_tiny_rate_is_flagged(self):
        # 30M requests at 0.005%: a rise to 0.015% for 10 minutes is 3x. No fixed floor hides it.
        big = lambda t: (30_000_000, 1_500, 0)
        r, _ = run(big, window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["conclusion"], "no_increase_detected")
        self.assertEqual(r["policy"]["smallest_detectable_multiple_range"], [2.0, 2.0])
        r, _ = run(with_events(big, [("2026-12-02T03:00:00Z", "2026-12-02T03:10:00Z", lambda t, x: (x[0], 4_500, 0))]),
                   window_end="2026-12-02T06:00:00Z", policy={})
        self.assertEqual(r["conclusion"], "elevated_below_impact_threshold")
        self.assertEqual(r["episodes"][0]["peak_vs_baseline"], 3.0)

    def test_small_volume_needs_a_bigger_multiple(self):
        # 1M requests over 6 hours (about 14k per 5 min) at 0.001%: one or two errors in a bucket prove nothing,
        # and the record says how big a rise each bucket could show.
        r, _ = run(lambda t: (14_000, 1 if (t // 300) % 7 == 0 else 0, 0), window_end="2026-12-02T06:00:00Z",
                   policy={})
        self.assertEqual(r["conclusion"], "no_increase_detected")
        self.assertGreater(r["policy"]["smallest_detectable_multiple_range"][0], 10)


if __name__ == "__main__":
    unittest.main()
