---
name: error-spike
description: Compare a Hostname's 5xx (or 4xx) error rate with a reference period from Akamai's traffic report via the Akamai MCP Server. It answers separately whether the rate rose above its reference level and whether it crossed an impact threshold, and gives when, by how much, which response codes and which CP codes. Use when the user asks whether, when or how badly errors spiked on a Hostname, or needs a time window before checking what changed (the change-history skill).
---

# Error Spike

The user names a Hostname and, optionally, a time window. Produce:

1. A **spike record**: the reference baseline and how it was estimated, every episode where the error rate was elevated (with onset bounds, peak, response codes and affected CP codes), the data-quality flags, and a compact series of the window.
2. An **analysis** tied to the record that answers two questions separately: did the rate rise above its reference level, and did it cross the impact threshold?

This skill is reporting only. Every call is a read; it changes nothing on the Account.

## Requirements

Check these when a call fails:
- The Akamai MCP Server connected to Claude Code or Codex, on the Account that serves the Hostname.
- The connection's API client has access to **Reporting** (the `delivery/traffic/current` report).
- Nothing to install locally. The script in `scripts/` runs inside the Akamai MCP Server's own sandbox, or it isn't used at all (see 1B).

## What the data can and can't say

- Traffic is reported per **requested Hostname**, in 5-minute, hourly or daily buckets, for the last **92 days**.
- **Recent data is incomplete.** Akamai's *target* is 95% of data within 15 minutes and 99% within 6 hours. These are targets, not guarantees. The script doesn't analyze buckets that end in the last 15 minutes, and it marks anything in the last 6 hours as provisional.
- **A bucket with no rows** can mean the data is missing or that there was no traffic. The report can't tell them apart. A bucket that has rows but no error row means zero errors.
- There is **no URL breakdown**. The Akamai MCP Server exposes no URL reports, so this skill can't say which URLs failed. For one failing request, use the error-investigation skill with its Reference ID.
- **Edge and origin hits are separate aggregate counts.** The report doesn't match a failed client request to an origin request. So it can't show whether a failed request reached origin, or who produced its response code.

## 1. Gather the facts

**No Hostname?** If the user's message names neither a Hostname nor a URL, ask for one and stop. A wildcard (`*.example.com`) isn't enough: traffic is reported per concrete Hostname, so ask which one. Never use a Hostname from this file, the script, or an earlier conversation the user didn't point to.

**Which window?** The window is `WINDOW_DAYS` days ending at `WINDOW_END`. The bucket size follows from its length: up to 2 days → 5 minutes, up to 14 → hourly, longer → daily. When the window ends partway through an hour or day, the script fills that last bucket from 5-minute data, so the most recent stretch is analyzed rather than dropped.
- No time mentioned: `WINDOW_END = None` (now) and `WINDOW_DAYS = 1`.
- "Last N hours/days": `WINDOW_END = None`, `WINDOW_DAYS = N` (hours as a fraction: 6 h is `0.25`).
- "Around <time>" or "on <date>": set `WINDOW_END` a few hours after it as ISO UTC (`"2026-11-04T06:00:00Z"`) and `WINDOW_DAYS` to cover it.
- A clock time without a timezone: ask for the timezone before running.

**Which errors?** `ERROR_CLASS = "5xx"` unless the user asks about 4xx.

**Policy.** The script's `POLICY` block sets what counts as elevated and as impact. Change it only when the user asks for different thresholds, and say so in the analysis.

**Budget for the whole investigation:** at most **3 runs** (1 main run plus at most 2 follow-ups), each with at most 6 report queries (2 for the reference, 1 for the window, 1 for a partial last bucket, up to 2 breakdowns). That's at most 18 report queries. Don't make discovery or metadata calls (`search`, `get_schema`, `report_get_report_metadata`) for this skill. Each record reports `queries_used`.

How you call Akamai depends on how the Akamai MCP Server is exposed in this session.

**A. The server has an `execute` tool** (it runs Python scripts that call `call_tool`). Read `scripts/spike_record.py`, which sits next to this file, and pass the whole file as `code`.

