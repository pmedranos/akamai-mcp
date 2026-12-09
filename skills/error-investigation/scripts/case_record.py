# Builds Akamai Error Investigation case records from Reference IDs.
#
# Runs inside the Akamai MCP Server's `execute` sandbox, which provides
# call_tool(name, params). Two runs per Reference ID, because translating
# with forward logs plus the WAF lookups doesn't fit one run's time limit:
#   Run 1: set REFERENCE_ID (and STATED_NETWORK), leave REQUEST_ID = None -> returns status + request_id
#   Run 2: also set REQUEST_ID to run 1's request_id                       -> returns the case record
#
# When `execute` isn't available (tools are exposed directly), this file
# is the spec: make the same tool calls and apply the same field mapping.

# ==================== EDIT ONLY THESE THREE LINES ====================
REFERENCE_ID = "<paste the Reference ID exactly as the user gave it>"
REQUEST_ID = None  # Run 1: None. Run 2: the request_id number from run 1.
STATED_NETWORK = "production"  # "staging" only if the user wrote "staging" with the ID.
# ============== DO NOT CHANGE ANYTHING BELOW THIS LINE ===============

import html, re, time
from urllib.parse import urlsplit

MAX_AGE_S = 48 * 3600  # Edge Diagnostics translates Reference IDs for 48 h only
NETWORK = "staging" if str(STATED_NETWORK).strip().lower() == "staging" else "production"


def normalize(raw):
    """'Reference #18.x.y.z', an HTML-encoded copy of it, or the error page's errors.edgesuite.net link -> '18.x.y.z'."""
    s = html.unescape(raw).strip()
    s = re.sub(r"(?i)^(https?://)?errors\.edgesuite\.net/", "", s).rstrip("/")
    s = re.sub(r"(?i)^reference\s*", "", s).lstrip("#").strip()
    return s.lower()


class Rejected(Exception):
    """An Edge Diagnostics call the API refused: reported as status REJECTED with the API's error."""


def check_status(request_id):
    r = call_tool("ediag_check_translate_err_status", {"request_id": request_id})
    if not r.get("success"):
        raise Rejected(r.get("error") or r.get("message"))
    return r.get("data") or {}


def poll(d, request_id, budget_s):
    """Wait for the translation while it is IN_PROGRESS, never past budget_s: a run must end inside execute's
    time limit, so a long retryAfter is cut short rather than slept in full."""
    t0 = time.time()
    while d.get("executionStatus") == "IN_PROGRESS":
        left = budget_s - (time.time() - t0)
        if left <= 0:
            break
        time.sleep(min(max(d.get("retryAfter") or 3, 3), left))
        d = check_status(request_id)
    return d


def aap_get(tool, params):
    """Read-only App & API Protector lookup: (data, None), or (None, error) when the call is refused or the tool
    isn't there. That access is optional, so a failure is recorded, never a crash."""
    try:
        r = call_tool(tool, dict(params, operation="get"))
    except Exception as ex:  # e.g. the tool doesn't exist on this server
        return None, str(ex)[:300]
    if not r.get("success"):
        return None, r.get("error") or r.get("message")
    return r.get("data") or {}, None


def age_seconds(rid):
    parts = rid.split(".")
    if len(parts) == 4 and parts[2].isdigit():
        return int(time.time()) - int(parts[2])
    return None  # Global Request Number or unknown shape: let the API decide


def decode_status(line, legend):
    """Expand objectStatus letter codes using the translation's legend."""
    lt = line.get("logType")
    out = {}
    for field in ("objectStatus", "objectStatus2", "objectStatus3"):
        codes = line.get(field)
        key = f"{lt}{field[0].upper()}{field[1:]}"
        table = legend.get(key) or {}
        if codes and codes != "-" and table:
            out[field] = {c: table.get(c, "?") for c in codes}
    return out


def edge_logs(res):
    ll = res.get("logLines") or {}
    legend = ll.get("legend") or {}
    out = []
    for line in ll.get("logs") or []:
        kept = {k: v for k, v in line.items()
                if v not in (None, "-", "") and not (k == "customField" and set(v.replace("%20", "")) <= {"-"})}
        decoded = decode_status(line, legend)
        if decoded:
            kept["object_status_decoded"] = decoded
        out.append(kept)
    return out


