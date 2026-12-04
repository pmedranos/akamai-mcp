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

**Model:** use Sonnet or Opus. Haiku runs the script and pastes the report correctly, but its own `## Analysis` can contradict the record. If you are Haiku, tell the user this once at the top of the answer: the report sections are reliable, the Analysis may contain errors.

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

An `OK` result is `{"status", "report", "record"}`. Every field this file names, such as `follow_ups` or `reference.end`, is in `record`.

1. **Main run** with the window above and `REFERENCE_END = None`.
2. **Follow-up runs:** run every entry of the main run's `follow_ups`, in order, with its `WINDOW_END`, `WINDOW_DAYS` and `REFERENCE_END` copied exactly. They are **required**: don't skip one because the main run looks clear. Run nothing else, and never run a follow-up's own `follow_ups`.
   - **Zoom** (`type: "zoom"`): hourly and daily buckets average a short burst over the whole bucket, so the zoom re-checks one episode at 5 minutes against the main run's reference. If the user asked about a different episode, zoom that one instead: use its `zoom.impact`, `zoom.peak` or `zoom.onset` window, with `REFERENCE_END` = the main run's `reference.end`.
   - **Widen** (`type: "widen"`): an episode began before the window. The wider window needs its own reference, so the baseline is recalculated.
   - An `inconclusive` result has no follow-ups. Report it.

**B. The server exposes tools directly** (`report_get_report_data`, …): use `scripts/spike_record.py` as the spec and follow it step by step.
1. **Reference:** query the 7 days before the window (or ending at `REFERENCE_END`) in 5-minute buckets twice, filtered to the Hostname: once for all requests, once for `ERROR_CLASS` only. Build the baseline profile exactly as `reference()` and `profile()` do.
2. **Window:** query the analyzed window (after the freshness cut) at the bucket size above, by `responseClass`. If the freshness cut falls inside an hour or day, query that partial bucket in 5-minute buckets and add it up as the last bucket, as `spike_record()` does with `window_tail`. Classify the buckets and build the episodes exactly as `spike_record()`, `runs()` and `episode()` do.
3. **Breakdown:** for up to 2 episodes, query `cpcode` × `responseCode`, filtered to the Hostname and `ERROR_CLASS` (`breakdown()`).
4. **Build the record** with exactly the fields of `spike_record()`, then build `report` exactly as `render()` does. Never paste raw report rows into the conversation.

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
| `BAD_INPUT` | `ERROR_CLASS` must be `"5xx"` or `"4xx"`. |
| `REJECTED` | The report API refused `query`. Report `error` verbatim. With a 403, give both possible causes: the Hostname belongs to a different Account than the connected one, or the API client lacks Reporting access. Ask which applies. |
| `CodeTooLarge` or any error about the code itself | Stop and report it verbatim. Never write your own script, shorten this one, or query raw rows instead. |
| "Backend response exceeded the size limit" | Shorten `WINDOW_DAYS` and rerun. |
| "callback time budget exhausted" or "execution deadline exceeded" | Rerun once unchanged. If it fails again, report it. |
| Other error | Report its `title`/`detail` verbatim. |

Retries count toward the budget. Done when there is a record for the final window, or a reported outcome.

## 2. Analyze

Each run's `report` already holds the fixed parts of the answer as text, built from the record: the headline, data quality, policy, episode table, response and CP codes, recurring bursts, the change-history windows and the record's heading. **Paste them and `record` unchanged** (see section 3). Your own text is one section, `## Analysis`, of 2 to 5 sentences, built only from the records:

- **Shape:** one sentence on `series.points`: a step, a ramp, or short bursts. `max_bucket_rate_pct` keeps each point's highest bucket, so a short peak isn't averaged away.
- **Follow-ups:** what each one changed. For a zoom, the refined onset or impact time. For a widen, say the baseline was recalculated, and give both reference periods.
  - **Overall conclusion:** the main run's. One exception: if a zoom crosses the impact threshold inside an episode the main run rated elevated, the overall conclusion becomes "crossed the impact threshold". Say that the zoom found it.
- **Inferences**, if any, each labeled *Inference:*.

Read the numbers the way the record pairs them:
- Compare a rate only with its own baseline: an episode's rates with its `baseline_at_peak_pct`, `totals.error_rate_pct` with `reference.pooled_rate_pct`. `baseline.all_hours_rate_pct` is a median of bucket rates, not the reference's overall rate.
- Episodes are runs of elevated **error rate**, not of traffic.
- Don't add up, rank or apportion figures across episodes. The `episodes_not_listed` episodes aren't in the record.

What the conclusions mean, so the Analysis doesn't contradict them:
- "Rose above its baseline but stayed below the impact threshold": the rate did rise. Never call it "no spike" or "normal".
- "No bucket passed the elevation test": not that nothing changed.
- "Inconclusive": don't call any part of the window elevated or a spike.
- Recurring bursts are real errors, not noise. Impact episodes are never part of them.
- CP codes say which CP codes reported the errors, not which paths or Properties. Don't map them.
- The origin-to-edge hits ratio divides two separate aggregate counts. Draw no conclusion from it about which side produced the errors. For request-level evidence, use the error-investigation skill with a Reference ID.

**Hard rules:**
- **Every claim needs a field.** Don't bring in outside knowledge about the Hostname, its origin or its traffic.
- **Label every inference** with *Inference:*, and make none about which side produced an error code.
- **No causes, no recommendations.** This skill says when and how much, not why.

## 3. Output

In this order:

1. **Only if the analyzed window differs from the one the user asked for** (see *What's possible*): one line saying what they asked for, what wasn't possible and why, and what was analyzed instead.
2. The main run's `report.head`.
3. Each follow-up's `report.head`, in the order they ran. For a widen, put the line `## Follow-up: widened window` before it.
4. `## Analysis`: your section from step 2.
5. `report.next_step`: the zoom's if a zoom ran and its `next_step` isn't empty (it's narrower), otherwise the main run's. Leave it out if it's empty. If the user already asked what changed or why, run the change-history skill with those windows now instead of offering it.
6. For the main run, then each follow-up: its `report.record_heading`, then its `record` in a fenced `json` block, exactly as `execute` returned it.

**Unchanged means character for character.** Don't reformat, reorder, shorten, translate or correct anything inside `report.head`, `report.next_step` or `record`. Keep the record on one line as returned: don't pretty-print or escape it. If something in them looks wrong, say so in the Analysis.
