"""Synthetic cases for skills/error-investigation/scripts/case_record.py.

A fake call_tool serves Edge Diagnostics and App & API Protector responses, and a
fake clock stands in for time.time/time.sleep so polling is tested without waiting.
Run from the repo root:

    python3 -m unittest tests/test_error_investigation.py -v
"""

import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "skills/error-investigation/scripts/case_record.py"
NOW = int(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp())
RID = f"18.4f2c1302.{NOW - 600}.1a2b3c4d"

WAF_RESULT = {
    "url": "https://www.example.com/api/login?x=1", "clientRequestMethod": "POST", "cpCode": 12345,
    "propertyName": "www.example.com", "httpResponseCode": 403, "date": "2026-12-02T11:50:00Z",
    "reasonForFailure": "ERR_ACCESS_DENIED. The request was blocked by a WAF rule.",
    "edgeServerIp": {"ip": "192.0.2.10", "ipLocation": "Madrid, ES"},
    "clientIp": {"ip": "198.51.100.7", "ipLocation": "Seville, ES"}, "userAgent": "curl/8.0",
    "wafDetails": "pol_1||654321", "wafDetailsUrl": "https://x/appsec/v1/configs/55/versions/9",
    "logLines": {"legend": {}, "logs": [{"logType": "r", "timeTaken": 2, "forwardIp": "-"}]},
}


class Clock:
    def __init__(self):
        self.t = float(NOW)

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeApi:
    """Edge Diagnostics: the translation finishes after `ready_after` status checks.
    App & API Protector: `aap` is "ok", "denied" (403) or "missing" (the tool doesn't exist)."""

    def __init__(self, result=None, ready_after=0, retry_after=3, aap="ok", prod=9, stg=9, status_ok=True):
        self.result = result if result is not None else WAF_RESULT
        self.ready_after, self.retry_after, self.aap = ready_after, retry_after, aap
        self.prod, self.stg, self.status_ok = prod, stg, status_ok
        self.checks, self.calls = 0, []

    def state(self):
        if self.checks < self.ready_after:
            return {"executionStatus": "IN_PROGRESS", "requestId": 77, "retryAfter": self.retry_after}
        return {"executionStatus": "SUCCESS", "requestId": 77, "result": self.result}

    def __call__(self, name, p):
        self.calls.append((name, p))
        if name == "ediag_translate_err_str":
            return {"success": True, "data": self.state()}
        if name == "ediag_check_translate_err_status":
            if not self.status_ok:
                return {"success": False, "error": {"status": 403, "title": "Forbidden"}}
            self.checks += 1
            return {"success": True, "data": self.state()}
        if name.startswith("aap_manage_"):
            assert p["operation"] == "get", p
            if self.aap == "missing":
                raise KeyError(f"unknown tool {name}")
            if self.aap == "denied":
                return {"success": False, "error": {"status": 403, "title": "Forbidden"}}
            if name == "aap_manage_configurations":
                return {"success": True, "data": {"name": "Main WAF", "productionVersion": self.prod,
                                                  "stagingVersion": self.stg}}
            if name == "aap_manage_security_policies":
                return {"success": True, "data": {"policyName": "Default policy"}}
            if name == "aap_manage_custom_rules":
                return {"success": True, "data": {"name": "Block console", "conditions": [
                    {"type": "pathMatch", "positiveMatch": True, "value": ["/api/*"]}]}}
        raise AssertionError(name)


def run(fake, reference=RID, request_id=None, network="production"):
    src = SCRIPT.read_text()
    for name, val in (("REFERENCE_ID", reference), ("REQUEST_ID", request_id), ("STATED_NETWORK", network)):
        src, n = re.subn(rf"^{name} = .*$", f"{name} = {val!r}", src, count=1, flags=re.M)
        assert n == 1, name
    clock = Clock()
    g = {"call_tool": fake}
    with mock.patch("time.time", clock.time), mock.patch("time.sleep", clock.sleep):
        exec(compile(src, str(SCRIPT), "exec"), g)
    return g["result"], clock.t - NOW


class Inputs(unittest.TestCase):

    def test_reference_id_forms_normalize_to_the_same_id(self):
        for raw in (f"Reference #{RID}", f"Reference&#32;&#35;{RID.replace('.', '&#46;')}",
                    f"https://errors.edgesuite.net/{RID.upper()}", f"errors.edgesuite.net/{RID}/"):
            r, _ = run(FakeApi(), reference=raw)
            self.assertEqual(r["reference"], RID, raw)
            self.assertEqual(r["status"], "SUCCESS", raw)

    def test_placeholder_and_expired(self):
        r, _ = run(FakeApi(), reference="<paste the Reference ID exactly as the user gave it>")
        self.assertEqual(r["status"], "NO_REFERENCE_ID")
        old = f"18.4f2c1302.{NOW - 49 * 3600}.1a2b3c4d"
        fake = FakeApi()
        r, _ = run(fake, reference=f"Reference #{old}")
        self.assertEqual(r["status"], "EXPIRED")
        self.assertEqual(fake.calls, [])