def compare(a, b):
    if a is None or b is None:
        return None
    return "same" if a == b else ("greater" if a > b else "lower")


def network_check(stated, ver, prod, stg):
    """Check the network the user stated against the WAF version that fired.

    The translation has no network field. The skill assumes production unless the
    user says staging; this only flags when the evidence contradicts that. Versions
    are the ones active at check time, not at request time.
    """
    out = {"stated_network": stated,
           "staging_vs_production": compare(stg, prod) if stated == "staging" else None,
           "consistent": None, "basis": None}
    if ver is None or (ver != prod and ver != stg):
        out["basis"] = (f"version {ver} that fired is active on neither network now; "
                        "an activation may have happened since the request")
    elif prod == stg:
        out["basis"] = (f"production and staging both run {prod}, so the version can't show "
                        "the network; the WAF result is the same on either")
    else:
        fired_on = "production" if ver == prod else "staging"
        out["consistent"] = fired_on == stated
        if out["consistent"]:
            out["basis"] = f"version {ver} that fired is the {stated} version"
        else:
            out["basis"] = (f"version {ver} that fired is the {fired_on} version, not the {stated} "
                            f"version ({stg if stated == 'staging' else prod}); the request likely "
                            f"ran on {fired_on}")
    return out


def parse_waf_details(details):
    """wafDetails is pipe-separated with empty fields, policy first: 'pol|rule|' (seen in live translations)
    or 'pol||rule'. The policy is the first field, the rule the first non-empty field after it."""
    fields = [f.strip() for f in (details or "").split("|")]
    policy_id = fields[0] if fields else ""
    rule_id = next((f for f in fields[1:] if f), "")
    return policy_id, rule_id


def waf_block(res):
    policy_id, rule_id = parse_waf_details(res["wafDetails"])
    cm = re.search(r"configs/(\d+)/versions/(\d+)", res.get("wafDetailsUrl") or "")
    w = {"security_config_id": int(cm.group(1)) if cm else None,
         "security_config_name": None,
         "security_config_version": int(cm.group(2)) if cm else None,
         "security_config_production_version": None,
         "security_config_staging_version": None,
         "network_check": None,
         "policy_id": policy_id or None, "policy_name": None,
         "rule_id": int(rule_id) if rule_id.isdigit() else (rule_id or None),
         "rule_name": None, "rule_conditions": None, "lookup_error": None}
    if not cm:
        return w
    cid, ver = w["security_config_id"], w["security_config_version"]
    # Read-only: every aap_manage_* call goes through aap_get, which forces operation "get".
    cd, err = aap_get("aap_manage_configurations", {"config_id": cid})
    if err is not None:
        # Without the configuration, the versions on each network are unknown: say so, don't guess.
        w["lookup_error"] = {"tool": "aap_manage_configurations", "error": err}
        w["network_check"] = {"stated_network": NETWORK, "staging_vs_production": None, "consistent": None,
                              "basis": "the Security Configuration lookup failed, so the versions active on "
                                       "each network are unknown"}
        return w
    w["security_config_name"] = cd.get("name")
    w["security_config_production_version"] = cd.get("productionVersion")
    w["security_config_staging_version"] = cd.get("stagingVersion")
    w["network_check"] = network_check(NETWORK, ver, w["security_config_production_version"],
                                       w["security_config_staging_version"])
    if policy_id:
        pd, err = aap_get("aap_manage_security_policies", {"config_id": cid, "version_number": ver,
                                                           "policy_id": policy_id})
        if err is not None:
            w["lookup_error"] = {"tool": "aap_manage_security_policies", "error": err}
        w["policy_name"] = (pd or {}).get("policyName")
    if isinstance(w["rule_id"], int):
        d, err = aap_get("aap_manage_custom_rules", {"config_id": cid, "rule_id": w["rule_id"]})
        if err is None:  # not a custom rule (e.g. managed attack rule) -> name stays null
            w["rule_name"] = d.get("name")
            w["rule_conditions"] = [{"type": x.get("type"), "positive_match": x.get("positiveMatch"),
                                     "values": x.get("value")} for x in d.get("conditions") or []]
    return w


