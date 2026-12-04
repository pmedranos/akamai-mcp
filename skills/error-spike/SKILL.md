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

- Traffic is reported per **requested Hostname**, in 5-minute, hourly or daily buckets, for the last **92 days**. The comparison needs the 7 days before the window, so a window can reach back at most **85 days**.
- **Recent data is incomplete.** Akamai's *target* is 95% of data within 15 minutes and 99% within 6 hours. These are targets, not guarantees. The script doesn't analyze buckets that end in the last 15 minutes, and it marks anything in the last 6 hours as provisional.
- **A bucket with no rows** can mean the data is missing or that there was no traffic. The report can't tell them apart. A bucket that has rows but no error row means zero errors.
- There is **no URL breakdown**. The Akamai MCP Server exposes no URL reports, so this skill can't say which URLs failed. For one failing request, use the error-investigation skill with its Reference ID.
- **Edge and origin hits are separate aggregate counts.** The report doesn't match a failed client request to an origin request. So it can't show whether a failed request reached origin, or who produced its response code.

## 1. Gather the facts

**No Hostname?** If the user's message names neither a Hostname nor a URL, ask for one and stop. A wildcard (`*.example.com`) isn't enough: traffic is reported per concrete Hostname, so ask which one. Never use a Hostname from this file, the script, or an earlier conversation the user didn't point to.

**Which window?** The window is `WINDOW_DAYS` days ending at `WINDOW_END` (`None` = now; otherwise ISO UTC, `"2026-11-04T06:00:00Z"`). Write hours and minutes as fractions of a day: 2 hours is `2/24`, 30 minutes is `30/1440`.

