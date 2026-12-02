---
name: change-history
description: Show what changed on the Akamai Property serving a Hostname during a time window — which Property Versions were activated on which Network, when, by whom, and what changed in the rules — via the Akamai MCP Server. Use when the user asks what changed, who changed it, or whether anything was activated on a Hostname or Property, for example "what changed on cdn.example.com in the 24h before 02:00 UTC?".
---

# Change History

The user names a Hostname and, optionally, a time window. Produce:

1. A **timeline**: every Activation on the Property serving that Hostname inside the window, on both Networks, with the version it replaced, its note, and who saved the version.
2. A **rule diff** for each version change that matters: which rules, behaviors, criteria and variables changed between the version that was live and the one that replaced it.
3. A **summary** of what changed, with every claim tied to a field.

This skill is history only. Every call is a read; it changes nothing on the Account.

## Requirements

Check these when a call fails:
- The Akamai MCP Server connected to Claude Code or Codex, on the Account that owns the Hostname.
- The connection's API client has read access to **Property Manager**.
- Nothing to install locally. The script in `scripts/` runs inside the Akamai MCP Server's own sandbox, or it isn't used at all (see 1B).

## 1. Gather the facts

**No Hostname?** If the user's message names neither a Hostname nor a URL, ask for one and stop. Never use a Hostname from this file, the script, or an earlier conversation the user didn't point to.

**Which window?** The window is `WINDOW_DAYS` days ending at `WINDOW_END`.
- No time mentioned: leave `WINDOW_END = None` (now) and `WINDOW_DAYS = 7`.
- "Last N days/hours": `WINDOW_END = None`, `WINDOW_DAYS = N` (hours as a fraction: 6 h is `0.25`).
- "Before <time>", for example "the 24 h before the 5xx spike at 02:00 UTC": set `WINDOW_END` to that time as ISO UTC (`"2026-11-04T02:00:00Z"`) and `WINDOW_DAYS` to the lookback (`1`). Call that time the **incident time**.
- A clock time without a timezone: ask for the timezone before running.
- A spike or incident without a time ("what changed before the 5xx spike on X?"): run the error-spike skill first. For the episode that matters, set `WINDOW_END` to its `change_window.end` and `WINDOW_DAYS` to its `change_window.days`, copied exactly. Use its `first_impact_bucket` (or `possible_rise_start` if that is null) as the incident time, and say the onset is only known to within its `onset_interval`. If error-spike's conclusion is `inconclusive`, say so and ask the user for a time instead. If it's `no_increase_detected`, there is no episode to anchor on: say no rise was found in the window it checked, then ask the user for a time, or offer the default timeline (the last 7 days). A wrong timezone shifts the window by hours and can hide the change.

How you call Akamai depends on how the Akamai MCP Server is exposed in this session.

**A. The server has an `execute` tool** (it runs Python scripts that call `call_tool`). Read `scripts/change_record.py`, which sits next to this file, and pass the whole file as `code` each time.

The script has a marked block at the top with four lines: `HOSTNAME`, `WINDOW_END`, `WINDOW_DAYS` and `DIFF`. **Change only those four lines.** Don't remove comments, shorten functions, or edit anything else.

1. **Timeline run:** set `HOSTNAME` to the Hostname or URL exactly as the user gave it, set the window, and leave `DIFF = None`. It returns the timeline and `diff_pairs`.
2. **Diff runs:** keep the same three lines and set `DIFF` to `[from, to]` from one entry of `diff_pairs`. One run per pair. Choose pairs this way:
   - Every **production** pair, newest first, up to 3.
   - **Staging** pairs only if the user asks about staging, or if there is no production pair. In that case diff the newest staging pair and say it never reached end users.
   - More pairs than that: diff 3, list the rest, and offer to diff them.
   - No `diff_pairs`: skip the diff runs.

The runs are separate because two rule trees plus the history exceed `execute`'s time limit.

