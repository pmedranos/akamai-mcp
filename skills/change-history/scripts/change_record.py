# Builds an Akamai Change History record for the Property serving a Hostname.
#
# Runs inside the Akamai MCP Server's `execute` sandbox, which provides
# call_tool(name, params). Two kinds of run, because fetching two large rule
# trees on top of the history doesn't fit one run's time limit:
#   Timeline run: set HOSTNAME (and the window), leave DIFF = None -> Activations, versions, diff_pairs
#   Diff run:     also set DIFF to one pair from diff_pairs        -> rule-level diff of the two versions
#
# When `execute` isn't available (tools are exposed directly), this file
# is the spec: make the same tool calls and apply the same logic.

# ==================== EDIT ONLY THESE FOUR LINES ====================
HOSTNAME = "<paste the Hostname exactly as the user gave it>"
WINDOW_END = None  # None = now. Otherwise an ISO time ("2026-11-04T02:00:00Z") or Unix epoch seconds.
WINDOW_DAYS = 7    # How far back from WINDOW_END to look.
DIFF = None        # Timeline run: None. Diff run: [from_version, to_version], e.g. [272, 274].
# ============== DO NOT CHANGE ANYTHING BELOW THIS LINE ===============

import json, re, time
from datetime import datetime, timezone

MAX_TIMELINE = 60      # newest entries kept in the timeline
MAX_BYTES = 60000      # diff output budget; changes beyond it are counted, not listed
MAX_STR = 400          # longer strings are cut, with an explicit marker
MAX_PATHS = 25         # paths listed for one change repeated on many rules; the rest are counted
MAX_LIST = 50          # list items shown per side of a changed list option; the rest are counted
SECRET_KEY = re.compile(r"(?i)(secret|passw|token|salt|private|credential|hmac|apikey|accesskey|"
                        r"signingkey|encryptionkey|transitionkey|^key$)")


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


def ts(s):
    return to_epoch(s) if s else None


# ---------- tool calls ----------

class Rejected(Exception):
    """A call the API refused: reported as status REJECTED with the tool and the API's error."""


def call(name, params, **context):
    r = call_tool(name, params)
    if not r.get("success"):
        raise Rejected(dict(context, tool=name, error=r.get("error") or r.get("message")))
    return r.get("data") or {}


# ---------- Property lookup ----------

def active_hostnames(name):
    r = call_tool("prpmgr_list_active_prop_hostnames", {"hostname": name})
    if not r.get("success"):
        return None, None, r.get("error") or r.get("message")
    d = r.get("data") or {}
    items = [i for i in (d.get("hostnames") or {}).get("items") or []
             if (i.get("cnameFrom") or "").lower() == name]
    return items, d.get("accountId"), None


def find_property(host):
    h = host.strip().lower().rstrip(".")
    if "://" in h:
        h = h.split("://", 1)[1]
    h = h.split("/", 1)[0].split(":", 1)[0]
    items, account, error = active_hostnames(h)
    if error:
        return None, {"status": "REJECTED", "hostname": h, "error": error}
    matched = h
    # A Hostname served only through a wildcard (cod.example.com via *.example.com) has no exact entry.
    if not items and not h.startswith("*.") and h.count(".") >= 2:
        matched = "*." + h.split(".", 1)[1]
        items, account2, error = active_hostnames(matched)
        account = account or account2
        if error:
            return None, {"status": "REJECTED", "hostname": h, "error": error}
    if not items:
        return None, {"status": "NOT_FOUND", "hostname": h, "account_id": account}
    by_net = {}
    for i in items:
        net = "production" if i.get("productionCnameTo") or i.get("productionEdgeHostnameId") else "staging"
        by_net[net] = i
    main = by_net.get("production") or by_net["staging"]
    prop = {"hostname": h, "matched_hostname": matched, "account_id": account,
            "property_id": main["propertyId"], "property_name": main.get("propertyName"),
            "contract_id": main["contractId"], "group_id": main["groupId"],
            "latest_version": main.get("latestVersion"),
            "active_on": sorted(by_net)}
    stg = by_net.get("staging")
    if stg and stg["propertyId"] != main["propertyId"]:
        prop["staging_property"] = {"property_id": stg["propertyId"], "property_name": stg.get("propertyName")}
    return prop, None