class Polling(unittest.TestCase):

    def test_run_one_never_sleeps_past_its_budget(self):
        r, elapsed = run(FakeApi(ready_after=99, retry_after=60))
        self.assertEqual(r["status"], "IN_PROGRESS")
        self.assertEqual(r["request_id"], 77)
        self.assertLessEqual(elapsed, 20)

    def test_run_two_waits_briefly_then_builds_the_record(self):
        fake = FakeApi(ready_after=2, retry_after=3)
        r, elapsed = run(fake, request_id=77)
        self.assertEqual(r["reference"], RID)
        self.assertIn("edge_logs", r)
        self.assertLessEqual(elapsed, 8)

    def test_run_two_still_in_progress_returns_its_status(self):
        r, elapsed = run(FakeApi(ready_after=99, retry_after=3), request_id=77)
        self.assertEqual(r["status"], "IN_PROGRESS")
        self.assertEqual(r["request_id"], 77)
        self.assertLessEqual(elapsed, 8)

    def test_refused_status_check_is_rejected_not_a_crash(self):
        r, _ = run(FakeApi(status_ok=False), request_id=77)
        self.assertEqual(r["status"], "REJECTED")
        self.assertEqual(r["error"]["status"], 403)

    def test_no_logs_is_an_outcome_not_a_record(self):
        res = {"noLogsErrorType": "not.found.logs.rotated", "noLogsErrorTitle": "Logs not available yet"}
        r, _ = run(FakeApi(result=res), request_id=77)
        self.assertEqual(r["status"], "NO_LOGS")
        self.assertNotIn("edge_logs", r)


class CaseRecord(unittest.TestCase):

    def test_waf_block_record(self):
        r, _ = run(FakeApi(prod=9, stg=10), request_id=77)
        self.assertEqual(r["hostname"], "www.example.com")
        self.assertEqual(r["path"], "/api/login")
        self.assertEqual(r["failure_code"], "ERR_ACCESS_DENIED")
        self.assertEqual(r["client_ip"], "198.51.100.7")
        w = r["waf"]
        self.assertEqual((w["security_config_name"], w["policy_name"], w["rule_name"]),
                         ("Main WAF", "Default policy", "Block console"))
        self.assertIsNone(w["lookup_error"])
        self.assertTrue(w["network_check"]["consistent"])

    def test_waf_details_formats_parse_to_clean_ids(self):
        # 'pol|rule|' is the live format (Edge Diagnostics, 2026-12-09); 'pol||rule' must keep working.
        for details in ("p5e1_144783|3990001|", "p5e1_144783||3990001", "p5e1_144783|3990001"):
            fake = FakeApi(result=dict(WAF_RESULT, wafDetails=details))
            r, _ = run(fake, request_id=77)
            w = r["waf"]
            self.assertEqual((w["policy_id"], w["rule_id"]), ("p5e1_144783", 3990001), details)
            sent = {name: p for name, p in fake.calls if name.startswith("aap_manage_")}
            self.assertEqual(sent["aap_manage_security_policies"]["policy_id"], "p5e1_144783", details)
            self.assertEqual(sent["aap_manage_custom_rules"]["rule_id"], 3990001, details)
            self.assertIsNone(w["lookup_error"], details)

    def test_waf_details_with_policy_only_has_no_rule(self):
        r, _ = run(FakeApi(result=dict(WAF_RESULT, wafDetails="pol_1||")), request_id=77)
        self.assertEqual((r["waf"]["policy_id"], r["waf"]["rule_id"]), ("pol_1", None))

    def test_request_that_ran_on_staging_is_flagged(self):
        r, _ = run(FakeApi(prod=8, stg=9), request_id=77)
        self.assertIs(r["waf"]["network_check"]["consistent"], False)
        self.assertIn("staging", r["waf"]["network_check"]["basis"])

    def test_without_aap_access_the_network_is_unknown_not_misread(self):
        for aap in ("denied", "missing"):
            r, _ = run(FakeApi(aap=aap), request_id=77)
            w = r["waf"]
            self.assertEqual(w["policy_id"], "pol_1", aap)          # IDs still parsed from wafDetails
            self.assertEqual(w["rule_id"], 654321, aap)
            self.assertIsNone(w["policy_name"], aap)
            self.assertEqual(w["lookup_error"]["tool"], "aap_manage_configurations", aap)
            self.assertIsNone(w["network_check"]["consistent"], aap)
            self.assertIn("lookup failed", w["network_check"]["basis"], aap)
            self.assertNotIn("activation", w["network_check"]["basis"], aap)


if __name__ == "__main__":
    unittest.main()
