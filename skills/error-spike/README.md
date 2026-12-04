# Error Spike

A Claude Code and Codex skill that compares a Hostname's 5xx (or 4xx) error rate against a baseline from the same UTC hour of day in the previous week. It answers separately whether the rate rose above its reference level and whether it crossed an impact threshold, and reports when, by how much, which response codes appeared, and which CP codes were affected.

The skill only reports. Every call is a read; it changes nothing on the Account.

## Requirements

- **The Akamai MCP Server** connected to Claude Code or Codex, on the Account that serves the Hostname.
- **Reporting** access (the `delivery/traffic/current` report) for the connection's API client.
- Nothing to install locally. `scripts/spike_record.py` runs inside the Akamai MCP Server's own `execute` sandbox. If the server exposes tools directly, the agent follows the script as a spec.
- **Sonnet or Opus.** Haiku is not recommended. In tests it ran the script and pasted the report sections correctly, but the Analysis it writes itself contradicted the record: it called bursts more frequent when they were less frequent, and generalized from 10 listed episodes and 2 code breakdowns to the whole window. The report sections, which the script generates, are identical across models.

## What the data can and can't say

- Traffic is reported per **requested Hostname**, in 5-minute, hourly or daily buckets, for the last **92 days**.
- **Recent data is incomplete.** Akamai's target is 95% complete within 15 minutes and 99% within 6 hours. The script excludes the last 15 minutes and marks anything in the last 6 hours as provisional.
- **A bucket with no rows** can mean data is missing or that there was no traffic. The report can't distinguish them. A bucket with rows but no error row means zero errors.
- **No URL breakdown.** The Akamai MCP Server exposes no URL reports, so the skill breaks errors down by response code and CP code, not by URL. For one failing request, use the error-investigation skill with its Reference ID.
- **Edge and origin hits are separate aggregate counts.** The report doesn't match a failed request from a client to an origin request. It can't show whether a failed request reached the origin, or which side produced the error code.

## Install

A skill is a folder containing a `SKILL.md`. Put this folder, `error-spike/`, where your agent looks for skills. A symlink to a clone of this repo keeps the skill updated with `git pull`.

```sh
git clone https://github.com/pmedranos/akamai-mcp.git
cd akamai-mcp
```

### Claude Code

Pick one scope:

```sh
# Every project, for your user only
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/error-spike" ~/.claude/skills/error-spike

# One project, shared with everyone who works in it
mkdir -p /path/to/project/.claude/skills
ln -s "$PWD/skills/error-spike" /path/to/project/.claude/skills/error-spike
```

Use `cp -R` instead of `ln -s` if you don't want a link back to the clone. Restart Claude Code, or start a new session, then check that `/error-spike` appears in the `/` menu.

### Codex

```sh
mkdir -p ~/.codex/skills
ln -s "$PWD/skills/error-spike" ~/.codex/skills/error-spike
```

Restart Codex. `agents/openai.yaml` supplies the display name, the default prompt and the MCP dependency.

### Connect the Akamai MCP Server

The Akamai MCP Server is in private beta, so ask your Akamai contact for its URL and credentials. Then register it as a remote MCP server named **`akamai-mcp`**:

- **Claude Code:** `claude mcp add --transport http akamai-mcp <server-url>`. Run `/mcp` to check that it's connected.
- **Codex:** add it to `~/.codex/config.toml`:

  ```toml
  [mcp_servers.akamai-mcp]
  url = "<server-url>"
  ```

> **Use the server name `akamai-mcp`.** In `agents/openai.yaml`, the skill declares its MCP dependency by server name (`value: "akamai-mcp"`). Codex matches that name against the `[mcp_servers.<name>]` entries in `config.toml`. If you register the server under another name, either rename the entry to `akamai-mcp` or change `value` in `agents/openai.yaml` to your name.
>
> Claude Code doesn't read `agents/openai.yaml`, and `SKILL.md` refers to the server's tools, not its name. Any name works there, but `akamai-mcp` keeps both agents consistent.

## Usage

```text
/error-spike www.example.com
```