def ids(prop):
    return {"property_id": prop["property_id"], "contract_id": prop["contract_id"], "group_id": prop["group_id"]}


# ---------- timeline ----------

# Activation statuses (PAPI). A superseded Activation normally keeps ACTIVE with updateDate = when it went live.
# PAPI may also report it INACTIVE (or DEACTIVATED), and then updateDate can be the later supersession time:
# the version was live, but its go-live time is only known to lie between submitDate and updateDate.
COMPLETED = {"ACTIVE", "INACTIVE", "DEACTIVATED"}
FAILED = {"FAILED", "ABORTED", "CANCELLED", "CANCELED"}
IN_PROGRESS = {"NEW", "PENDING", "ZONE_1", "ZONE_2", "ZONE_3", "PENDING_DEACTIVATION", "PENDING_CANCELLATION"}


def outcome(a):
    s = (a.get("status") or "").upper()
    return ("completed" if s in COMPLETED else "failed" if s in FAILED
            else "in_progress" if s in IN_PROGRESS else "unknown")


def prepare(acts):
    """Order Activations by submission, the order PAPI applies them in, and give each an effective time."""
    for a in acts:
        a["_sub"] = ts(a.get("submitDate")) or ts(a.get("updateDate")) or 0
        a["_upd"] = ts(a.get("updateDate")) or a["_sub"]
        a["_out"] = outcome(a)
        exact = a["_out"] == "completed" and (a.get("status") or "").upper() == "ACTIVE"
        a["_uncertain"] = a["_out"] == "completed" and not exact
        a["_t"] = a["_upd"] if exact else a["_sub"]
    acts.sort(key=lambda a: (a["_sub"], a["_upd"]))
    return acts


def live_at(acts, network, epoch):
    """Version live on a Network at a time: the last completed Activation (or deactivation) before it."""
    live = None
    for a in acts:
        if a["network"] != network or a["_out"] != "completed" or a["_t"] > epoch:
            continue
        live = a["propertyVersion"] if a.get("activationType") == "ACTIVATE" else None
    return live


def coverage(prop):
    note = ("The Property was found from the Hostname's current assignment. If the Hostname moved to this "
            "Property during the window, the earlier Property's Activations aren't included.")
    if prop.get("staging_property"):
        note += " Staging is served by a different Property, which this record doesn't investigate."
    return {"property_lookup": "current", "networks_from_this_property": prop.get("active_on"), "note": note}