The script has a marked block at the top with five lines: `HOSTNAME`, `WINDOW_END`, `WINDOW_DAYS`, `ERROR_CLASS` and `REFERENCE_END`. **Change only those five lines** (and the `POLICY` block, if the user asked). Don't remove comments, shorten functions, or edit anything else.

1. **Main run** with the window above and `REFERENCE_END = None`.
2. **Follow-up runs**, at most two in total, only when the record calls for them:
   - **Zoom:** only when `granularity_may_hide_bursts` is `true`. Each episode then has a `zoom` object with ready-made 5-minute windows. Pick the episode that matters (the one the user asked about, else the first impact episode, else the one with the largest `excess_errors`) and choose:
     - `zoom.peak`, when the conclusion is `elevated_below_impact_threshold`. An hourly or daily bucket averages a short burst over the whole bucket, so a burst that crosses the threshold in 5 minutes can look below it.
     - `zoom.impact`, to pin down when the impact threshold was crossed.
     - `zoom.onset`, to pin down when the rise began (the user wants to know what changed, or when it started).

     Set `WINDOW_END` and `WINDOW_DAYS` to the chosen window's `end` and `days`, copied exactly, and **`REFERENCE_END` to the main run's `reference.end`**, so the zoom is measured against the same reference period. Onset and impact can need separate zooms when a long rise comes before the impact crossing.
   - **Widen:** an episode has `onset_before_window: true`. Rerun with `WINDOW_DAYS` doubled (max 92), the same `WINDOW_END`, and `REFERENCE_END = None`. The reference has to move before the wider window, so **the baseline is recalculated**. Say so, and give both reference periods.
   - An `inconclusive` result is not a reason for a follow-up. Report it.

**B. The server exposes tools directly** (`report_get_report_data`, …): use `scripts/spike_record.py` as the spec and follow it step by step.
1. **Reference:** query the 7 days before the window (or ending at `REFERENCE_END`) in 5-minute buckets twice, filtered to the Hostname: once for all requests, once for `ERROR_CLASS` only. Build the baseline profile exactly as `reference()` and `profile()` do.
2. **Window:** query the analyzed window (after the freshness cut) at the bucket size above, by `responseClass`. If the freshness cut falls inside an hour or day, query that partial bucket in 5-minute buckets and add it up as the last bucket, as `spike_record()` does with `window_tail`. Classify the buckets and build the episodes exactly as `spike_record()`, `runs()` and `episode()` do.
3. **Breakdown:** for up to 2 episodes, query `cpcode` × `responseCode`, filtered to the Hostname and `ERROR_CLASS` (`breakdown()`).
4. **Build and check the record** with exactly the fields of `spike_record()`, then apply the checks in `validate()`. Never paste raw report rows into the conversation.

Handle each outcome:

| Outcome | Action |
|---|---|
| `status` `OK` | Go to step 2. |
| `NO_HOSTNAME` | `HOSTNAME` was left as the placeholder. Ask the user for a Hostname. |
| `WILDCARD` | Ask which concrete Hostname under the wildcard. |
| `NO_TRAFFIC` | The traffic report has no rows for this Hostname in the window. Check the spelling, and whether the Hostname is served by the connected Account. |
| `OUT_OF_RETENTION` | The window ends more than 92 days ago. Say so; there's no data to query. |
| `TOO_RECENT` | The whole window falls in the last 15 minutes. Widen it. |
| `INCOMPLETE` | A report response was truncated, so no conclusion was drawn. Rerun once with half the `WINDOW_DAYS`. If it's still `INCOMPLETE`, report it. |
| `INVALID_RECORD` | The script's own consistency check failed, which is a script bug. Report `problems` verbatim and draw no conclusion. |
| `BAD_INPUT` | `ERROR_CLASS` must be `"5xx"` or `"4xx"`. |
| `REJECTED` | The report API refused `query`. Report `error` verbatim. With a 403, give both possible causes: the Hostname belongs to a different Account than the connected one, or the API client lacks Reporting access. Ask which applies. |
| "Backend response exceeded the size limit" | Shorten `WINDOW_DAYS` and rerun. |
| "callback time budget exhausted" or "execution deadline exceeded" | Rerun once unchanged. If it fails again, report it. |
| Other error | Report its `title`/`detail` verbatim. |

