"""Synthetic cases for skills/change-history/scripts/change_record.py.

A fake call_tool serves PAPI responses (hostnames, activations, versions,
rule trees) shaped like the live Akamai MCP Server's. Run from the repo root:

    python3 -m unittest tests/test_change_history.py -v
"""

import copy
import json
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "skills/change-history/scripts/change_record.py"
NOW = int(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp())
PROP = {"propertyId": "prp_1", "propertyName": "www.example.com", "contractId": "ctr_1", "groupId": "grp_1",
        "latestVersion": 3}
SECRETS = ["Bearer abc.def.ghi", "s3cr3t-header-value", "rotated-s3cr3t", "PMUSER_SECRET_VALUE", "hunter2-key"]


def base_rules():
    return {"name": "default", "children": [], "criteria": [], "options": {}, "variables": [],
            "behaviors": [{"name": "origin", "options": {"hostname": "origin.example.com"}},
                          {"name": "caching", "options": {"behavior": "MAX_AGE", "ttl": "1d"}}]}


def header(action_name, value, new_value=None, behavior="modifyOutgoingRequestHeader"):
    o = {"action": "MODIFY", "standardModifyHeaderName": "OTHER", "customHeaderName": action_name,
         "newHeaderValue": value, "avoidDuplicateHeaders": False}
    if new_value is not None:
        o = {"action": "ADD", "standardAddHeaderName": "OTHER", "customHeaderName": action_name,
             "headerValue": value}
    return {"name": behavior, "options": o}


class FakePapi:
    def __init__(self, trees, activations=None, versions=None):
        self.trees, self.calls = trees, []
        self.activations = activations or []
        self.versions = versions or [{"propertyVersion": v, "updatedByUser": "someone", "updatedDate": "2026-11-01T00:00:00Z"}
                                     for v in trees]

    def __call__(self, name, p):
        self.calls.append((name, p))
        if name == "prpmgr_list_active_prop_hostnames":
            items = [dict(PROP, cnameFrom="www.example.com", productionCnameTo="www.example.com.edgekey.net")]
            return {"success": True, "data": {"accountId": "act_1", "hostnames": {"items": items}}}
        if name == "prpmgr_list_prop_activations":
            return {"success": True, "data": {"activations": {"items": copy.deepcopy(self.activations)}}}
        if name == "prpmgr_list_prop_versions":
            return {"success": True, "data": {"versions": {"items": copy.deepcopy(self.versions)}}}
        if name == "prpmgr_get_prop_rules":
            v = p["property_version"]
            return {"success": True, "data": {"ruleFormat": "v2025-01-01", "rules": copy.deepcopy(self.trees[v])}}
        raise AssertionError(name)


def run(fake, window_end="2026-12-02T00:00:00Z", days=7, diff=None):
    src = SCRIPT.read_text()
    for name, val in (("HOSTNAME", "www.example.com"), ("WINDOW_END", window_end), ("WINDOW_DAYS", days),
                      ("DIFF", diff)):
        src, n = re.subn(rf"^{name} = .*$", f"{name} = {val!r}", src, count=1, flags=re.M)
        assert n == 1, name
    g = {"call_tool": fake}
    with mock.patch("time.time", return_value=NOW):
        exec(compile(src, str(SCRIPT), "exec"), g)
    return g["result"]