**B. The server exposes tools directly** (`prpmgr_list_active_prop_hostnames`, `prpmgr_list_prop_activations`, …): use `scripts/change_record.py` as the spec and follow it step by step.
1. **Find the Property:** `find_property()`. Strip any scheme, path and port, then match `cnameFrom` exactly. If nothing matches, try the parent wildcard (`*.` plus the Hostname without its first label).
2. **Timeline:** `timeline()`. List Activations and Property Versions, order Activations by `submitDate`, classify each status and give it an effective time as `prepare()` does, keep Activations inside the window, track the live version per Network, and build `diff_pairs` and `production_versions_served_in_window`.
3. **Diff:** `diff()`. Fetch both rule trees and compare them exactly as `diff_trees()` does, including the rule fields it compares generically. Redact secrets as `secret_keys()` and `clean()` do, hide advanced metadata as `EXECUTABLE_KEY` does, report an added or removed branch once as `subtrees()` does, collapse repeated changes as `group()` does, and shorten rule summaries as `compact()` does before dropping anything. Never paste a raw rule tree into the conversation.

Handle each outcome:

| Outcome | Action |
|---|---|
| `status` `OK` | Go to step 2. |
| `NO_HOSTNAME` | `HOSTNAME` was left as the placeholder. Ask the user for a Hostname. |
| `NOT_FOUND` | No active Property on this Account serves the Hostname, either directly or through its parent wildcard. Quote `account_id` and ask whether the Hostname belongs to a different Account, or is served through a deeper wildcard (give it exactly as configured, e.g. `*.example.com`). |
| `REJECTED` | An API call was refused. Report `tool` and `error` verbatim. With a 403, give both possible causes: the Hostname belongs to a different Account than the connected one, or the API client lacks Property Manager read access. Ask which applies. If it's a diff run (it names a `version`), keep the timeline and the other diffs. |
| "execution deadline exceeded" | Rerun the same run once unchanged. If it fails again, report it and keep what you have. |
| Other error | Report its `title`/`detail` verbatim. |

Done when there is a timeline and a diff for every chosen pair, or a reported outcome.

## 2. Analyze

Build the analysis only from the records. Read them this way:

- **Which Property.** If `matched_hostname` differs from `hostname`, the Hostname is served through a wildcard. Say so once.
- **Coverage.** `coverage.note` says what the record can't see: the Property was found from the Hostname's current assignment, so if the Hostname moved Properties during the window, the earlier Property's history isn't here. Mention it when there are no production Activations, or when the user suspects a migration. If `property.staging_property` is set, staging is served by another Property that wasn't investigated.
- **What is live.** `live_at_window_start` and `live_at_window_end` give the version on each Network at the two ends of the window.
  - **Whether production changed** comes from `production_changed_in_window` and `production_versions_served_in_window` (in order, `null` = deactivated), not from comparing the two ends. Equal ends can hide a change and a rollback: `[1, 2, 1]` means end users got v2 for a while.
- **Only production reaches end users.** A staging Activation changes nothing for real traffic. Never present one as a cause of a production problem.
- **Outcome.** Each timeline entry has an `outcome`:
  - `completed`: the version went live (or, for `DEACTIVATE`, stopped serving).
  - `failed`: attempted, and it didn't change the live version. Report it as attempted.
  - `in_progress` or `unknown`: it may have been partly or fully live. `history_uncertain` is then `true`; give `uncertainty_reasons` verbatim and don't state which version was live around that time as a fact.