Retries count toward the budget. Done when there is a record for the final window, or a reported outcome.

## 2. Analyze

Build the analysis only from the record. Read it this way:

- **Conclusion.** `conclusion` answers both questions:

  | `conclusion` | Rose above the reference level? | Crossed the impact threshold? |
  |---|---|---|
  | `impact_threshold_crossed` | Yes | Yes |
  | `elevated_below_impact_threshold` | Yes | No |
  | `no_increase_detected` | No bucket passed the elevation test | No |
  | `inconclusive` | Can't say | Can't say |

  - **`elevated_below_impact_threshold`**: the rate did rise, just not past the threshold. Never call that "no spike" or "normal".
  - **`no_increase_detected`**: means no bucket passed the test in `policy`, not that nothing changed.
  - **`inconclusive`**: give `inconclusive_reasons`. You may describe the shape of `series`, but don't call any part of it elevated or a spike.
- **Policy.** Say what the two tests meant in this run, from `policy` and the episode:
  - **Elevated:** the rate is at least `elevated_factor` × the baseline for that UTC hour of day, **and** the bucket has at least `min_errors_at_peak` errors. That floor is the larger of `min_errors` and `error_floor_share` × the hour's normal requests per bucket, capped at `floor_cap_share` × those requests (so an outage on a small Hostname still counts), and never below `absolute_min_errors`. `min_errors_per_bucket_range` gives its range in this run. Because the floor follows traffic, on a busy Hostname it also works as a minimum error rate of about `error_floor_share`.
  - **Impact:** elevated, and the rate is at least the baseline plus `impact_delta_pct` percentage points.
  - Always give the bucket length (`bucket_seconds`): the same count means a very different intensity per 5 minutes than per day.
  - **Known limit:** `floor_pct_of_normal_requests_range` is the floor as a share of the Hostname's normal requests. A failure affecting fewer requests than that can't count as elevated. If its upper end is above about 1%, say so and give the number. For example: "on this Hostname, fewer than 4.5% of requests failing in a bucket can't be flagged".
- **Baseline.** The baseline is an estimate of the Hostname's typical error rate for each UTC hour of day, not a measured fact. Quote `baseline.method`, `baseline.range_pct`, the reference dates, `reference.hours_with_traffic` and `reference.hits`, and give `baseline_at_peak_pct` for each episode. Also mention:
  - `baseline.hours_using_all_hours_baseline`: hours with too little reference data, which use the all-hours baseline instead.
  - `reference.elevated_buckets_in_reference` above 0: the reference itself held elevated buckets, which can raise the baseline.
  - `baseline.is_zero: true`: in most reference traffic there were no errors, so "elevated" only means errors appeared.
  - `reference.provisional: true`: the reference is still filling in.
  - A `window_fallback` source is never reliable, which is why the result is inconclusive.
- **Onset.** It's uncertain. Report it as an interval, never as one precise time.
  - `possible_rise_start` is the first elevated bucket, and `onset_interval` bounds when the rise began.
  - `first_impact_bucket` is when the impact threshold was first crossed. Report it separately.
  - A rise too small to pass the elevation test may have started before `onset_interval.earliest`.
  - `onset_interval.earliest: null` means the onset is unknown: it was before the window (`onset_before_window`) or after a bucket with no rows (`onset_after_missing_rows`).
- **Each episode.** Give:
  - `end`, or "still ongoing" if `ongoing_at_window_end`.
  - `error_rate_pct` and `peak_rate_pct` next to the baseline, and `excess_errors`.
  - "Provisional" if `provisional`.