- **Window.** By default, the skill checks the past week. Add "past 2 days", "past hour", "between A and B" or "around <time>" to change it. A date without a time covers the whole UTC day (00:00 to 23:59), and a range of dates includes both end days: "November 18th to November 19th" is Nov 18 00:00 to Nov 19 23:59 UTC. The bucket size follows from the window length: up to 2 days → 5 minutes, up to 14 → hourly, longer → daily.
- **What's possible.** The last 15 minutes can't be analyzed because that data is still arriving, so "past 5 minutes" isn't possible. The skill says so and checks the past hour instead, which ends 15 minutes ago. A window can reach back at most 85 days: the report keeps 92, and the comparison needs the 7 days before the window. Whenever the analyzed window differs from the requested one, the skill says what changed and why.
- **5xx or 4xx.** By default, the skill tracks 5xx errors. Add the word `4xx` to track 4xx instead.
- **In Codex**, mention `$error-spike` and name the Hostname.

A reference baseline is built from the 7 days before the window, in 5-minute buckets, per UTC hour of day. If the reference has fewer than 24 hours of traffic, the result is `inconclusive`.

## How it works

For each UTC hour of day (with the hours either side), the script estimates a baseline error rate from the 7 days before the window, at 5-minute resolution: the request-weighted median rate. An hour seen on fewer than 3 days uses the all-hours baseline instead. Daily windows use one all-hours baseline. It compares the analyzed window's buckets to the baseline for the same hour:

- **Elevated:** the error rate is at least 2× the baseline **and** the rise isn't chance: at the baseline rate, that many errors would happen less than 1 time in 10,000. There is no fixed error count. On large volumes the chance test settles at the 2× rule; on small volumes, where a couple of errors can double the rate by luck, it asks for a bigger multiple. The record gives the smallest rise each run could detect. Where an hour's median rate is zero, the baseline is that hour's average rate, or 3 / its requests if the reference had no errors at all.
- **Impact:** elevated, and the error rate is at least 1 percentage point above the baseline.

The analysis gives four conclusions:

| Conclusion | Meaning |
|---|---|
| `impact_threshold_crossed` | The rate rose above its reference level **and** crossed the impact threshold. |
| `elevated_below_impact_threshold` | The rate rose above its reference level but didn't cross the impact threshold. Never "normal" or "no spike". |
| `no_increase_detected` | No bucket met the elevation test. |
| `inconclusive` | No reliable baseline: the reference has fewer than 24 hours of traffic, or a given reference period overlaps the window. |

An hourly or daily window rarely ends on a bucket boundary. Its last, partial bucket is filled from 5-minute data up to the freshness cut, so the most recent stretch, often the one that matters, is analyzed rather than dropped.

The skill budgets at most 3 investigation runs (one main, up to 2 follow-ups), each with up to 6 report queries. Follow-up runs refine an episode: a zoom at 5-minute resolution if hourly or daily coarsens a burst, or a widen if the rise began before the analyzed window. If the conclusion is inconclusive, no follow-ups are run.

## Tuning the thresholds

If the user asks for different elevation or impact thresholds, the agent edits the `POLICY` block in `scripts/spike_record.py`:

- `ELEVATED_FACTOR`: the multiplier against the baseline (default 2.0).
- `CHANCE`: how unlikely the errors must be at the baseline rate (default 0.0001, or 1 in 10,000). Smaller asks for stronger evidence.
- `IMPACT_DELTA_PCT`: the percentage-point buffer above the baseline (default 1.0).

Say in the analysis what changed. The script's other values are internal tuning and should not be changed without understanding the data quality tradeoffs.

## Testing

Run the test suite from the repo root:

```sh
python3 -m unittest tests.test_error_spike -v
```

Tests use a fake `call_tool` that serves synthetic traffic models. Each test case controls what the report contains and verifies the script's logic. When editing the script, run the tests to catch regressions.

## Files

| File | Purpose |
|---|---|
| `SKILL.md` | The instructions the agent follows: gather the facts, analyze them, decide on follow-ups, format the output. |
| `scripts/spike_record.py` | Builds the spike record inside the Akamai MCP Server's `execute` sandbox, plus `report`: the answer's fixed sections as ready-made text (headline, data quality, episode table, codes, change-history windows, the record's heading) next to the `record` itself, which stays plain JSON in `execute`'s output so it can be pasted without un-escaping. The record holds the required `follow_ups` with their inputs. The agent pastes `report` and `record` unchanged and writes only a short Analysis, so answers match across models. Only the five marked input lines are edited per run. |
| `agents/openai.yaml` | Codex metadata: display name, default prompt, MCP dependency on the server named `akamai-mcp`. |