class Redaction(unittest.TestCase):
    """No credential value may appear anywhere in a diff record, whatever kind of change carried it."""

    def diff_of(self, old, new):
        r = run(FakePapi({1: old, 2: new}), diff=[1, 2])
        self.assertEqual(r["status"], "OK", r)
        return r, json.dumps(r)

    def assertNoSecrets(self, text):
        for s in SECRETS:
            self.assertNotIn(s, text)

    def test_authorization_header_edited(self):
        old, new = base_rules(), base_rules()
        old["behaviors"].append(header("Authorization", "Bearer abc.def.ghi"))
        new["behaviors"].append(header("Authorization", "rotated-s3cr3t"))
        r, text = self.diff_of(old, new)
        self.assertNoSecrets(text)
        self.assertEqual(r["change_count"], 1)  # the change is still reported, value masked
        self.assertIn("redacted", text)

    def test_authorization_header_added_and_removed(self):
        old, new = base_rules(), base_rules()
        new["behaviors"].append(header("X-Api-Key", "s3cr3t-header-value", new_value=True))
        _, text = self.diff_of(old, new)
        self.assertNoSecrets(text)
        _, text = self.diff_of(new, old)
        self.assertNoSecrets(text)

    def test_secret_header_in_added_rule(self):
        old, new = base_rules(), base_rules()
        child = {"name": "Auth to origin", "children": [], "criteria": [], "options": {},
                 "behaviors": [header("Authorization", "s3cr3t-header-value", new_value=True)]}
        new["children"].append(child)
        r, text = self.diff_of(old, new)
        self.assertNoSecrets(text)
        self.assertEqual(r["change_counts"].get("rule_added"), 1)

    def test_request_header_criterion_values(self):
        old, new = base_rules(), base_rules()
        crit = {"name": "requestHeader", "options": {"headerName": "Authorization", "matchOperator": "IS_ONE_OF",
                                                     "values": ["hunter2-key"]}}
        new["criteria"].append(crit)
        _, text = self.diff_of(old, new)
        self.assertNoSecrets(text)

    def test_set_variable_on_sensitive_variable(self):
        old, new = base_rules(), base_rules()
        for t in (old, new):
            t["variables"] = [{"name": "PMUSER_KEY", "value": "", "sensitive": True, "hidden": True}]
        new["behaviors"].append({"name": "setVariable", "options": {"variableName": "PMUSER_KEY",
                                                                     "valueSource": "EXPRESSION",
                                                                     "variableValue": "PMUSER_SECRET_VALUE"}})
        _, text = self.diff_of(old, new)
        self.assertNoSecrets(text)

    def test_credential_shaped_value_anywhere(self):
        # Backstop: a bearer token under an innocent-looking option name and header
        old, new = base_rules(), base_rules()
        new["behaviors"].append(header("X-Forwarded-Info", "Bearer abc.def.ghi", new_value=True))
        _, text = self.diff_of(old, new)
        self.assertNoSecrets(text)

    def test_variable_with_a_secret_looking_name_is_redacted(self):
        # Not flagged sensitive, but named like a credential
        old, new = base_rules(), base_rules()
        new["variables"] = [{"name": "PMUSER_ORIGIN_TOKEN", "value": "hunter2-key", "sensitive": False,
                             "hidden": False, "description": "origin auth"}]
        r, text = self.diff_of(old, new)
        self.assertNoSecrets(text)
        self.assertEqual(r["changes"][0]["change"], "variable_added")
        ordinary = base_rules()
        ordinary["variables"] = [{"name": "PMUSER_REGION", "value": "eu-west", "sensitive": False, "hidden": False}]
        _, text = self.diff_of(old, ordinary)
        self.assertIn("eu-west", text)

    def test_credential_pasted_into_a_rule_comment(self):
        old, new = base_rules(), base_rules()
        old["comments"] = "Origin auth."
        new["comments"] = "Origin auth uses Bearer abc.def.ghi until the rotation, see ticket."
        r, text = self.diff_of(old, new)
        self.assertNoSecrets(text)
        self.assertIn("see ticket", text)

    def test_ordinary_header_value_is_shown(self):
        old, new = base_rules(), base_rules()
        new["behaviors"].append(header("X-Cache-Tag", "product-page", new_value=True))
        _, text = self.diff_of(old, new)
        self.assertIn("product-page", text)


def act(v, net, submit, update, status="ACTIVE", kind="ACTIVATE"):
    return {"activationId": f"atv_{v}_{net}_{submit}", "propertyVersion": v, "network": net, "activationType": kind,
            "status": status, "submitDate": submit, "updateDate": update, "note": None, "notifyEmails": []}