- **Data quality.** Before any conclusion, state:
  - The `requested_window` and the `analyzed_window`. If `recent_buckets_excluded`, say that the stretch from `analyzed_window.end` to `requested_window.end` wasn't analyzed because its data is still arriving.
  - If `analyzed_window.partial_last_bucket` is set, the last bucket covers only that span (`covers_share` of a full bucket), filled from 5-minute data. Its counts are smaller than a full bucket's; its rate is comparable.
  - `buckets_without_rows`, and the `no_rows_ranges`. Say they mean missing data or no traffic, and that the report can't tell which. A bucket without rows splits episodes; it never counts as normal.
- **Response codes.** List `response_codes` for each episode that has a breakdown. If `breakdown_skipped` is set, the codes are unknown, not zero.
- **CP codes.** `affected_cpcodes` lists the CP codes that reported these errors. Which paths or Properties they belong to needs configuration evidence, which this skill doesn't have. Don't map them to paths.
- **Origin counts.** `origin_to_edge_hits_ratio` (per episode and per code) is origin requests divided by edge requests, two separate aggregate counts. Give the number with that name, and draw no conclusion from it:
  - Not that the failed requests reached origin.
  - Not that origin or the edge produced the codes.

  For request-level evidence, use the error-investigation skill with a Reference ID.
- **Traffic.** `traffic_vs_reference_median` is the episode's requests divided by the reference's median requests for the same UTC hours and bucket size. A long episode dilutes a short surge, so also give `peak_bucket_traffic_vs_reference_median`, the busiest bucket on the same scale. Give the numbers. Don't say what caused them.
- **Reference percentile.** `peak_reference_percentile` is the share of reference buckets, at the same hour and bucket size, with a lower rate than the peak. It's context, not a test: give it as "higher than N% of reference buckets at this hour".
- **Series.** `series.points` shows the shape: a step, a ramp or a short burst. `max_bucket_rate_pct` keeps each point's highest bucket, so a short peak isn't averaged away. Describe the shape in one sentence.
- **Follow-ups.** A follow-up refines one episode of the main run; it never replaces the main run.
  - For a zoom, confirm that `reference.start`/`end` match the main run (`reference.source: "given"`). For a widen, say the baseline was recalculated, and give both reference periods.
  - **Overall conclusion:** the main run's conclusion, over the main run's analyzed window. One exception: if a zoom with the same reference crosses the impact threshold inside an episode the main run rated `elevated`, the overall conclusion becomes `impact_threshold_crossed`. Say that the zoom found it.
  - Report the refined onset or impact time from the zoom, and keep every other episode from the main run.

**Hard rules:**
- **Every claim needs a field.** Don't bring in outside knowledge about the Hostname, its origin or its traffic.
- **Label every inference** with *Inference:*, and make none about which side produced an error code.
- **No causes, no recommendations.** This skill says when and how much, not why.

## 3. Output

In this order:

1. **Headline:** one line: Hostname, analyzed window in UTC, and the conclusion in words, with the top episode's rate against the baseline.
2. `## Data quality`: the requested and analyzed windows, excluded or provisional data, buckets without rows, and the baseline's reliability. One or two lines.
3. `## Episodes`: a table of possible rise start, onset interval, first impact bucket, end, error rate vs baseline, peak, and traffic vs reference median. Below it, per episode: top response codes, affected CP codes and the origin-to-edge hits ratio. Then one sentence on the shape of the series.
4. `## Next step`: if there is an episode and the conclusion isn't `inconclusive`, offer the change-history skill with `WINDOW_END` = the episode's `change_window.end` and `WINDOW_DAYS` = its `change_window.days`. After a zoom, use the zoom's `change_window`; it's narrower. Copy both values; don't compute your own. The window covers the onset interval and the first impact bucket. It's a search window, not a resolved onset time. If the user already asked what changed or why, run change-history now instead of offering it.
5. `## Spike record`: the main run's `result` as one fenced `json` block, copied exactly as the tool returned it. Then, for each follow-up, a `### Follow-up: <zoom or widen> of the episode at <possible_rise_start>` heading and its `result` as its own fenced `json` block, also copied exactly.
