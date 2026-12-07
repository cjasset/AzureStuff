"""Offline behavioral and workbook-boundary tests for the standalone explorer."""

from datetime import datetime, timedelta, timezone
from email.message import Message
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
import re

import build_workbook as builder
import placement_score as score
import validate_explorer as validation

SUB = "11111111-2222-3333-4444-555555555555"
NOW = datetime(2026, 12, 3, 19, 0, tzinfo=timezone.utc)


def walk(items, parents=()):
    for item in items:
        yield item, parents
        yield from walk(item.get("content", {}).get("items", []), parents + (item,))


def response(config, value="High"):
    return {"placementScores": [{
        "region": config["region"], "sku": config["sku"],
        "availabilityZone": "1" if config["availabilityZones"] else "",
        "score": value,
    }]}


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.now = NOW
        self.config = score.configuration(SUB, "eastus", "Standard_D2s_v5", 10)
        self.fetch = Mock(side_effect=lambda config, token: response(config))
        self.token = Mock(return_value="test-token")

    def acquire(self, config=None):
        return score.acquire(config or self.config, self.directory, self.fetch, self.token, lambda: self.now)

    def test_exact_cache_hit_makes_zero_additional_calls_and_does_not_authenticate(self):
        first, cached = self.acquire()
        self.assertFalse(cached)
        second, cached = self.acquire()
        self.assertTrue(cached)
        self.assertEqual(first, second)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.token.call_count, 1)
        self.assertEqual(score.timestamp(second["expiresAt"]) - NOW, timedelta(minutes=30))
        self.assertNotIn("test-token", "".join(p.read_text() for p in self.directory.iterdir()))

    def test_different_configuration_cannot_evade_per_subscription_api_cooldown(self):
        self.acquire()
        for field, value in (("sku", "Standard_D4s_v5"), ("region", "westus2"),
                             ("desiredCount", 11), ("availabilityZones", True)):
            config = {**self.config, field: value}
            with self.subTest(field=field), self.assertRaisesRegex(score.PlacementError, "cooldown"):
                self.acquire(config)
        self.assertEqual(self.fetch.call_count, 1)

    def test_cooldown_boundary_is_exactly_30_minutes(self):
        self.acquire()
        changed = {**self.config, "desiredCount": 11}
        self.now += timedelta(minutes=30) - timedelta(microseconds=1)
        with self.assertRaises(score.PlacementError):
            self.acquire(changed)
        self.now += timedelta(microseconds=1)
        snapshot, cached = self.acquire(changed)
        self.assertFalse(cached)
        self.assertEqual(snapshot["desiredCount"], 11)
        self.assertEqual(self.fetch.call_count, 2)

    def test_cache_survives_new_helper_instance(self):
        self.acquire()
        never = Mock(side_effect=AssertionError("Must not call"))
        snapshot, cached = score.acquire(self.config, self.directory, never, never, lambda: NOW)
        self.assertTrue(cached)
        self.assertEqual(snapshot["sku"], self.config["sku"])

    def test_expired_cache_requires_new_call(self):
        self.acquire()
        self.now += timedelta(minutes=30)
        snapshot, cached = self.acquire()
        self.assertFalse(cached)
        self.assertEqual(score.timestamp(snapshot["fetchedAt"]), self.now)
        self.assertEqual(self.fetch.call_count, 2)

    def test_429_honors_longer_retry_after_and_does_not_retry(self):
        headers = Message()
        headers["Retry-After"] = "3600"
        self.fetch.side_effect = HTTPError("https://management.azure.com", 429, "Throttled", headers, None)
        with self.assertRaisesRegex(score.PlacementError, "HTTP 429"):
            self.acquire()
        self.now += timedelta(minutes=59)
        with self.assertRaisesRegex(score.PlacementError, "cooldown"):
            self.acquire()
        self.assertEqual(self.fetch.call_count, 1)
        state = score.read_json(self.directory / f"{SUB}-regular-cooldown.json")
        self.assertEqual(score.timestamp(state["notBefore"]), NOW + timedelta(hours=1))
        self.assertFalse(list(self.directory.glob("score-*.json")))

    def test_short_retry_after_never_shortens_local_cooldown(self):
        headers = Message()
        headers["Retry-After"] = "5"
        self.fetch.side_effect = HTTPError("https://management.azure.com", 429, "Throttled", headers, None)
        with self.assertRaises(score.PlacementError):
            self.acquire()
        state = score.read_json(self.directory / f"{SUB}-regular-cooldown.json")
        self.assertEqual(score.timestamp(state["notBefore"]), NOW + timedelta(minutes=30))

    def test_http_date_retry_after(self):
        self.assertEqual(score.retry_after("Thu, 03 Dec 2026 20:00:00 GMT", NOW),
                         NOW + timedelta(hours=1))

    def test_malformed_retry_after_is_reported_and_cooldown_is_preserved(self):
        headers = Message()
        headers["Retry-After"] = "not-a-date"
        self.fetch.side_effect = HTTPError("https://management.azure.com", 429, "Throttled", headers, None)
        with self.assertRaisesRegex(score.PlacementError, "invalid Retry-After"):
            self.acquire()
        with self.assertRaisesRegex(score.PlacementError, "cooldown"):
            self.acquire()
        self.assertEqual(self.fetch.call_count, 1)

    def test_failed_regular_does_not_automatically_call_spot(self):
        self.fetch.side_effect = HTTPError("https://management.azure.com", 403, "Denied", Message(), None)
        with self.assertRaisesRegex(score.PlacementError, "approved subscription access"):
            self.acquire()
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.fetch.call_args.args[0]["mode"], "regular")
        self.fetch.side_effect = lambda config, token: response(config)
        snapshot, cached = self.acquire({**self.config, "mode": "spot"})
        self.assertFalse(cached)
        self.assertIn("not evidence of regular-VM capacity", snapshot["warning"])
        self.assertEqual(self.fetch.call_count, 2)
        with self.assertRaisesRegex(score.PlacementError, "cooldown"):
            self.acquire()

    def test_network_failure_does_not_retry_and_retains_cooldown(self):
        self.fetch.side_effect = URLError("offline")
        with self.assertRaisesRegex(score.PlacementError, "no retry"):
            self.acquire()
        with self.assertRaisesRegex(score.PlacementError, "cooldown"):
            self.acquire()
        self.assertEqual(self.fetch.call_count, 1)

    def test_auth_failure_does_not_send_request(self):
        self.token.side_effect = score.PlacementError("Please sign in")
        with self.assertRaisesRegex(score.PlacementError, "sign in"):
            self.acquire()
        self.fetch.assert_not_called()
        self.assertFalse(list(self.directory.glob("*cooldown.json")))

    def test_lock_blocks_concurrent_attempt_without_deleting_other_lock(self):
        with score.subscription_lock(self.directory, SUB):
            with self.assertRaisesRegex(score.PlacementError, "Another request"):
                self.acquire()
            self.assertTrue((self.directory / f"{SUB}.lock").exists())
        self.fetch.assert_not_called()
        self.assertFalse((self.directory / f"{SUB}.lock").exists())

    def test_corrupt_state_fails_closed(self):
        (self.directory / f"{SUB}-regular-cooldown.json").write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(score.PlacementError, "Cannot read state"):
            self.acquire()
        self.fetch.assert_not_called()

    def test_invalid_cached_timestamps_fail_closed(self):
        self.acquire()
        path = next(self.directory.glob("score-*.json"))
        cached = score.read_json(path)
        cached["expiresAt"] = "bad timestamp"
        score.write_json(path, cached)
        with self.assertRaisesRegex(score.PlacementError, "Invalid cached"):
            self.acquire()
        self.assertEqual(self.fetch.call_count, 1)

    def test_missing_scores_fails_without_writing_a_success_snapshot(self):
        self.fetch.side_effect = None
        self.fetch.return_value = {}
        with self.assertRaisesRegex(score.PlacementError, "no placementScores"):
            self.acquire()
        self.assertFalse(list(self.directory.glob("score-*.json")))
        with self.assertRaisesRegex(score.PlacementError, "cooldown"):
            self.acquire()

    def test_empty_and_unknown_scores_are_preserved_not_promoted_to_success(self):
        empty = score.make_snapshot(self.config, {"placementScores": []}, NOW)
        self.assertEqual(empty["scores"], [])
        unknown = score.make_snapshot(self.config, response(self.config, "DataNotFoundOrStale"), NOW)
        self.assertEqual(unknown["scores"][0]["score"], "DataNotFoundOrStale")

    def test_scope_mismatch_and_duplicate_rows_are_rejected(self):
        bad = response(self.config)
        bad["placementScores"][0]["region"] = "westus2"
        with self.assertRaisesRegex(score.PlacementError, "different or incomplete scope"):
            score.make_snapshot(self.config, bad, NOW)
        bad = response(self.config)
        bad["placementScores"] *= 2
        with self.assertRaisesRegex(score.PlacementError, "duplicate"):
            score.make_snapshot(self.config, bad, NOW)

    def test_zonal_request_requires_zones(self):
        zonal = {**self.config, "availabilityZones": True}
        with self.assertRaisesRegex(score.PlacementError, "missing or invalid zone"):
            score.make_snapshot(zonal, response(self.config), NOW)
        self.assertEqual(score.make_snapshot(zonal, response(zonal), NOW)["scores"][0]["availabilityZone"], "1")

    def test_invalid_inputs_never_reach_network(self):
        arguments = [SUB, "eastus", "Standard_D2s_v5", 10]
        for position, bad in ((0, "not-a-sub"), (1, "East US"), (2, "x' ]"),
                              (3, 0), (3, -1), (3, 2_147_483_648), (3, True)):
            values = list(arguments)
            values[position] = bad
            with self.subTest(values=values), self.assertRaises(score.PlacementError):
                score.configuration(*values)

    def test_transport_sends_only_one_sku_region_and_count(self):
        context = Mock()
        context.__enter__ = Mock(return_value=context)
        context.__exit__ = Mock(return_value=False)
        context.read.return_value = json.dumps(response(self.config)).encode("utf-8")
        opener = Mock()
        opener.open.return_value = context
        with patch.object(score, "build_opener", return_value=opener) as factory:
            score.request_score(self.config, "test-token")
        factory.assert_called_once()
        self.assertIsInstance(factory.call_args.args[0], score.NoRedirect)
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertIn("/placementScores/regular/generate?api-version=2026-10-05-preview", request.full_url)
        self.assertEqual(json.loads(request.data), {
            "desiredLocations": ["eastus"], "desiredSizes": [{"sku": "Standard_D2s_v5"}],
            "desiredCount": 10, "availabilityZones": False,
        })

    def test_redirects_cannot_send_extra_requests(self):
        handler = score.NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Redirect", {},
                                                   "https://example.invalid"))

    def test_malformed_row_fields_and_mismatched_echo_are_rejected(self):
        for field, value in (("region", 1), ("sku", []), ("placementPreference", True),
                             ("isQuotaAvailable", "true")):
            bad = response(self.config)
            bad["placementScores"][0][field] = value
            with self.subTest(field=field), self.assertRaises(score.PlacementError):
                score.make_snapshot(self.config, bad, NOW)
        for field, value in (("desiredCount", 11), ("availabilityZones", True)):
            bad = {**response(self.config), field: value}
            with self.subTest(field=field), self.assertRaisesRegex(score.PlacementError, "echoed a different"):
                score.make_snapshot(self.config, bad, NOW)


class WorkbookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workbook = builder.build()
        cls.items = {item["name"]: (item, parents) for item, parents in walk(cls.workbook["items"])}
        cls.params = {
            p["name"]: p for item, _ in walk(cls.workbook["items"])
            for p in item.get("content", {}).get("parameters", [])
        }

    def test_only_explicit_spot_source_can_post_and_all_requests_are_resource_scoped(self):
        sources = []
        for item, _ in walk(self.workbook["items"]):
            content = item.get("content", {})
            if content.get("queryType") == 12:
                sources.append(json.loads(content["query"]))
            for param in content.get("parameters", []):
                if param.get("queryType") == 12:
                    sources.append(json.loads(param["query"]))
        self.assertEqual(len(sources), 27)
        scoring = []
        for source in sources:
            self.assertTrue(source["path"].startswith("/subscriptions/{"))
            self.assertNotIn("/batch", source["path"])
            if "/placementScores/" in source["path"]:
                scoring.append(source)
            else:
                self.assertIn(source["method"], ("GET", "GETARRAY"))
        self.assertEqual(scoring, [json.loads(builder.spot_placement_source())])
        validation.validate_scoring_boundary(self.workbook)
        self.assertNotIn("ZoneBatchBody", self.params)

    def test_region_dropdown_uses_direct_locations_response_and_explicit_query_context(self):
        region = self.params["Region"]
        request = json.loads(region["query"])
        self.assertEqual(region["queryType"], 12)
        self.assertEqual(region["timeContext"], {"durationMs": 0})
        self.assertEqual(request["method"], "GET")
        self.assertTrue(request["batchDisabled"])
        self.assertEqual(request["path"], "/subscriptions/{Subscription}/locations?api-version=2022-12-01")
        settings = request["transformers"][0]["settings"]
        self.assertEqual(settings["tablePath"], "$.value")
        self.assertEqual(settings["columns"], [
            {"columnid": "value", "path": "$.name"}, {"columnid": "label", "path": "$.displayName"},
        ])
        self.assertNotIn("resourceType", region)
        self.assertNotIn("crossComponentResources", region)

    def test_query_backed_parameters_have_an_explicit_time_context(self):
        for name, parameter in self.params.items():
            if "query" in parameter:
                self.assertEqual(parameter["timeContext"], {"durationMs": 0}, name)

    def test_arg_queries_use_native_subscription_resource_scope_not_normalized_text(self):
        for item, _ in self.items.values():
            content = item.get("content", {})
            for source in [content, *content.get("parameters", [])]:
                if source.get("queryType") == 1:
                    zone_source = item["name"] == "zone-page-scope" or source.get("name") in (
                        "ZoneAnchor", "ZonePage")
                    expected = "{ZoneSubscriptions}" if zone_source else "{SubscriptionSelection}"
                    self.assertEqual(source["crossComponentResources"], [expected])

    def test_native_subscription_resource_id_is_normalized_before_all_requests(self):
        selected = self.params["SubscriptionSelection"]
        normalized = self.params["Subscription"]
        self.assertEqual(selected["type"], 6)
        self.assertEqual(normalized["type"], 1)
        self.assertTrue(normalized["isHiddenWhenLocked"])
        self.assertEqual(normalized["queryType"], 1)
        self.assertEqual(normalized["query"], builder.subscription_query())
        self.assertEqual(normalized["crossComponentResources"], ["{SubscriptionSelection}"])
        self.assertIn("(?:/subscriptions/)?", normalized["query"])
        self.assertIn("| project value", normalized["query"])
        for item, parents in self.items.values():
            if item["name"].startswith("zone-mappings-") or item["name"] in ("zone-region-selector", "spot-placement-result"):
                continue
            content = item.get("content", {})
            if content.get("queryType") == 12:
                conditions = [parent.get("conditionalVisibility") for parent in parents]
                self.assertIn({"parameterName": "Subscription", "comparison": "isNotEqualTo", "value": ""}, conditions)
                self.assertNotIn("/subscriptions/{SubscriptionSelection}", content.get("query", ""))
        self.assertIn("subscription-error", self.items)
        self.assertEqual([parameter["name"] for parameter in self.items["scope"][0]["content"]["parameters"]],
                         ["SubscriptionSelection", "Subscription", "Region"])

    def test_mappings_have_independent_tab_all_subscription_picker_and_single_region(self):
        item, parents = self.items["zone-mappings-00"]
        conditions = [p.get("conditionalVisibility") for p in parents]
        self.assertIn({"parameterName": "View", "comparison": "isEqualTo", "value": "zones"}, conditions)
        for name in ("ZoneSubscriptions", "ZoneRegion"):
            self.assertIn({"parameterName": name, "comparison": "isNotEqualTo", "value": ""}, conditions)
        self.assertNotIn("Subscription", [condition["parameterName"] for condition in conditions if condition])
        selected = self.params["ZoneSubscriptions"]
        self.assertEqual(selected["type"], 6)
        self.assertTrue(selected["multiSelect"])
        self.assertEqual(selected["value"], [])
        self.assertEqual(selected["typeSettings"]["additionalResourceOptions"], ["value::all"])
        for name in ("SubscriptionSelection", "Region", "ZoneRegion"):
            self.assertFalse(self.params[name]["multiSelect"])
            self.assertEqual(self.params[name]["typeSettings"]["additionalResourceOptions"], [])
        self.assertEqual(self.params["View"]["value"], "start")
        tabs = self.items["tabs"][0]["content"]
        self.assertEqual(tabs["style"], "tabs")
        self.assertEqual([link["subTarget"] for link in tabs["links"]], ["start", "zones", "checks"])
        request = json.loads(item["content"]["query"])
        self.assertEqual(request["method"], "GET")
        self.assertEqual(request["path"],
                         "/subscriptions/{ZoneSlot00Id}/locations?api-version=2022-12-01")
        self.assertTrue(request["batchDisabled"])
        settings = request["transformers"][0]["settings"]
        self.assertEqual(settings["tablePath"],
                         "$.value[?(@.name=='{ZoneRegion}')].availabilityZoneMappings[*]")
        columns = {column["columnid"]: column["path"] for column in settings["columns"]}
        self.assertEqual(columns, {"LogicalZone": "$.logicalZone", "PhysicalZone": "$.physicalZone"})

    def test_zone_batches_are_bounded_and_do_not_silently_truncate_scope(self):
        source = builder.zone_scope_query()
        self.assertIn("| order by subscriptionId asc", source)
        self.assertIn("Total <= 20000", source)
        self.assertIn("Page >= 0 and Page*20 < Total", source)
        self.assertIn("array_slice(Subscriptions, Page*20, (Page+1)*20-1)", source)
        self.assertIn("dynamic([])", source)
        self.assertIn("isnotnull(Page)", source)
        self.assertIn("Slot00Id=tostring(Batch[0].id)", source)
        self.assertIn("Slot19Name=tostring(Batch[19].name)", source)
        self.assertIn("Scope too large", builder.zone_page_query())
        for name in ("zone-region-selector", "zone-mappings-00"):
            item, _ = self.items[name]
            source = json.dumps(item)
            self.assertNotIn("{Sku", source)
            self.assertNotIn("{Family", source)
            self.assertNotIn("{Count", source)

    def test_zone_tables_only_request_populated_slots_and_reuse_one_scope_query(self):
        source, _ = self.items["zone-page-scope"]
        self.assertEqual(source["content"]["queryType"], 1)
        self.assertEqual(source["content"]["query"], builder.zone_scope_query())
        for slot in range(20):
            name = f"ZoneSlot{slot:02d}Id"
            item, _ = self.items[f"zone-mappings-{slot:02d}"]
            self.assertEqual(item["conditionalVisibility"], {
                "parameterName": name, "comparison": "isNotEqualTo", "value": "",
            })
            self.assertIn("{" + name + "}", item["content"]["query"])
            self.assertIn(f"{{ZoneSlot{slot:02d}Name}}", item["content"]["title"])
            for suffix in ("Id", "Name"):
                parameter = self.params[f"ZoneSlot{slot:02d}{suffix}"]
                self.assertTrue(parameter["isHiddenWhenLocked"])
                self.assertEqual(parameter["queryType"], 7)
                merge = json.loads(parameter["query"])
                self.assertEqual(merge["merges"][0]["mergeType"], "table")
                self.assertEqual(merge["merges"][0]["leftTable"], "zone-page-scope")
                self.assertEqual(merge["projectRename"][0]["originalName"],
                                 f"[zone-page-scope].Slot{slot:02d}{suffix}")

    def test_all_selection_inputs_are_dropdowns_without_snapshot_paste(self):
        editable = {name: control for name, control in self.params.items()
                    if not control.get("isHiddenWhenLocked")}
        for name, control in editable.items():
            self.assertIn(control["type"], (2, 6), name)
        self.assertNotIn("PlacementSnapshot", self.params)
        count = self.params["Count"]
        self.assertEqual(count["value"], "1")
        self.assertEqual([row["value"] for row in json.loads(count["jsonData"])],
                         [str(value) for value in [1, *range(10, 101, 10)]])
        self.assertNotIn("Zone", self.params)
        self.assertNotIn("access-zone-selector", self.items)
        self.assertNotIn("sku-access", self.items)

    def test_family_and_sku_are_cascading_single_select_dropdowns(self):
        family = self.params["Family"]
        sku = self.params["Sku"]
        for control in (family, sku):
            self.assertEqual(control["type"], 2)
            self.assertFalse(control["multiSelect"])
            self.assertEqual(control["value"], "")
            self.assertEqual(control["typeSettings"]["additionalResourceOptions"], [])
        self.assertEqual(family["queryType"], 1)
        self.assertEqual(family["query"], builder.family_query())
        self.assertIn("set_union(dynamic([{AvailableFamilies}]), dynamic([]))", family["query"])
        self.assertIn("| mv-expand Family=Families limit 2000", family["query"])
        self.assertIn("| distinct value", family["query"])
        self.assertIn("| order by label asc", family["query"])
        self.assertEqual(sku["queryType"], 12)
        request = json.loads(sku["query"])
        self.assertEqual(request["method"], "GETARRAY")
        self.assertEqual(request["transformers"][0]["settings"]["tablePath"],
                         "$[?(@.resourceType=='virtualMachines' && @.family=='{Family}')]")
        self.assertEqual(request["transformers"][0]["settings"]["columns"], [
            {"columnid": "value", "path": "$.name"}, {"columnid": "label", "path": "$.name"},
        ])
        row, parents = self.items["vm-selectors"]
        conditions = [parent.get("conditionalVisibility") for parent in parents]
        self.assertIn({"parameterName": "Region", "comparison": "isNotEqualTo", "value": ""}, conditions)
        self.assertIn({"parameterName": "View", "comparison": "isEqualTo", "value": "checks"}, conditions)
        self.assertEqual([parameter["name"] for parameter in row["content"]["parameters"]],
                         ["AvailableFamilies", "Family", "Sku"])

    def test_sku_selector_immediately_follows_family_before_other_inputs_and_help(self):
        controls = [parameter["name"] for item, _ in walk(self.workbook["items"])
                    for parameter in item.get("content", {}).get("parameters", [])
                    if not parameter.get("isHiddenWhenLocked")]
        family_index = controls.index("Family")
        self.assertEqual(controls[family_index:family_index + 4], ["Family", "Sku", "Count", "Priority"])
        items = list(self.items)
        self.assertLess(items.index("scope"), items.index("vm-selectors"))
        self.assertLess(items.index("vm-selectors"), items.index("check-inputs"))
        self.assertLess(items.index("check-inputs"), items.index("check-caveats"))

    def test_family_candidates_are_live_regional_metadata_and_keep_restricted_skus(self):
        candidates = self.params["AvailableFamilies"]
        self.assertTrue(candidates["isHiddenWhenLocked"])
        self.assertTrue(candidates["multiSelect"])
        self.assertEqual(candidates["value"], ["value::all"])
        self.assertEqual(candidates["defaultValue"], "value::all")
        self.assertEqual(candidates["quote"], '"')
        request = json.loads(candidates["query"])
        self.assertEqual(request["method"], "GETARRAY")
        self.assertIn("/subscriptions/{Subscription}/providers/Microsoft.Compute/skus", request["path"])
        self.assertIn("$filter=location eq '{Region}'", request["path"])
        self.assertNotIn("{Family}", candidates["query"])
        self.assertNotIn("{Sku}", candidates["query"])
        self.assertNotIn("restrictions", candidates["query"])
        self.assertNotIn("restrictions", self.params["Sku"]["query"])
        for name in ("Count", "Zone", "Priority", "ScoreScope", "PlacementSnapshot"):
            self.assertNotIn("{" + name, candidates["query"])
            self.assertNotIn("{" + name, self.params["Sku"]["query"])

    def test_access_and_quota_reject_a_stale_sku_from_a_different_family(self):
        self.assertIn('tostring(Sku.family) =~ "{Family:escapejson}"', builder.sku_seed())
        for name in ("sku-access-by-zone", "quota"):
            self.assertIn('isnotempty("{Family:escapejson}")', self.items[name][0]["content"]["query"])

    def test_customer_az_table_is_default_and_raw_json_is_opt_in(self):
        self.assertEqual(self.params["SkuEvidenceView"]["value"], "summary")
        for name in ("sku-evidence", "sku-region-evidence"):
            item, _ = self.items[name]
            self.assertEqual(item["conditionalVisibility"], {
                "parameterName": "SkuEvidenceView", "comparison": "isEqualTo", "value": "raw",
            })
        table, _ = self.items["sku-access-by-zone"]
        self.assertNotIn("conditionalVisibility", table)
        self.assertEqual(table["content"]["query"], builder.all_zone_access_query())
        self.assertEqual(table["content"]["visualization"], "table")
        formatter = table["content"]["gridSettings"]["formatters"][0]
        self.assertEqual(formatter["columnMatch"], "Restrictions")
        self.assertEqual(
            [(rule["thresholdValue"], rule["representation"])
             for rule in formatter["formatOptions"]["thresholdsGrid"][:-1]],
            [("Restricted", "red"), ("Not restricted", "green"), ("Unknown", "orange")])
        self.assertEqual(formatter["formatOptions"]["thresholdsGrid"][-1]["representation"], "orange")
        record = self.params["RegionRecord"]
        self.assertTrue(record["isHiddenWhenLocked"])
        self.assertEqual(json.loads(record["query"])["merges"][0]["leftTable"], "sku-region-evidence")

    def test_all_az_access_uses_shared_evaluation_and_scoped_mapping_and_sku_zones(self):
        source = builder.all_zone_access_query()
        self.assertIn(builder.access_evaluation(""), source)
        for fragment in ("MappingMatches", "tostring(RegionRecord.id) =~", "RecordMatches and",
                         "set_union(dynamic(['Regional'])", "L.zones", "M.logicalZone",
                         "| summarize by SkuText", "AvailabilityZone=", "Restrictions="):
            self.assertIn(fragment, source)
        self.assertNotIn("dynamic(['1', '2', '3'])", source)
        self.assertIn("ReasonCodes=strcat_array(ReasonCodes, ', ')", source)
        quota = self.items["quota"][0]["content"]
        labels = {entry["columnId"]: entry["label"] for entry in quota["gridSettings"]["labelSettings"]}
        self.assertEqual(labels["RequestedCores"], "Requested vCPUs")
        self.assertEqual(labels["QuotaLimit"], "vCPU limit")

    def test_metadata_records_are_query_populated_without_placeholder_values(self):
        for name, table in (("SkuRecord", "sku-evidence"), ("RegionRecord", "sku-region-evidence")):
            parameter = self.params[name]
            self.assertEqual(parameter["value"], "")
            self.assertTrue(parameter["isHiddenWhenLocked"])
            self.assertEqual(parameter["queryType"], 7)
            merge = json.loads(parameter["query"])
            source = merge["merges"][0]
            self.assertEqual(source["mergeType"], "table")
            self.assertEqual(source["leftTable"], table)
            self.assertEqual(merge["projectRename"], [{
                "originalName": f"[{table}].{name}", "mergedName": name, "fromId": source["id"],
            }])
            request = json.loads(self.items[table][0]["content"]["query"])
            self.assertIn({"columnid": name, "path": "$"},
                          request["transformers"][0]["settings"]["columns"])

    def test_unbound_metadata_has_visible_warning_and_blocks_only_dependent_summaries(self):
        for name, parameter in (("sku-record-pending", "SkuRecord"), ("region-record-pending", "RegionRecord")):
            group = self.items[name][0]
            self.assertEqual(group["conditionalVisibility"], {
                "parameterName": parameter, "comparison": "isEqualTo", "value": "",
            })
            self.assertIn("**Unknown", group["content"]["items"][0]["content"]["json"])
        for name, required in (("sku-access-by-zone", {"SkuRecord", "RegionRecord"}), ("quota", {"SkuRecord"})):
            _, parents = self.items[name]
            conditions = [parent["conditionalVisibility"] for parent in parents if "conditionalVisibility" in parent]
            gates = {condition["parameterName"] for condition in conditions
                     if condition["comparison"] == "isNotEqualTo" and condition["value"] == ""}
            self.assertTrue(required.issubset(gates), name)
            if name == "quota":
                self.assertNotIn("RegionRecord", gates)
        _, parents = self.items["spot-placement-result"]
        self.assertNotIn("sku-record-ready", [parent["name"] for parent in parents])

    def test_spot_scope_is_separate_from_access_and_quota(self):
        inputs = self.items["check-inputs"][0]["content"]["parameters"]
        self.assertIn("ScoreScope", [parameter["name"] for parameter in inputs])
        self.assertEqual(self.params["ScoreScope"]["label"], "Spot scope")
        self.assertEqual(self.params["ScoreScope"]["value"], "regional")
        self.assertEqual([row["value"] for row in json.loads(self.params["ScoreScope"]["jsonData"])],
                         ["regional", "zonal"])
        for name in ("sku-access-by-zone", "quota"):
            self.assertNotIn("{ScoreScope", self.items[name][0]["content"]["query"])
        self.assertNotRegex(json.dumps(self.workbook), r"\{Zone(?::|\})")

    def test_all_tab_dropdowns_precede_help_and_results(self):
        for tab, expected, following in (
            ("checks-view",
             ["SubscriptionSelection", "Region", "Family", "Sku", "Count", "Priority", "ScoreScope", "SkuEvidenceView"],
             ["check-caveats", "sku-evidence", "sku-region-evidence", "az-access-help",
              "sku-access-by-zone", "quota", "spot-help", "spot-placement-result"]),
            ("zone-view", ["ZoneSubscriptions", "ZoneRegion", "ZonePage"],
             ["zone-help", "zone-page-scope", "zone-mappings-00", "zone-mappings-19"]),
        ):
            steps = list(walk(self.items[tab][0]["content"]["items"]))
            controls = []
            positions = []
            for index, (item, _) in enumerate(steps):
                for parameter in item.get("content", {}).get("parameters", []):
                    if not parameter.get("isHiddenWhenLocked"):
                        controls.append(parameter["name"])
                        positions.append(index)
                        self.assertIn(parameter["type"], (2, 6), parameter["name"])
            self.assertEqual(controls, expected, tab)
            for name in following:
                index = next(index for index, (item, _) in enumerate(steps) if item["name"] == name)
                self.assertLess(max(positions), index, name)

    def test_all_az_overview_and_regional_quota_do_not_require_selected_zone(self):
        for source in (builder.all_zone_access_query(), builder.quota_query()):
            self.assertNotIn("{Zone", source)
            self.assertIn("CheckedZone='Regional'", source)
        self.assertIn('CheckedZone="{Zone:escapejson}"', builder.access_query())

    def test_checks_use_three_compact_standard_rows_with_native_dependency_order(self):
        steps = list(walk(self.items["checks-view"][0]["content"]["items"]))
        rows = [item for item, _ in steps if item["type"] == 9
                and any(not parameter.get("isHiddenWhenLocked") for parameter in item["content"]["parameters"])]
        self.assertEqual([item["name"] for item in rows], ["scope", "vm-selectors", "check-inputs"])
        self.assertEqual([[parameter["name"] for parameter in item["content"]["parameters"]
                           if not parameter.get("isHiddenWhenLocked")] for item in rows], [
            ["SubscriptionSelection", "Region"], ["Family", "Sku"],
            ["Count", "Priority", "ScoreScope", "SkuEvidenceView"],
        ])
        for item in rows:
            self.assertEqual(item["content"]["style"], "above")
            self.assertEqual(item["customWidth"], "100")
            self.assertEqual(item["styleSettings"], {"margin": "0", "padding": "4px 0"})
        self.assertIn("{Subscription}", self.params["Region"]["query"])
        self.assertIn("{SubscriptionSelection:escapejson}", self.params["Subscription"]["query"])
        self.assertIn("{AvailableFamilies}", self.params["Family"]["query"])
        self.assertIn("{Family}", self.params["Sku"]["query"])

    def test_quota_colors_are_headroom_based_and_unknown_is_neutral(self):
        content = self.items["quota"][0]["content"]
        self.assertIn("QuotaAvailability=case(not(Known), 'Unknown', Remaining >= Demand, 'Sufficient',", content["query"])
        self.assertIn("Remaining > 0, 'Partial', 'None available'", content["query"])
        self.assertIn("| project QuotaAvailability,", content["query"])
        formatter = content["gridSettings"]["formatters"][0]
        self.assertEqual(formatter["columnMatch"], "QuotaAvailability")
        rules = formatter["formatOptions"]["thresholdsGrid"]
        self.assertEqual([(rule["thresholdValue"], rule["representation"]) for rule in rules[:-1]],
                         [("Sufficient", "green"), ("Partial", "yellow"),
                          ("None available", "red"), ("Unknown", "gray")])
        self.assertEqual(rules[-1]["representation"], "gray")
        self.assertIn("Both regular quota rows must be green", self.items["check-caveats"][0]["content"]["json"])

    def test_regular_and_spot_quota_use_correct_independent_constraints(self):
        query = self.items["quota"][0]["content"]["query"]
        self.assertIn("pack_array('lowprioritycores')", query)
        self.assertIn("pack_array('cores', Family)", query)
        self.assertIn("CoreEntries == 1", query)
        self.assertIn("Records == 1", query)
        self.assertIn("Known=coalesce(", query)
        self.assertIn("Cores * Count", query)
        self.assertIn("Remaining < Demand", query)
        self.assertIn("tolong(C.value)", query)
        self.assertNotIn("vCPUsAvailable", query)

    def test_restrictions_preserve_location_zone_unknown_and_quota_reasons(self):
        query = builder.access_query()
        for fragment in ("RecordMatches", "RegionAdvertised", "RestrictionsKnown", "ScopeKnown",
                         "not(Regional)", "ZoneKnown", "ZoneMatches", "Conflict", "Malformed",
                         "Unknowns > 0", "ZonesAdvertised == 0", "QuotaId", "Not restricted - access only"):
            self.assertIn(fragment, query)

    def test_spot_requests_start_disarmed_and_buttons_capture_one_configuration(self):
        request = self.params["SpotRequest"]
        self.assertEqual(request["value"], "")
        self.assertTrue(request["isGlobal"])
        self.assertTrue(request["isHiddenWhenLocked"])
        for scope, zonal in (("regional", False), ("zonal", True)):
            action, parents = self.items["spot-check-" + scope]
            conditions = [parent.get("conditionalVisibility") for parent in parents]
            self.assertIn({"parameterName": "Sku", "comparison": "isNotEqualTo", "value": ""}, conditions)
            self.assertIn({"parameterName": "ScoreScope", "comparison": "isEqualTo", "value": scope}, conditions)
            link = action["content"]["links"][0]
            self.assertEqual(link["cellValue"], "SpotRequest")
            self.assertEqual(link["linkTarget"], "parameter")
            self.assertEqual(json.loads(link["subTarget"]), {
                "subscriptionId": "{Subscription}", "region": "{Region}", "sku": "{Sku}",
                "count": "{Count}", "scope": scope, "zonal": zonal,
            })
        clear = self.items["spot-clear"][0]["content"]["links"][0]
        self.assertEqual(clear["cellValue"], "SpotRequest")
        self.assertEqual(clear["subTarget"], "")

    def test_spot_post_uses_only_frozen_scope_with_correct_json_types_and_no_paging(self):
        source = json.loads(builder.spot_placement_source())
        self.assertEqual(source["method"], "POST")
        self.assertTrue(source["batchDisabled"])
        self.assertEqual(source["path"],
                         "/subscriptions/{SpotRequest:$.subscriptionId}/providers/Microsoft.Compute/"
                         "locations/{SpotRequest:$.region}/placementScores/spot/generate?api-version=2025-06-05")
        self.assertEqual(set(re.findall(r"\{([A-Za-z]+):", json.dumps(source))), {"SpotRequest"})
        for scope, zonal in (("regional", False), ("zonal", True)):
            captured = {"subscriptionId": SUB, "region": "eastus2", "sku": "Standard_D2as_v5",
                        "count": "10", "scope": scope, "zonal": zonal}
            body = source["data"]
            for key, value in captured.items():
                body = body.replace("{SpotRequest:$." + key + "}", json.dumps(value) if type(value) is bool else value)
            self.assertEqual(json.loads(body), {
                "desiredLocations": ["eastus2"], "desiredSizes": [{"sku": "Standard_D2as_v5"}],
                "desiredCount": 10, "availabilityZones": zonal,
            })
        _, parents = self.items["spot-placement-result"]
        self.assertNotIn("subscription-selected", [parent["name"] for parent in parents])
        self.assertIn({"parameterName": "SpotRequest", "comparison": "isNotEqualTo", "value": ""},
                      [parent.get("conditionalVisibility") for parent in parents])

    def test_spot_action_is_a_prominent_primary_button_and_clear_is_secondary(self):
        for scope in ("regional", "zonal"):
            item = self.items["spot-check-" + scope][0]
            self.assertEqual(item["content"]["style"], "paragraph")
            self.assertEqual(item["content"]["links"][0]["style"], "primary")
            self.assertEqual(item["styleSettings"]["padding"], "12px 0")
            self.assertLess(list(self.items).index("spot-throttling-notice"), list(self.items).index(item["name"]))
        self.assertEqual(self.items["spot-clear"][0]["content"]["links"][0]["style"], "secondary")

    def test_spot_throttling_warning_has_one_hour_guidance_without_claiming_an_azure_limit(self):
        notice = self.items["spot-throttling-notice"][0]["content"]
        self.assertEqual(notice["style"], "warning")
        self.assertEqual(notice["json"], builder.SPOT_THROTTLING_GUIDANCE)
        for fragment in ("HTTP 429 (Too Many Requests)", "Clear placement result", "at least one hour",
                         "longer", "Retry-After", "conservative guidance", "not a published Microsoft",
                         "not a published Microsoft throttle limit or a guarantee"):
            self.assertIn(fragment, notice["json"])
        self.assertIn(notice["json"], self.items["spot-help"][0]["content"]["json"])

    def test_spot_result_is_a_readable_table_with_unknowns_and_refresh_warning(self):
        item = self.items["spot-placement-result"][0]
        self.assertEqual(item["content"]["visualization"], "table")
        source = json.loads(item["content"]["query"])
        settings = source["transformers"][0]["settings"]
        self.assertIn("@.region=='{SpotRequest:$.region}'", settings["tablePath"])
        self.assertIn("@.sku=='{SpotRequest:$.sku}'", settings["tablePath"])
        self.assertIn("!@.availabilityZone", settings["tablePath"])
        self.assertIn("'zonal' && @.availabilityZone", settings["tablePath"])
        self.assertEqual([column["path"] for column in settings["columns"]],
                         ["$.region", "$.sku", "$.availabilityZone", "$.score", "$.isQuotaAvailable"])
        self.assertIn("Unknown", item["content"]["noDataMessage"])
        help_text = self.items["spot-help"][0]["content"]["json"]
        for fragment in ("not regular-VM capacity", "may repeat", "no shared cache", "15-30", "HTTP 429"):
            self.assertIn(fragment, help_text)
        self.assertNotIn("snapshot-input", self.items)

    def test_deployment_boundary_rejects_prearmed_or_ungated_spot_requests(self):
        for mutation in ("prearmed", "ungated"):
            workbook = json.loads(json.dumps(self.workbook))
            items = {item["name"]: item for item, _ in walk(workbook["items"])}
            if mutation == "prearmed":
                parameter = next(parameter for parameter in items["view-selection"]["content"]["parameters"]
                                 if parameter["name"] == "SpotRequest")
                parameter["value"] = '{"sku":"Standard_D2as_v5"}'
            else:
                items["spot-requested"].pop("conditionalVisibility")
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validation.validate_scoring_boundary(workbook)

    def test_single_workbook_resource_and_generated_files_match_source(self):
        saved = json.loads((builder.ROOT / "workbook" / "vm-capacity-checker.workbook").read_text(encoding="utf-8"))
        self.assertEqual(saved, self.workbook)
        template = json.loads((builder.ROOT / "workbook" / "azuredeploy.json").read_text(encoding="utf-8"))
        self.assertEqual(len(template["resources"]), 1)
        self.assertEqual(template["resources"][0]["type"], "microsoft.insights/workbooks")
        self.assertEqual(json.loads(template["resources"][0]["properties"]["serializedData"]), self.workbook)

    def test_names_and_parameter_ids_are_unique(self):
        nodes = list(walk(self.workbook["items"]))
        self.assertEqual(len(nodes), len(self.items))
        ids = [p["id"] for p in self.params.values()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_publication_name_links_and_default_scope(self):
        self.assertEqual(builder.TITLE, "Azure VM Capacity Checker")
        template = json.loads((builder.ROOT / "workbook" / "azuredeploy.json").read_text(encoding="utf-8"))
        self.assertEqual(template["parameters"]["workbookDisplayName"]["defaultValue"], builder.TITLE)
        readme = (builder.ROOT / "README.md").read_text(encoding="utf-8")
        self.assertTrue(readme.startswith("# " + builder.TITLE + "\n"))
        self.assertIn("workbook/vm-capacity-checker.workbook", readme)
        self.assertIn("https%3A%2F%2Fraw.githubusercontent.com%2Fcjasset%2FAzureStuff%2Fmain"
                      "%2Fworkbooks%2Fazure-vm-capacity-checker%2Fworkbook%2Fazuredeploy.json", readme)
        self.assertNotIn("unpublished local working copy", readme)
        for name in ("SubscriptionSelection", "Subscription", "Region", "Family", "Sku", "SpotRequest"):
            self.assertEqual(self.params[name]["value"], "", name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
