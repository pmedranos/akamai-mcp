# Change History

A Claude Code and Codex skill that shows what changed on the Akamai Property serving a Hostname during a time window. It lists every Activation on both Networks with the version it replaced, its outcome, the note, and who saved it. For each production version change that matters, it shows which rules, behaviors, criteria and variables changed between the versions.

The skill only reports history. Every call is a read; it changes nothing on the Account.

## Requirements

- **The Akamai MCP Server** connected to Claude Code or Codex, on the Account that owns the Hostname.
- **Property Manager** read access for the connection's API client.
- Nothing to install locally. `scripts/change_record.py` runs inside the Akamai MCP Server's own `execute` sandbox. If the server exposes tools directly, the agent follows the script as a spec.

## What the data can and can't say

- The timeline lists every **Activation** in the window with its outcome (completed, failed, in progress or unknown), and the versions saved during the window. Only completed Activations change the live version.
- **Some go-live times are uncertain.** If PAPI reports a superseded Activation as `INACTIVE`, it was live, but its go-live time is only known to lie between its submission and its last update. The record gives that interval, and sets `history_uncertain` when such an entry or an unfinished Activation affects the window.
- **Which Property serves a Hostname** is found from its current assignment. If the Hostname moved to this Property during the window, the earlier Property's history isn't included.
- **What changed on production** comes from the list of versions actually activated, not from comparing start and end. A change and a rollback reads as `[v1, v2, v1]`, not an equals sign.
- **Only production reaches end users.** A staging Activation changes nothing for real traffic.
- **Secrets are redacted** in rule diffs: values in fields named or paired with "secret", "password", "token", "key", "credential", "authorization" or similar. The report notes that a value changed, with the value itself masked.
- **Advanced metadata is hidden** in rule diffs: the `advanced` behavior, `matchAdvanced` criterion, and rule-level `advancedOverride`. Their content runs as written on the edge and can embed anything, so only their changed status and length are shown. Manual review in Property Manager is needed to understand them.

## Install

A skill is a folder containing a `SKILL.md`. Put this folder, `change-history/`, where your agent looks for skills. A symlink to a clone of this repo keeps the skill updated with `git pull`.

```sh
git clone https://github.com/pmedranos/akamai-mcp.git
cd akamai-mcp
```

### Claude Code

Pick one scope:

```sh
# Every project, for your user only
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/change-history" ~/.claude/skills/change-history

# One project, shared with everyone who works in it
mkdir -p /path/to/project/.claude/skills
ln -s "$PWD/skills/change-history" /path/to/project/.claude/skills/change-history
```

Use `cp -R` instead of `ln -s` if you don't want a link back to the clone. Restart Claude Code, or start a new session, then check that `/change-history` appears in the `/` menu.

### Codex

```sh
mkdir -p ~/.codex/skills
ln -s "$PWD/skills/change-history" ~/.codex/skills/change-history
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
/change-history www.example.com
```

- **Window.** By default, the skill checks the last 7 days. Add "last N hours" or "last N days" to look further back. Add "before 2026-11-04T02:00:00Z" to set a specific end time (use UTC).
- **With the error-spike skill.** If the error-spike skill found a spike, run change-history with its `change_window` values to show what changed in and around that spike.
- **In Codex**, mention `$change-history` and name the Hostname.

The skill retrieves the timeline of Activations in a first run, then one rule diff per version change (up to 3 production changes, or 1 staging if there are no production changes). The runs are separate because two rule trees plus the history can exceed the execution time limit.

## How it works

A timeline run queries:
- The Property that serves the Hostname, from its current Hostname assignment (exact match, then the parent wildcard).
- All Activations and Property Versions for that Property.
- It orders Activations by submission date and filters to the analyzed window, tracking which version was live on each Network at the window's start and end.
- It identifies version changes where a completed Activation replaced one live version with another, and builds a list of version pairs to diff.
- It reports `production_versions_served_in_window`: the sequence of versions that actually ran on production, in order. If the sequence is `[v1, v2, v1]`, there was a change and a rollback.

A diff run queries both rule trees and compares them rule by rule:
- Rules are matched by their path of rule names. Same-named siblings are matched by position, so a swap between them reads as edits. A rule with identical content at a new path is reported as moved.
- Behaviors and criteria are compared by name and occurrence: added, removed, reordered, changed options, and changed fields outside the options. List options show before and after, including reorders and duplicate counts.
- Other rule fields, such as `customOverride`, are compared generically. Fields the script doesn't recognize are still reported, by name.
- An identical change repeated on many rules is collapsed into one entry with a count.
- A rule added or removed with its child rules is one entry at the top rule, with the child rules counted and listed by name.
- If the diff is too large to show in full, added and removed rules are cut to behavior and criterion names first, so every edit stays listed.
- Secrets in values are redacted; the report notes the redaction. That covers Property variables flagged sensitive or named like a credential, and credentials pasted into rule comments.
- Advanced metadata (`advanced`, `matchAdvanced`, `advancedOverride`) is never shown, only its changed status and length.

## Testing

Run the test suite from the repo root:

```sh
python3 -m unittest tests.test_change_history -v
```

Tests use a fake `call_tool` that serves PAPI responses shaped like the live Akamai MCP Server's. Each test case controls the Property structure, activations and versions, and verifies the script's logic. When editing the script, run the tests to catch regressions.

## Files

| File | Purpose |
|---|---|
| `SKILL.md` | The instructions the agent follows: gather the facts, analyze them, decide which diffs to show, format the output. |
| `scripts/change_record.py` | Builds the timeline and rule diffs inside the Akamai MCP Server's `execute` sandbox, in separate runs because of execution time limits. Only its four marked input lines are edited per run. |
| `agents/openai.yaml` | Codex metadata: display name, default prompt, MCP dependency on the server named `akamai-mcp`. |