class Timeline(unittest.TestCase):
    """Window: the 7 days before 2026-12-02T00:00Z."""

    def timeline(self, acts):
        r = run(FakePapi({1: base_rules(), 2: base_rules(), 3: base_rules()}, activations=acts))
        self.assertEqual(r["status"], "OK", r)
        return r

    def test_live_shape_superseded_stays_active(self):
        # What the live API returns: superseded activations keep status ACTIVE and their own updateDate.
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-01T10:10:00Z"),
                           act(2, "PRODUCTION", "2026-11-28T10:00:00Z", "2026-11-28T10:10:00Z")])
        self.assertEqual(r["live_at_window_start"]["production"], 1)
        self.assertEqual(r["production_versions_served_in_window"], [1, 2])
        self.assertTrue(r["production_changed_in_window"])
        self.assertEqual([(d["from"], d["to"]) for d in r["diff_pairs"]], [(1, 2)])

    def test_superseded_marked_inactive_was_still_live(self):
        # The PAPI status list also allows INACTIVE for a superseded activation, with updateDate moved to the
        # supersession. It was live; only its exact go-live time is uncertain.
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-28T10:10:00Z", status="INACTIVE"),
                           act(2, "PRODUCTION", "2026-11-28T10:00:00Z", "2026-11-28T10:10:00Z")])
        self.assertEqual(r["live_at_window_start"]["production"], 1)
        self.assertEqual([(d["from"], d["to"]) for d in r["diff_pairs"]], [(1, 2)])

    def test_order_follows_submission_not_update(self):
        # A superseded record whose updateDate was stamped after its successor completed must not sort last.
        r = self.timeline([act(1, "PRODUCTION", "2026-11-26T10:00:00Z", "2026-11-28T10:20:00Z", status="INACTIVE"),
                           act(2, "PRODUCTION", "2026-11-28T10:00:00Z", "2026-11-28T10:10:00Z")])
        self.assertEqual(r["live_at_window_end"]["production"], 2)
        self.assertEqual(r["production_versions_served_in_window"], [None, 1, 2])

    def test_inactive_inside_window_has_uncertain_time(self):
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-01T10:10:00Z"),
                           act(2, "PRODUCTION", "2026-11-27T10:00:00Z", "2026-11-29T10:10:00Z", status="INACTIVE"),
                           act(3, "PRODUCTION", "2026-11-29T10:00:00Z", "2026-11-29T10:10:00Z")])
        ev = [e for e in r["timeline"] if e["version"] == 2][0]
        self.assertTrue(ev["time_uncertain"])
        self.assertEqual(ev["effective_between"], ["2026-11-27T10:00:00Z", "2026-11-29T10:10:00Z"])
        self.assertEqual(r["production_versions_served_in_window"], [1, 2, 3])

    def test_rollback_with_equal_endpoints_is_a_change(self):
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-01T10:10:00Z"),
                           act(2, "PRODUCTION", "2026-11-27T10:00:00Z", "2026-11-27T10:10:00Z"),
                           act(1, "PRODUCTION", "2026-11-27T12:00:00Z", "2026-11-27T12:10:00Z")])
        self.assertEqual(r["live_at_window_start"]["production"], r["live_at_window_end"]["production"])
        self.assertTrue(r["production_changed_in_window"])
        self.assertEqual(r["production_versions_served_in_window"], [1, 2, 1])
        self.assertEqual(len(r["diff_pairs"]), 2)

    def test_no_change(self):
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-01T10:10:00Z"),
                           act(2, "STAGING", "2026-11-28T10:00:00Z", "2026-11-28T10:10:00Z")])
        self.assertFalse(r["production_changed_in_window"])
        self.assertEqual(r["production_versions_served_in_window"], [1])

    def test_deactivation_counts(self):
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-01T10:10:00Z"),
                           act(1, "PRODUCTION", "2026-11-28T10:00:00Z", "2026-11-28T10:10:00Z", kind="DEACTIVATE")])
        self.assertTrue(r["production_changed_in_window"])
        self.assertEqual(r["production_versions_served_in_window"], [1, None])
        self.assertIsNone(r["live_at_window_end"]["production"])

    def test_failed_and_pending_do_not_change_live_version(self):
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-01T10:10:00Z"),
                           act(2, "PRODUCTION", "2026-11-28T10:00:00Z", "2026-11-28T10:10:00Z", status="FAILED"),
                           act(3, "PRODUCTION", "2026-12-01T23:50:00Z", "2026-12-01T23:55:00Z", status="ZONE_2")])
        self.assertFalse(r["production_changed_in_window"])
        self.assertTrue(r["history_uncertain"])  # v3 was still activating at the window end
        statuses = {e["version"]: e["outcome"] for e in r["timeline"]}
        self.assertEqual(statuses, {2: "failed", 3: "in_progress"})

    def test_coverage_limits_are_stated(self):
        r = self.timeline([act(1, "PRODUCTION", "2026-11-01T10:00:00Z", "2026-11-01T10:10:00Z")])
        self.assertEqual(r["coverage"]["property_lookup"], "current")
        self.assertIn("note", r["coverage"])