def timeline(prop, end, days):
    start = end - int(days * 86400)
    P = ids(prop)
    acts = prepare((call("prpmgr_list_prop_activations", P).get("activations") or {}).get("items") or [])
    vers = (call("prpmgr_list_prop_versions", P).get("versions") or {}).get("items") or []
    vmap = {v["propertyVersion"]: v for v in vers}

    def author(v):
        x = vmap.get(v) or {}
        return {"version_author": x.get("updatedByUser"), "version_saved": x.get("updatedDate"),
                "version_note": x.get("note") or None}

    events, pairs, reasons = [], [], []
    prev = {"PRODUCTION": live_at(acts, "PRODUCTION", start), "STAGING": live_at(acts, "STAGING", start)}
    served = [prev["PRODUCTION"]]
    for a in acts:
        net = a["network"]
        if a["_out"] in ("in_progress", "unknown") and a["_sub"] <= end:
            reasons.append(f"{net.lower()} v{a['propertyVersion']} status {a.get('status')} (submitted "
                           f"{a.get('submitDate')}): it may have been partly or fully live")
        if a["_uncertain"] and a["_sub"] <= end and a["_upd"] > start and (start < a["_sub"] or end < a["_upd"]):
            reasons.append(f"{net.lower()} v{a['propertyVersion']} status {a.get('status')}: went live between "
                           f"{a.get('submitDate')} and {a.get('updateDate')}")
        if not (start < a["_t"] <= end):
            continue
        e = {"time": a.get("updateDate") if not a["_uncertain"] else None, "submitted": a.get("submitDate"),
             "network": net.lower(), "type": a.get("activationType"), "status": a.get("status"),
             "outcome": a["_out"], "version": a["propertyVersion"], "replaced_version": prev[net],
             "activation_note": a.get("note") or None, "notify_emails": a.get("notifyEmails") or []}
        if a["_uncertain"]:
            e["time_uncertain"] = True
            e["effective_between"] = [a.get("submitDate"), a.get("updateDate")]
        e.update(author(a["propertyVersion"]))
        events.append(e)
        if a["_out"] != "completed":
            continue  # failed, pending or unknown: the version recorded as live doesn't change
        new = a["propertyVersion"] if a.get("activationType") == "ACTIVATE" else None
        if new is not None and prev[net] is not None and prev[net] != new:
            pairs.append({"network": net.lower(), "from": prev[net], "to": new,
                          "activated_at": e["time"], "effective_between": e.get("effective_between")})
        if net == "PRODUCTION" and new != prev[net]:
            served.append(new)
        prev[net] = new

    saved = [{"version": v["propertyVersion"], "author": v.get("updatedByUser"), "saved": v.get("updatedDate"),
              "note": v.get("note") or None, "production_status": v.get("productionStatus"),
              "staging_status": v.get("stagingStatus")}
             for v in vers if start < (ts(v.get("updatedDate")) or 0) <= end]
    saved.sort(key=lambda x: x["version"])

    events.reverse()  # newest first
    return {
        "status": "OK",
        "property": prop,
        "window": {"start": iso(start), "end": iso(end), "days": days},
        "live_at_window_start": {"production": live_at(acts, "PRODUCTION", start),
                                 "staging": live_at(acts, "STAGING", start)},
        "live_at_window_end": {"production": live_at(acts, "PRODUCTION", end),
                               "staging": live_at(acts, "STAGING", end)},
        "production_changed_in_window": len(served) > 1,
        "production_versions_served_in_window": served,
        "history_uncertain": bool(reasons),
        "uncertainty_reasons": reasons,
        "activations_in_window": len(events),
        "timeline_truncated": len(events) > MAX_TIMELINE,
        "timeline": events[:MAX_TIMELINE],
        "versions_saved_in_window": saved,
        "diff_pairs": pairs[::-1],  # newest first
        "history_totals": {"versions": len(vers), "activations": len(acts)},
        "coverage": coverage(prop),
    }


# ---------- diff ----------

# Secrets also hide in values whose option name looks harmless: an Authorization header's credential sits in
# headerValue/newHeaderValue, next to customHeaderName. So a value is judged with its sibling fields.
SENSITIVE_NAME = re.compile(r"(?i)(authori[sz]ation|cookie|api[-_]?key|token|secret|passw|signature|credential|"
                            r"session|bearer|auth)")
NAME_KEY = re.compile(r"(?i)(header|cookie|param\w*|variable)name$")   # customHeaderName, cookieName, variableName...
VALUE_KEY = re.compile(r"(?i)(value|regexheader)")                     # headerValue, newHeaderValue, values, variableValue...
CREDENTIAL_VALUE = re.compile(r"(?i)^\s*(bearer|basic|digest|negotiate|aws4-hmac-sha256)\s+\S+|^eyJ[\w-]+\.[\w-]+\.")
SENSITIVE_VARS = set()  # variables marked sensitive in either version; set per diff
# Advanced metadata runs as written on the edge and can embed anything, so its content is never shown, only
# that it changed and its length: the `advanced` behavior's and `matchAdvanced` criterion's xml, and a rule's
# advancedOverride.
EXECUTABLE_KEY = {"xml", "advancedOverride"}
# Rule fields this script compares on their own. Any other field is compared generically: the known ones
# below, and anything else as unrecognized (a newer rule format), so no change is silently dropped.
HANDLED_RULE_FIELDS = {"name", "children", "behaviors", "criteria", "criteriaMustSatisfy", "comments", "options",
                       "variables"}