def case_record(rid, res):
    u = urlsplit(res.get("url") or "")
    logs = (res.get("logLines") or {}).get("logs") or []
    fwd = next((l for l in logs if l.get("forwardIp") not in (None, "-")), {})
    m = re.match(r"^(\S+?)\.\s+(.*)$", res.get("reasonForFailure") or "")
    ip = lambda k: (res.get(k) or {}).get("ip")
    rec = {
        "reference": rid,
        "stated_network": NETWORK,
        "hostname": u.hostname,
        "path": u.path or "/",
        "query": u.query,
        "method": res.get("clientRequestMethod"),
        "cpcode": res.get("cpCode"),
        "property_name": res.get("propertyName"),
        "origin_hostname": fwd.get("forwardHostname") or res.get("cacheKeyHostname"),
        "origin_ip": fwd.get("forwardIp"),
        "http_status": res.get("httpResponseCode"),
        "failure_code": m.group(1) if m else (logs[0].get("error") if logs else None),
        "failure_reason": m.group(2) if m else res.get("reasonForFailure"),
        "request_time": res.get("date"),
        "edge_server_ip": ip("edgeServerIp"),
        "edge_server_location": (res.get("edgeServerIp") or {}).get("ipLocation"),
        "client_ip": ip("clientIp"),
        "client_location": (res.get("clientIp") or {}).get("ipLocation"),
        "user_agent": res.get("userAgent"),
        "waf": waf_block(res) if res.get("wafDetails") else None,
        "edge_logs": edge_logs(res),
    }
    return rec


POLL_BUDGET_S = 20      # run 1: keep well inside the execute time limit
RUN2_POLL_BUDGET_S = 8  # run 2 also makes the WAF lookups, so it waits less


def start_and_poll(raw):
    """Run 1: normalize, age-check, start the translation, poll briefly."""
    rid = normalize(raw)
    age = age_seconds(rid)
    if age is not None and age > MAX_AGE_S:
        return {"reference": rid, "status": "EXPIRED", "age_hours": round(age / 3600, 1)}
    s = call_tool("ediag_translate_err_str", {"error_code": rid, "trace_forward_logs": True})
    if not s.get("success"):
        return {"reference": rid, "status": "REJECTED", "error": s.get("error")}
    d = s.get("data") or {}
    request_id = d.get("requestId")
    d = poll(d, request_id, POLL_BUDGET_S)
    out = {"reference": rid, "status": d.get("executionStatus"), "request_id": request_id}
    if out["status"] not in ("SUCCESS", "IN_PROGRESS"):
        out["error"] = d.get("errorResponse")
    return out


def build(rid, request_id):
    """Run 2: fetch the finished translation and build the case record."""
    d = poll(check_status(request_id), request_id, RUN2_POLL_BUDGET_S)
    if d.get("executionStatus") != "SUCCESS":
        return {"reference": rid, "status": d.get("executionStatus"), "request_id": request_id,
                "error": d.get("errorResponse")}
    res = d.get("result") or {}
    if res.get("noLogsErrorType"):
        # SUCCESS, but no log lines were found (e.g. "not.found.logs.rotated"). Building a
        # record here would give Akatec a record with every field null, so report the outcome.
        return {"reference": rid, "status": "NO_LOGS", "request_id": request_id,
                "error": {"type": res.get("noLogsErrorType"), "title": res.get("noLogsErrorTitle")}}
    rec = case_record(rid, res)
    rec["checked_at_epoch"] = int(time.time())
    return rec


if REFERENCE_ID.startswith("<"):
    result = {"status": "NO_REFERENCE_ID", "error": "REFERENCE_ID was not set. Ask the user for one."}
else:
    try:
        if REQUEST_ID is None:
            result = start_and_poll(REFERENCE_ID)
        else:
            result = build(normalize(REFERENCE_ID), int(REQUEST_ID))
    except Rejected as ex:
        result = {"reference": normalize(REFERENCE_ID), "status": "REJECTED", "request_id": REQUEST_ID,
                  "error": ex.args[0]}