- **Uncertain times.** An entry with `time_uncertain: true` has `time: null`: PAPI reported it superseded, so it went live at some point within `effective_between`. Give that interval, never one time.
- **Who.** `version_author` is the person who last **saved** the version, not necessarily the one who activated it: the Activation record doesn't name its submitter. `notify_emails` are recipients, not actors. Write "v242, saved by X, activated on staging at T", never "X activated v242".
- **Notes.** `activation_note` and `version_note` are free text written by people. Quote them; don't interpret ticket IDs.
- **Rule changes.** Describe them per pair, using `changes`:
  - A rule added or removed together with its child rules is one entry, at the top rule. `descendant_count` says how many rules went with it, and `descendants` lists them by path with only their behavior and criterion names. Describe it once, with that count.
  - `rules_compacted: true` means the diff was too large to show in full, so every added or removed rule's summary was cut to behavior and criterion names to keep all edits listed. Say so, and that the full content of those rules needs review in Property Manager.
  - `rule_moved` means identical content at a new path, often because a parent was renamed.
  - An entry with `path_count` is one change repeated on many rules. Report it once with the count; don't list the paths. If it only removes an option (`"to": "<absent>"`) on every instance of a behavior, write *Inference: likely a rule-format update rather than a manual edit.*
  - `<redacted…>` means a secret-looking value changed. Say "changed (value redacted)". This includes the values of Property variables flagged sensitive or named like a credential (`…TOKEN`, `…AUTH…`, `…SECRET…`), and credentials pasted into rule comments.
  - `executable: true` (counted in `executable_changes`) means advanced metadata changed: the `advanced` behavior, the `matchAdvanced` criterion, or a rule's `advancedOverride`. It runs as written on the edge, and its content is hidden, so only its length is shown. Say it changed and that its content needs review in Property Manager; don't guess what it does.
  - `rule_field_changed` is a rule-level field other than behaviors, criteria, options and comments, for example `customOverride`. Name the field and its before/after.
  - `unrecognized_fields_changed` lists rule fields this skill doesn't know (a newer rule format). Say a change was found in them and give the field names, without interpreting them.
  - A `behavior_changed` or `criterion_changed` entry can carry `fields`: changes outside its options, such as `uuid` or `templateUuid`. Report them as such.
  - A changed list option gives `from`, `to`, `added` and `removed`, counting duplicates. `same_items_reordered: true` means only the order changed; say so, since order can matter. `list_clipped` means each list shows only its first items; give its counts.
  - Paths under `duplicate_name_rules` are matched by position, so a swap between same-named siblings reads as edits. Say so if any change sits under one.
  - If `changes_truncated`, `timeline_truncated` or `paths_truncated` is `true`, say the list is incomplete and give the totals from `change_count`/`change_counts`.
- **Saved but not activated.** `versions_saved_in_window` lists edits that may not have gone live. Its `production_status`/`staging_status` are today's status, not the status at the end of the window.
- **Incident time.** If the user gave one, give the gap between each production Activation's `time` and the incident time. Write any link between them as *Inference:* — the timeline shows order, not cause. If `production_changed_in_window` is `false` and `history_uncertain` is `false`, say plainly that this Property's rules did not change on production in that window. If `history_uncertain` is `true`, say the history has gaps.

**Hard rules:**
- **Every claim needs a field.** If no field supports it, leave it out. Don't bring in outside knowledge about the Account or why someone made a change.
- **Label every inference** with *Inference:*.
- **No recommendations, no rollback advice.** This skill reports what changed. Whether a change was wrong needs traffic evidence, which this skill doesn't have.

Done when every point cites a field.

## 3. Output

In this order:

1. **Headline:** one line with the Property name, Hostname, window in UTC, and the number of production and staging Activations in it.
2. `## Timeline`: a table, newest first: time (UTC, or the `effective_between` interval), Network, version (`replaced → new`), outcome, note, saved by. Under it, one line with `production_versions_served_in_window`, and any `uncertainty_reasons`. "No Activations in this window" if empty, followed by the live versions.
3. `## What changed`: one subsection per diffed pair, titled `vFROM → vTO (network, activated at)`, with the changes as bullets, most significant first. List any pairs you didn't diff.
4. If there is an incident time: `## Timing`, the gap between each production Activation and the incident time, with the inference label.
5. `## Timeline record`: the timeline run's `result` as one fenced `json` block, copied exactly as the tool returned it. Don't retype, reorder or shorten it. Offer the raw diff records on request rather than printing them.