KNOWN_RULE_FIELDS = {"uuid", "templateUuid", "templateLink", "criteriaLocked", "customOverride", "advancedOverride"}


def secret_keys(opts):
    """Option keys of one behavior or criterion whose values must never be shown."""
    keys = {k for k in opts if SECRET_KEY.search(k)}
    names = [v for k, v in opts.items() if isinstance(v, str) and NAME_KEY.search(k)]
    if any(SENSITIVE_NAME.search(n) or n in SENSITIVE_VARS for n in names):
        keys |= {k for k in opts if VALUE_KEY.search(k)}
    return keys


def redact(key, val):
    return "<redacted>" if isinstance(key, str) and SECRET_KEY.search(key) else val


def clip(v):
    if isinstance(v, str) and len(v) > MAX_STR:
        return v[:MAX_STR] + f"…<cut, {len(v)} chars total>"
    return v


def hidden(v):
    return f"<advanced metadata hidden: {len(v) if isinstance(v, str) else len(json.dumps(v))} chars>"


def has_executable(obj):
    if isinstance(obj, dict):
        return any(k in EXECUTABLE_KEY or has_executable(v) for k, v in obj.items())
    if isinstance(obj, list):
        return any(has_executable(x) for x in obj)
    return False


def clean(obj, key=None, secret=()):
    """Redact secret options (by name, by sibling context, or by credential-shaped value), clip long strings."""
    if key in EXECUTABLE_KEY and obj is not None:
        return hidden(obj)
    if isinstance(obj, dict):
        return {k: "<redacted>" if k in secret else clean(redact(k, v), k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [clean(x, key) for x in obj]
    if isinstance(obj, str) and CREDENTIAL_VALUE.search(obj):
        return "<redacted>"
    return clip(obj)


EMBEDDED_CREDENTIAL = re.compile(r"(?i)\b(bearer|basic|digest|negotiate)\s+[\w\-.~+/=]{8,}|\beyJ[\w-]+\.[\w-]+\.[\w-]*")


def comment(text):
    """Free text written by people: credentials pasted mid-sentence are replaced, the rest is kept."""
    if not isinstance(text, str):
        return text
    return clip(EMBEDDED_CREDENTIAL.sub("<redacted>", text))


def clean_options(opts):
    opts = opts or {}
    return clean(opts, secret=secret_keys(opts))


def flatten(rule, path, out, order):
    out[path] = rule
    names, seen = [], {}
    for c in rule.get("children") or []:
        n = c.get("name", "?")
        seen[n] = seen.get(n, 0) + 1
        label = n if seen[n] == 1 else f"{n}[{seen[n]}]"
        names.append(label)
        flatten(c, f"{path} > {label}", out, order)
    order[path] = names
    return out


def occurrences(items):
    """Key a list of behaviors/criteria by name plus occurrence, e.g. 'caching', 'caching[2]'."""
    seen, out = {}, {}
    for it in items or []:
        n = it.get("name", "?")
        seen[n] = seen.get(n, 0) + 1
        out[n if seen[n] == 1 else f"{n}[{seen[n]}]"] = it
    return out


def option_changes(a, b):
    out = {}
    secret = secret_keys(a) | secret_keys(b)
    for k in sorted(set(a) | set(b)):
        x, y = a.get(k, "<absent>"), b.get(k, "<absent>")
        if x == y:
            continue
        if k in secret or SECRET_KEY.search(k):
            out[k] = "<redacted: value changed>"
        elif k in EXECUTABLE_KEY:
            out[k] = {"from": clean(x, k) if x != "<absent>" else x, "to": clean(y, k) if y != "<absent>" else y}
        elif isinstance(x, list) and isinstance(y, list):
            out[k] = list_option_change(x, y, k)
        else:
            out[k] = {"from": clean(x, k), "to": clean(y, k)}
    return out


def list_option_change(x, y, k):
    """Before and after of a list option, plus what was added or removed counting duplicates, and whether only
    the order changed (order can matter, e.g. for matching or header operations)."""
    def counts(items):
        c = {}
        for i in items:
            j = json.dumps(i, sort_keys=True, default=str)
            c[j] = c.get(j, 0) + 1
        return c
    cx, cy = counts(x), counts(y)
    added = [json.loads(j) for j in cy for _ in range(cy[j] - cx.get(j, 0))]
    removed = [json.loads(j) for j in cx for _ in range(cx[j] - cy.get(j, 0))]
    out = {"from": clean(x[:MAX_LIST], k), "to": clean(y[:MAX_LIST], k),
           "added": clean(added[:MAX_LIST], k), "removed": clean(removed[:MAX_LIST], k),
           "same_items_reordered": not added and not removed}
    if max(len(x), len(y), len(added), len(removed)) > MAX_LIST:
        out["list_clipped"] = {"from_items": len(x), "to_items": len(y), "added": len(added),
                               "removed": len(removed), "shown_per_list": MAX_LIST}
    return out


def field_changes(a, b, skip):
    """Fields other than `skip` that differ between two dicts, cleaned."""
    out = {}
    for k in sorted(set(a) | set(b)):
        if k in skip or a.get(k) == b.get(k):
            continue
        out[k] = {"from": clean(a.get(k), k), "to": clean(b.get(k), k)}
    return out


def list_changes(kind, old, new):
    o, n = occurrences(old), occurrences(new)
    ch = []
    for k in n:
        if k not in o:
            ch.append(mark({"change": f"{kind}_added", kind: k, "options": clean_options(n[k].get("options"))},
                           n[k]))
        elif o[k] != n[k]:
            ao, bo = o[k].get("options") or {}, n[k].get("options") or {}
            c = {"change": f"{kind}_changed", kind: k}
            if ao != bo:
                c["options"] = option_changes(ao, bo)
            fields = field_changes(o[k], n[k], {"name", "options"})
            if fields:
                c["fields"] = fields
            changed = [x for x in set(ao) | set(bo) if ao.get(x) != bo.get(x)] + list(fields)
            ch.append(mark(c, {x: 1 for x in changed}))
    for k in o:
        if k not in n:
            ch.append(mark({"change": f"{kind}_removed", kind: k, "options": clean_options(o[k].get("options"))},
                           o[k]))
    common_o = [k for k in o if k in n]
    common_n = [k for k in n if k in o]
    if common_o != common_n:
        ch.append({"change": f"{kind}_order_changed", "from": common_o, "to": common_n})
    return ch


def mark(change, source):
    """Flag a change that touches advanced metadata (whose content is hidden)."""
    if has_executable(source):
        change["executable"] = True
    return change


def rule_summary(r):
    return {"other_fields": field_changes({}, r, HANDLED_RULE_FIELDS) or None,
            "criteria_must_satisfy": r.get("criteriaMustSatisfy"),
            "criteria": [{"name": c.get("name"), "options": clean_options(c.get("options"))} for c in r.get("criteria") or []],
            "behaviors": [{"name": b.get("name"), "options": clean_options(b.get("options"))} for b in r.get("behaviors") or []],
            "children": [c.get("name") for c in r.get("children") or []],
            "comments": comment(r.get("comments") or None)}


def strip_children(r):
    return {k: v for k, v in r.items() if k != "children"}


def subtrees(kind, paths, flat):
    """One entry per added or removed subtree, at its top rule. The rules under it are listed by path with
    their behavior and criterion names only, so one deleted branch doesn't read as many changes."""
    pset = set(paths)
    out = []
    for p in paths:
        if p.rsplit(" > ", 1)[0] in pset:
            continue  # under a rule that is itself added or removed
        under = [q for q in paths if q.startswith(p + " > ")]
        e = {"change": kind, "path": p, "rule": rule_summary(flat[p])}
        if under:
            e["descendant_count"] = len(under)
            e["descendants"] = [{"path": q,
                                 "behaviors": [b.get("name") for b in flat[q].get("behaviors") or []],
                                 "criteria": [c.get("name") for c in flat[q].get("criteria") or []]}
                                for q in under[:MAX_PATHS]]
            if len(under) > MAX_PATHS:
                e["descendants_truncated"] = True
        out.append(mark(e, [strip_children(flat[q]) for q in [p] + under]))
    return out


def compact(c):
    """Cut an added or removed rule's summary to names, so it doesn't crowd edits out of the size budget."""
    r = c.get("rule")
    if not r:
        return c
    return dict(c, rule={"behaviors": [b["name"] for b in r["behaviors"]],
                         "criteria": [x["name"] for x in r["criteria"]], "children": r["children"]},
                rule_compacted=True)


def diff_trees(old, new):
    SENSITIVE_VARS.clear()
    SENSITIVE_VARS.update(v.get("name") for t in (old, new) for v in t.get("variables") or [] if v.get("sensitive"))
    fo, oo = {}, {}
    fn, on = {}, {}
    flatten(old, "default", fo, oo)
    flatten(new, "default", fn, on)
    changes = []
    removed = [p for p in fo if p not in fn]
    added = [p for p in fn if p not in fo]
    # A rule that disappears in one place and appears with identical content elsewhere was moved.
    moved = []
    for p in list(removed):
        for q in list(added):
            if strip_children(fo[p]) == strip_children(fn[q]):
                moved.append({"change": "rule_moved", "from_path": p, "to_path": q})
                removed.remove(p)
                added.remove(q)
                break
    changes += moved
    changes += subtrees("rule_added", added, fn)
    changes += subtrees("rule_removed", removed, fo)
    unrecognized = set()
    for p in fn:
        if p not in fo:
            continue
        a, b = fo[p], fn[p]
        for c in list_changes("behavior", a.get("behaviors"), b.get("behaviors")):
            changes.append(dict(c, path=p))
        for c in list_changes("criterion", a.get("criteria"), b.get("criteria")):
            changes.append(dict(c, path=p))
        if a.get("criteriaMustSatisfy") != b.get("criteriaMustSatisfy"):
            changes.append({"change": "criteria_must_satisfy_changed", "path": p,
                            "from": a.get("criteriaMustSatisfy"), "to": b.get("criteriaMustSatisfy")})
        if a.get("comments") != b.get("comments"):
            changes.append({"change": "comments_changed", "path": p,
                            "from": comment(a.get("comments")), "to": comment(b.get("comments"))})
        if (a.get("options") or {}) != (b.get("options") or {}):
            changes.append({"change": "rule_options_changed", "path": p,
                            "options": option_changes(a.get("options") or {}, b.get("options") or {})})
        for f, v in field_changes(a, b, HANDLED_RULE_FIELDS).items():
            c = dict({"change": "rule_field_changed", "path": p, "field": f}, **v)
            if f not in KNOWN_RULE_FIELDS:
                c["recognized"] = False
                unrecognized.add(f)
            changes.append(mark(c, {f: 1}))
        ko = [x for x in oo.get(p, []) if x in on.get(p, [])]
        kn = [x for x in on.get(p, []) if x in oo.get(p, [])]
        if ko != kn:
            changes.append({"change": "child_rules_reordered", "path": p, "from": ko, "to": kn})
    # Property variables live on the default rule.
    vo = {v.get("name"): v for v in old.get("variables") or []}
    vn = {v.get("name"): v for v in new.get("variables") or []}
    for k in sorted(set(vo) | set(vn)):
        x, y = vo.get(k), vn.get(k)
        if x == y:
            continue
        # A variable not flagged sensitive can still hold a credential: judge it by its name too.
        sens = (x or {}).get("sensitive") or (y or {}).get("sensitive") or SENSITIVE_NAME.search(k or "")
        show = (lambda v: None if v is None else
                (clean({**v, "value": "<redacted>"}) if sens else clean(v)))
        changes.append({"change": "variable_" + ("added" if x is None else "removed" if y is None else "changed"),
                        "variable": k, "from": show(x), "to": show(y)})
    # Sibling rules with the same name are matched by position, so a swap between them reads as edits.
    dups = sorted({p.rsplit("[", 1)[0] for p in list(fo) + list(fn) if p.endswith("]") and "[" in p.rsplit(" > ", 1)[-1]})
    return changes, len(fo), len(fn), dups, sorted(unrecognized)


def rules(prop, v):
    return call("prpmgr_get_prop_rules", dict(ids(prop), property_version=int(v)), version=int(v))


def group(changes):
    """Collapse identical changes made at several paths into one entry.

    A rule-format cleanup or a bulk edit repeats the same change on dozens of
    rules; listing each one buries the edits that matter. Order of first
    appearance is kept.
    """
    groups = {}
    for c in changes:
        p = c.get("path")
        key = json.dumps({k: v for k, v in c.items() if k != "path"}, sort_keys=True, default=str)
        if p is None or key not in groups:
            groups[key if p is not None else id(c)] = dict(c, _paths=[p] if p is not None else None)
        else:
            groups[key]["_paths"].append(p)
    out = []
    for g in groups.values():
        paths = g.pop("_paths")
        if paths and len(paths) > 1:
            g.pop("path", None)
            g["path_count"] = len(paths)
            g["paths"] = paths[:MAX_PATHS]
            if len(paths) > MAX_PATHS:
                g["paths_truncated"] = True
        out.append(g)
    return out


def diff(prop, pair):
    f, t = int(pair[0]), int(pair[1])
    ro, rn = rules(prop, f), rules(prop, t)
    changes, n_old, n_new, dups, unrecognized = diff_trees(ro["rules"], rn["rules"])
    counts = {}
    for c in changes:
        counts[c["change"]] = counts.get(c["change"], 0) + 1
    grouped = group(changes)
    # Over budget: shorten rule summaries before dropping anything, so every edit stays listed.
    compacted = sum(len(json.dumps(c)) for c in grouped) > MAX_BYTES
    if compacted:
        grouped = [compact(c) for c in grouped]
    kept, size = [], 0
    for c in grouped:
        size += len(json.dumps(c))
        if size <= MAX_BYTES:
            kept.append(c)
    return {"status": "OK", "property": prop, "from_version": f, "to_version": t,
            "rule_format": {"from": ro.get("ruleFormat"), "to": rn.get("ruleFormat")},
            "rule_nodes": {"from": n_old, "to": n_new},
            "change_count": len(changes), "change_counts": counts,
            "grouped_entries": len(grouped),
            "duplicate_name_rules": dups,
            "unrecognized_fields_changed": unrecognized,
            "executable_changes": sum(1 for c in changes if c.get("executable")),
            "rules_compacted": compacted,
            "changes_truncated": len(kept) < len(grouped),
            "changes": kept,
            "checked_at": iso(int(time.time()))}


# ---------- main ----------

if HOSTNAME.startswith("<"):
    result = {"status": "NO_HOSTNAME", "error": "HOSTNAME was not set. Ask the user for one."}
else:
    prop, err = find_property(HOSTNAME)
    try:
        if err:
            result = err
        elif DIFF is None:
            result = timeline(prop, to_epoch(WINDOW_END), float(WINDOW_DAYS))
        else:
            result = diff(prop, DIFF)
    except Rejected as ex:
        result = dict({"status": "REJECTED", "hostname": (prop or {}).get("hostname", HOSTNAME), "run": "timeline" if DIFF is None else "diff"},
                      **ex.args[0])