class DiffFidelity(unittest.TestCase):

    def diff_of(self, old, new):
        r = run(FakePapi({1: old, 2: new}), diff=[1, 2])
        self.assertEqual(r["status"], "OK", r)
        return r

    def test_custom_override_change_is_reported(self):
        old, new = base_rules(), base_rules()
        old["customOverride"] = {"overrideId": "cbo_1", "name": "mdc"}
        new["customOverride"] = {"overrideId": "cbo_2", "name": "mdc"}
        r = self.diff_of(old, new)
        self.assertEqual(r["change_count"], 1)
        self.assertEqual(r["changes"][0]["change"], "rule_field_changed")
        self.assertEqual(r["changes"][0]["field"], "customOverride")

    def test_unknown_rule_field_is_flagged_not_dropped(self):
        old, new = base_rules(), base_rules()
        new["someFutureField"] = {"x": 1}
        r = self.diff_of(old, new)
        self.assertEqual(r["change_count"], 1)
        self.assertEqual(r["unrecognized_fields_changed"], ["someFutureField"])

    def test_advanced_metadata_change_reported_without_content(self):
        old, new = base_rules(), base_rules()
        old["behaviors"].append({"name": "advanced", "options": {"xml": "<edgeservices:x>old secret-ish</edgeservices:x>"}})
        new["behaviors"].append({"name": "advanced", "options": {"xml": "<edgeservices:x>new secret-ish</edgeservices:x>"}})
        r = self.diff_of(old, new)
        text = json.dumps(r)
        self.assertNotIn("secret-ish", text)
        self.assertEqual(r["executable_changes"], 1)

    def test_list_reorder_is_reported(self):
        old, new = base_rules(), base_rules()
        old["behaviors"].append({"name": "cpCode", "options": {"paths": ["/a", "/b"]}})
        new["behaviors"].append({"name": "cpCode", "options": {"paths": ["/b", "/a"]}})
        r = self.diff_of(old, new)
        opt = r["changes"][0]["options"]["paths"]
        self.assertEqual(opt["from"], ["/a", "/b"])
        self.assertEqual(opt["to"], ["/b", "/a"])
        self.assertTrue(opt["same_items_reordered"])

    def test_list_duplicate_count_change_is_reported(self):
        old, new = base_rules(), base_rules()
        old["behaviors"].append({"name": "cpCode", "options": {"paths": ["/a", "/a", "/b"]}})
        new["behaviors"].append({"name": "cpCode", "options": {"paths": ["/a", "/b"]}})
        r = self.diff_of(old, new)
        opt = r["changes"][0]["options"]["paths"]
        self.assertEqual(opt["removed"], ["/a"])
        self.assertFalse(opt["same_items_reordered"])

    def test_behavior_non_option_fields_are_named(self):
        old, new = base_rules(), base_rules()
        old["behaviors"][1]["templateUuid"] = "t1"
        new["behaviors"][1]["templateUuid"] = "t2"
        r = self.diff_of(old, new)
        self.assertEqual(r["changes"][0]["fields"], {"templateUuid": {"from": "t1", "to": "t2"}})

    def test_advanced_override_and_added_rule_hide_content(self):
        old, new = base_rules(), base_rules()
        old["advancedOverride"] = "<x>override-old-secret-ish</x>"
        new["advancedOverride"] = "<x>override-new-secret-ish</x>"
        new["children"].append({"name": "adv", "children": [], "criteria": [], "options": {},
                                "behaviors": [{"name": "advanced", "options": {"xml": "<y>added-secret-ish</y>"}}]})
        r = self.diff_of(old, new)
        self.assertNotIn("secret-ish", json.dumps(r))
        self.assertEqual(r["executable_changes"], 2)
        self.assertEqual(r["unrecognized_fields_changed"], [])

    def test_long_list_is_clipped_with_counts(self):
        old, new = base_rules(), base_rules()
        old["behaviors"].append({"name": "cpCode", "options": {"paths": [f"/p{i}" for i in range(80)]}})
        new["behaviors"].append({"name": "cpCode", "options": {"paths": [f"/p{i}" for i in range(81)]}})
        opt = self.diff_of(old, new)["changes"][0]["options"]["paths"]
        self.assertEqual(opt["added"], ["/p80"])
        self.assertEqual(opt["list_clipped"]["to_items"], 81)
        self.assertEqual(len(opt["to"]), 50)

    def test_removed_branch_is_one_change_at_its_top_rule(self):
        old, new = base_rules(), base_rules()
        kids = [{"name": f"k{i}", "children": [], "criteria": [], "options": {},
                 "behaviors": [{"name": "caching", "options": {"ttl": f"{i}d"}}]} for i in range(3)]
        old["children"] = [{"name": "Parent", "children": kids, "criteria": [], "options": {}, "behaviors": []}]
        r = self.diff_of(old, new)
        self.assertEqual(r["change_counts"], {"rule_removed": 1})
        c = r["changes"][0]
        self.assertEqual(c["path"], "default > Parent")
        self.assertEqual(c["descendant_count"], 3)
        self.assertEqual(c["descendants"][0], {"path": "default > Parent > k0", "behaviors": ["caching"],
                                               "criteria": []})
        r = self.diff_of(new, old)
        self.assertEqual(r["change_counts"], {"rule_added": 1})

    def test_big_added_rules_do_not_crowd_out_edits(self):
        # Large added rules come first in the list; over the size budget their summaries shrink to names
        # instead of the edits after them being dropped.
        old, new = base_rules(), base_rules()
        big = lambda i, j: {"name": "setVariable", "options": {"variableValue": f"{i}-{j}-" + "x" * 380}}
        new["children"] = [{"name": f"r{i}", "children": [], "criteria": [], "options": {},
                            "behaviors": [big(i, j) for j in range(5)]} for i in range(60)]
        new["behaviors"][1]["options"]["ttl"] = "2d"
        r = self.diff_of(old, new)
        self.assertTrue(r["rules_compacted"])
        self.assertFalse(r["changes_truncated"])
        self.assertIn("behavior_changed", [c["change"] for c in r["changes"]])
        self.assertEqual(r["changes"][0]["rule"]["behaviors"], ["setVariable"] * 5)

    def test_failed_rule_tree_call_is_rejected_with_its_version(self):
        class Missing(FakePapi):
            def __call__(self, name, p):
                if name == "prpmgr_get_prop_rules" and p["property_version"] == 2:
                    return {"success": False, "error": {"status": 404, "title": "Not Found"}}
                return super().__call__(name, p)
        r = run(Missing({1: base_rules()}), diff=[1, 2])
        self.assertEqual(r["status"], "REJECTED")
        self.assertEqual(r["version"], 2)
        self.assertEqual(r["run"], "diff")


class Rejections(unittest.TestCase):

    def test_failed_activation_list_is_rejected_not_a_crash(self):
        class Denied(FakePapi):
            def __call__(self, name, p):
                if name == "prpmgr_list_prop_activations":
                    return {"success": False, "error": {"status": 403, "title": "Forbidden"}}
                return super().__call__(name, p)
        r = run(Denied({1: base_rules()}))
        self.assertEqual(r["status"], "REJECTED")
        self.assertEqual(r["tool"], "prpmgr_list_prop_activations")
        self.assertEqual(r["error"]["status"], 403)


if __name__ == "__main__":
    unittest.main()