| The user says | `WINDOW_END` | `WINDOW_DAYS` |
|---|---|---|
| No time at all | `None` | `7` (the default: the past week) |
| "Past/last N minutes, hours, days or weeks" | `None` | N converted to days |
| "Since <time>" | `None` | now − that time |
| "Between <time A> and <time B>" | B | B − A |
| "Around <time>" | that time + 3 h (`None` if that's in the future) | `12/24` |
| "On <date>", "yesterday" (a date, no time) | midnight after that day | `1` |
| "From <date A> to <date B>" (dates, no times) | midnight after B | days from A through B, both included |

- **A date without a time covers the whole day, 00:00 to 23:59 UTC.** A range of dates includes both end days. For example, "November 18th to November 19th" is `WINDOW_END = "2026-11-20T00:00:00Z"` and `WINDOW_DAYS = 2`: Nov 18 00:00 to Nov 19 23:59 UTC. A date without a year is the most recent one in the past. State the window you analyzed in the headline, with both ends in UTC.
- A clock time without a timezone: ask for the timezone before running.

**What's possible.** Compare the request with these limits before running. If the window that can be analyzed differs from the one the user asked for, say so in one line before the result: what they asked for, what isn't possible and why, and what was analyzed instead. Never swap the window silently.

| Request | What the data allows | What to do |
|---|---|---|
| Lies entirely in the last 15 minutes ("past 5 minutes", "past 15 minutes") | **Not possible.** That data is still arriving, so it isn't analyzed. | Say so, then run the closest possible window instead, `WINDOW_DAYS = 1/24` (the past hour), and label it as such. Its analysis ends 15 minutes ago. |
| Up to about 1 hour, ending now ("past 30 minutes", "past hour") | Possible, but only the part older than 15 minutes, in a few 5-minute buckets, all provisional | Say how much is analyzed: the past hour is 45 minutes, 9 buckets. |
| Up to 2 days ("past 2 days") | 5-minute buckets. Anything in the last 6 hours is provisional. | Run it. |
| 2 to 14 days (including the default week) | Hourly buckets. A burst of a few minutes is averaged over its hour. | Run it. A zoom follow-up re-checks an episode at 5 minutes. |
| 14 to 85 days | Daily buckets. A burst is averaged over its day. | Run it, and mention the zoom. |
| More than 85 days, or starting more than 85 days ago | **Partly possible.** The report keeps 92 days, and the comparison needs the 7 days before the window. | The script moves the start to `limits.earliest_analyzable_start` (`start_clamped: true`). Say so. |
| Ends more than 85 days ago | **Not possible.** | The script returns `OUT_OF_RETENTION`. |
| Finer than 5 minutes ("at 10:03") | The finest bucket is 5 minutes. | Report times as 5-minute buckets. |

When the window ends partway through an hour or day, the script fills that last bucket from 5-minute data, so the most recent stretch is analyzed rather than dropped.

**Which errors?** `ERROR_CLASS = "5xx"` unless the user asks about 4xx.

**Policy.** The script's `POLICY` block sets what counts as elevated and as impact. Change it only when the user asks for different thresholds, and say so in the analysis.

**Budget for the whole investigation:** at most **3 runs** (1 main run plus at most 2 follow-ups), each with at most 6 report queries (2 for the reference, 1 for the window, 1 for a partial last bucket, up to 2 breakdowns). That's at most 18 report queries. Don't make discovery or metadata calls (`search`, `get_schema`, `report_get_report_metadata`) for this skill. Each record reports `queries_used`.

How you call Akamai depends on how the Akamai MCP Server is exposed in this session.

**A. The server has an `execute` tool** (it runs Python scripts that call `call_tool`). Read `scripts/spike_record.py`, which sits next to this file, and pass the whole file as `code`.

The script has a marked block at the top with five lines: `HOSTNAME`, `WINDOW_END`, `WINDOW_DAYS`, `ERROR_CLASS` and `REFERENCE_END`. **Change only those five lines** (and the `POLICY` block, if the user asked). Don't remove comments, shorten functions, or edit anything else.

1. **Main run** with the window above and `REFERENCE_END = None`.
2. **Follow-up runs**, at most two in total, only when the record calls for them:
   - **Zoom: required** when `granularity_may_hide_bursts` is `true` and there is at least one episode. Make at least one zoom run; don't skip it because the main run looks clear enough. Each episode then has a `zoom` object with ready-made 5-minute windows. Pick the episode that matters (the one the user asked about, else the first impact episode, else the one with the largest `excess_errors`) and choose:
     - `zoom.peak`, when the conclusion is `elevated_below_impact_threshold`. An hourly or daily bucket averages a short burst over the whole bucket, so a burst that crosses the threshold in 5 minutes can look below it.
     - `zoom.impact`, to pin down when the impact threshold was crossed.
     - `zoom.onset`, to pin down when the rise began (the user wants to know what changed, or when it started).

     Set `WINDOW_END` and `WINDOW_DAYS` to the chosen window's `end` and `days`, copied exactly, and **`REFERENCE_END` to the main run's `reference.end`**, so the zoom is measured against the same reference period. Onset and impact can need separate zooms when a long rise comes before the impact crossing.
   - **Widen:** an episode has `onset_before_window: true`. Rerun with `WINDOW_DAYS` doubled (max 85), the same `WINDOW_END`, and `REFERENCE_END = None`. The reference has to move before the wider window, so **the baseline is recalculated**. Say so, and give both reference periods.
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
| `OUT_OF_RETENTION` | The window ends before `earliest_analyzable_start`: the report keeps 92 days, and the comparison needs the 7 days before the window. Say so, and give `earliest_analyzable_start` as the oldest possible start. |
| `TOO_RECENT` | The whole window falls in the last 15 minutes, whose data is still arriving. Say so, give `latest_analyzable_end`, and rerun once with `WINDOW_END = None`, `WINDOW_DAYS = 1/24` (see *What's possible*). |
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
  - **Elevated:** the rate is at least `elevated_factor` × the baseline for that UTC hour of day, **and** that many errors would happen by chance at the baseline rate less often than `chance` (1 in 10,000 by default). There is no fixed error count: the test is the increase over the baseline. Give each episode's `peak_vs_baseline` as "N× the baseline".
  - **Not chance:** with few requests in a bucket, a couple of errors can double the rate by luck, so a small bucket needs a bigger multiple. `smallest_detectable_multiple_range` is the smallest rise the buckets in this run could show. If its upper end is above about 5, say so. For example: "in the quietest hours, a rise below 12× the baseline can't be told apart from chance".
  - **Impact:** elevated, and the rate is at least the baseline plus `impact_delta_pct` percentage points.
  - Always give the bucket length (`bucket_seconds`): the same rate over 5 minutes and over a day means very different things.
- **Baseline.** The baseline is an estimate of the Hostname's typical error rate for each UTC hour of day, not a measured fact. Quote `baseline.method`, `baseline.range_pct`, the reference dates, `reference.hours_with_traffic` and `reference.hits`, and give `baseline_at_peak_pct` for each episode. Also mention:
  - `baseline.hours_using_all_hours_baseline`: hours with too little reference data, which use the all-hours baseline instead.
  - `reference.elevated_buckets_in_reference` above 0: the reference itself held elevated buckets.
  - `baseline.hours_with_zero_error_median`: hours where most reference traffic had no errors. Their baseline is the reference's average rate for that hour, or, if it had no errors at all, the highest rate consistent with seeing none (3 / its requests). There, "elevated" means errors appeared where there were almost none.
  - `reference.provisional: true`: the reference is still filling in.
  - A `window_fallback` source is never reliable, which is why the result is inconclusive.
- **Onset.** It's uncertain. Report it as an interval, never as one precise time.
  - `possible_rise_start` is the first elevated bucket, and `onset_interval` bounds when the rise began.
  - `first_impact_bucket` is when the impact threshold was first crossed. Report it separately.
  - A rise too small to pass the elevation test may have started before `onset_interval.earliest`.
  - `onset_interval.earliest: null` means the onset is unknown: it was before the window (`onset_before_window`) or after a bucket with no rows (`onset_after_missing_rows`).
- **Recurring bursts.** Compare `elevated_bucket_share` (the share of the window's buckets that were elevated) with `reference.elevated_bucket_share` (the same share in the reference week). If both are above about 5% and within a factor of 2 of each other, the Hostname's elevated episodes that stayed below the impact threshold are recurring bursts that were already there the week before. Say so in one sentence, and give both shares. The bursts are still real errors: report them, and don't call them noise or normal. If the window's share is much higher than the reference's, say the bursts became more frequent.
  - This applies only to episodes below the impact threshold. Report every impact episode on its own, before the recurring-bursts sentence, and never describe it as part of the recurring pattern.
- **Each episode.** Give:
  - `end`, or "still ongoing" if `ongoing_at_window_end`.
  - `error_rate_pct` and `peak_rate_pct` next to the baseline, `peak_vs_baseline`, and `excess_errors`.
  - "Provisional" if `provisional`.
- **Data quality.** Before any conclusion, state:
  - The `requested_window` and the `analyzed_window`. If `recent_buckets_excluded`, say that the stretch from `analyzed_window.end` to `requested_window.end` wasn't analyzed because its data is still arriving. If `start_clamped`, say that the start was moved from `requested_window.start` to `analyzed_window.start`, so that the 7-day reference stays inside the report's 92-day retention.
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

1. **Headline:** one line: Hostname, analyzed window in UTC, and the conclusion in words, with the top episode's rate against the baseline. If the analyzed window differs from the one the user asked for, first add one line saying what wasn't possible and why (see *What's possible*).
2. `## Data quality`: the requested and analyzed windows, excluded or provisional data, buckets without rows, and the baseline's reliability. One or two lines.
3. `## Episodes`: a table of possible rise start, onset interval, first impact bucket, end, error rate vs baseline, peak, and traffic vs reference median. Below it, per episode: top response codes, affected CP codes and the origin-to-edge hits ratio. Then one sentence on the shape of the series.
4. `## Next step`: if there is an episode and the conclusion isn't `inconclusive`, offer the change-history skill with `WINDOW_END` = the episode's `change_window.end` and `WINDOW_DAYS` = its `change_window.days`. After a zoom, use the zoom's `change_window`; it's narrower. Copy both values; don't compute your own. The window covers the onset interval and the first impact bucket. It's a search window, not a resolved onset time. If the user already asked what changed or why, run change-history now instead of offering it.
5. `## Spike record`: the main run's `result` as one fenced `json` block, copied exactly as the tool returned it. Then, for each follow-up, a `### Follow-up: <zoom or widen> of the episode at <possible_rise_start>` heading and its `result` as its own fenced `json` block, also copied exactly.
