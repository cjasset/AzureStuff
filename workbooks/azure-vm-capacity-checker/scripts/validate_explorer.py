"""Run offline tests and optional read-only live ARG fixtures; never request placement scores."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from urllib.request import Request, urlopen

import build_workbook as builder
import placement_score as score

EVIDENCE = builder.ROOT / "evidence"


def azure(*args):
    executable = shutil.which("az")
    if not executable:
        raise RuntimeError("Azure CLI is required for --live validation.")
    result = subprocess.run([executable, *args, "--output", "json"], capture_output=True,
                            text=True, timeout=180, check=False)
    if result.returncode:
        raise RuntimeError(f"Azure read-only validation failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def expand(query, values):
    for name, value in values.items():
        query = query.replace("{" + name + ":escapejson}", json.dumps(str(value))[1:-1])
        query = query.replace("{" + name + ":json}", json.dumps(value))
    return query


def arm_get(url, subscription):
    request = Request(url, headers={"Authorization": "Bearer " + score.access_token(subscription)})
    with urlopen(request, timeout=90) as result:
        return json.load(result)


def graph(name, subscription, query):
    request_path = EVIDENCE / f"{name}-request.json"
    score.write_json(request_path, {
        "subscriptions": [subscription], "query": query,
        "options": {"resultFormat": "objectArray", "$top": 1000},
    })
    result = azure(
        "rest", "--method", "post", "--url",
        "https://management.azure.com/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01",
        "--body", "@" + str(request_path),
    )
    score.write_json(EVIDENCE / f"{name}-result.json", result)
    if result.get("resultTruncated") not in (False, "false"):
        raise RuntimeError(f"{name}: result truncated or truncation status missing.")
    return result["data"]


def assert_status(rows, expected, column="Status"):
    if len(rows) != 1 or rows[0][column] != expected:
        raise AssertionError(f"Expected {expected!r}; got {rows!r}")


def validate_scoring_boundary(workbook):
    records = []

    def visit(items, parents=()):
        for item in items:
            records.append((item, parents))
            visit(item.get("content", {}).get("items", []), parents + (item,))

    visit(workbook["items"])
    parameters = {parameter["name"]: parameter for item, _ in records
                  for parameter in item.get("content", {}).get("parameters", [])}
    request = parameters.get("SpotRequest", {})
    if request.get("value") != "" or not request.get("isGlobal") or not request.get("isHiddenWhenLocked"):
        raise ValueError("Spot scoring must start disarmed with a hidden, empty global captured request.")
    scoring = []
    for item, parents in records:
        content = item.get("content", {})
        for source in [content, *content.get("parameters", [])]:
            if source.get("queryType") != 12:
                continue
            endpoint = json.loads(source["query"])
            if "/placementScores/" not in endpoint["path"]:
                if endpoint["method"] not in ("GET", "GETARRAY"):
                    raise ValueError("Metadata sources must remain read-only.")
                continue
            if item.get("name") != "spot-placement-result" or source != content:
                raise ValueError("Placement calls may only appear in the explicit Spot result query.")
            if endpoint != json.loads(builder.spot_placement_source()):
                raise ValueError("Unexpected Spot scoring endpoint, payload or result transformation.")
            gate = {"parameterName": "SpotRequest", "comparison": "isNotEqualTo", "value": ""}
            if gate not in [parent.get("conditionalVisibility") for parent in parents]:
                raise ValueError("Spot scoring must be gated on a nonempty captured request.")
            scoring.append(endpoint)
    if len(scoring) != 1:
        raise ValueError("The workbook must contain exactly one explicitly gated Spot scoring source.")
    for parameter in parameters.values():
        if "spot-placement-result" in parameter.get("query", ""):
            raise ValueError("Parameters must not implicitly execute the scoring query through Merge.")


def validate_live(subscription):
    values = {
        "Subscription": subscription, "Region": "eastus", "Sku": "Standard_D2s_v5",
        "Family": "standardDSv5Family",
        "Zone": "Regional", "Count": "10", "Priority": "regular",
    }
    sku = {
        "resourceType": "virtualMachines", "name": values["Sku"], "family": "standardDSv5Family",
        "locations": ["eastus"], "locationInfo": [{"location": "eastus", "zones": ["1", "2", "3"]}],
        "capabilities": [{"name": "vCPUs", "value": "2"}], "restrictions": [],
    }
    outcomes = []
    for name, restrictions, zone, expected in (
        ("clear-regional", [], "Regional", "Not restricted - access only"),
        ("clear-zone", [], "1", "Not restricted - access only"),
        ("unadvertised-zone", [], "9", "Unknown - incomplete placement evidence"),
        ("blocked-region", [{"type": "Location", "values": ["eastus"], "reasonCode": "NotAvailableForSubscription"}],
         "Regional", "Restricted"),
        ("different-region", [{"type": "Location", "values": ["westus2"]}], "Regional", "Not restricted - access only"),
        ("blocked-zone", [{"type": "Zone", "restrictionInfo": {"locations": ["eastus"], "zones": ["1"]}}],
         "1", "Restricted"),
        ("other-zone", [{"type": "Zone", "restrictionInfo": {"locations": ["eastus"], "zones": ["2"]}}],
         "1", "Not restricted - access only"),
        ("unknown-zone-scope", [{"type": "Zone", "restrictionInfo": {"locations": ["eastus"]}}],
         "1", "Unknown - incomplete placement evidence"),
        ("conflicting-location-scope", [{"type": "Location", "values": ["westus2"],
                                        "restrictionInfo": {"locations": ["eastus"]}}],
         "Regional", "Unknown - incomplete placement evidence"),
    ):
        scoped = {**values, "Zone": zone, "SkuRecord": json.dumps({**sku, "restrictions": restrictions})}
        rows = graph("access-" + name, subscription, expand(builder.access_query(), scoped))
        assert_status(rows, expected)
        outcomes.append({"case": "access-" + name, "pass": True})

    for name, limit, usage, metric, expected, availability, priority in (
        ("at-boundary", 30, 10, "cores", "Sufficient - quota only", "Sufficient", "regular"),
        ("one-core-short", 29, 10, "cores", "Insufficient quota", "Partial", "regular"),
        ("one-core-remaining", 11, 10, "cores", "Insufficient quota", "Partial", "regular"),
        ("exhausted", 10, 10, "cores", "Insufficient quota", "None available", "regular"),
        ("zero-limit", 0, 0, "cores", "Insufficient quota", "None available", "regular"),
        ("overused", 9, 10, "cores", "Insufficient quota", "None available", "regular"),
        ("missing-metric", None, None, "absent", "Unknown - missing/ambiguous quota or SKU metadata", "Unknown", "regular"),
        ("duplicate-metric", 100, 0, "cores", "Unknown - missing/ambiguous quota or SKU metadata", "Unknown", "regular"),
        ("negative-usage", 30, -1, "cores", "Unknown - missing/ambiguous quota or SKU metadata", "Unknown", "regular"),
        ("negative-limit", -1, 0, "cores", "Unknown - missing/ambiguous quota or SKU metadata", "Unknown", "regular"),
        ("spot-boundary", 30, 10, "lowprioritycores", "Sufficient - quota only", "Sufficient", "spot"),
        ("spot-partial", 29, 10, "lowprioritycores", "Insufficient quota", "Partial", "spot"),
        ("spot-exhausted", 10, 10, "lowprioritycores", "Insufficient quota", "None available", "spot"),
        ("spot-missing", None, None, "absent", "Unknown - missing/ambiguous quota or SKU metadata", "Unknown", "spot"),
    ):
        query = expand(builder.quota_query(), {**values, "Priority": priority, "SkuRecord": json.dumps(sku)})
        start = query.index("    QuotaResources")
        end = query.index("\n) on Metric", start)
        fixture_rows = [{"Metric": metric, "QuotaLimit": limit, "Usage": usage}]
        if name == "duplicate-metric":
            fixture_rows *= 2
        fixture = builder.SEED + "| project Rows=dynamic(" + json.dumps(fixture_rows) + """)
| mv-expand Q=Rows
| project Metric=tostring(Q.Metric), QuotaLimit=tolong(Q.QuotaLimit), Usage=tolong(Q.Usage)
| summarize Records=count(), QuotaLimit=max(QuotaLimit), Usage=max(Usage) by Metric"""
        query = query[:start] + fixture + query[end:]
        rows = graph("quota-" + name, subscription, query)
        selected_metric = "lowprioritycores" if priority == "spot" else "cores"
        regional = [row for row in rows if row["Metric"] == selected_metric]
        assert_status(regional, expected)
        if regional[0]["QuotaAvailability"] != availability:
            raise AssertionError(f"{name}: expected availability {availability}; got {regional!r}")
        if name == "one-core-short" and regional[0]["Shortfall"] != 1:
            raise AssertionError("Quota shortfall must be exactly one vCPU.")
        if name == "at-boundary" and regional[0]["RequestedCores"] != 20:
            raise AssertionError("10 two-vCPU instances must request 20 vCPUs.")
        family = [row for row in rows if row["Metric"] != selected_metric]
        if priority == "regular":
            assert_status(family, "Unknown - missing/ambiguous quota or SKU metadata")
            if family[0]["QuotaAvailability"] != "Unknown":
                raise AssertionError("A missing family metric must be neutral Unknown, never green or red.")
        elif family:
            raise AssertionError("Spot quota must not use regular regional/family constraints.")
        outcomes.append({"case": "quota-" + name, "pass": True})

    live_skus = arm_get(
        f"https://management.azure.com/subscriptions/{subscription}/providers/Microsoft.Compute/skus"
        "?api-version=2021-07-01&$filter=location%20eq%20%27eastus%27", subscription)
    records = [row for row in live_skus["value"]
               if row.get("resourceType") == "virtualMachines" and row.get("name") == values["Sku"]]
    if len(records) != 1:
        raise AssertionError("Expected one real SKU record for the live query smoke test.")
    live_values = {**values, "SkuRecord": json.dumps(records[0])}
    for name, query in (("live-access", builder.access_query()), ("live-quota", builder.quota_query())):
        rows = graph(name, subscription, expand(query, live_values))
        if not rows or any("Status" not in row for row in rows):
            raise AssertionError(f"{name}: missing explicit status")
        outcomes.append({"case": name, "pass": True})
    locations = arm_get(
        f"https://management.azure.com/subscriptions/{subscription}/locations?api-version=2022-12-01",
        subscription)
    regions = [row for row in locations["value"] if row["name"] == "eastus"]
    score.write_json(EVIDENCE / "live-zone-mappings.json", regions)
    if len(regions) != 1:
        raise AssertionError("The chosen region must resolve unambiguously.")
    outcomes.append({"case": "live-zone-mappings", "pass": True})
    return outcomes


def main():
    global EVIDENCE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use the current Azure CLI subscription for read-only validation.")
    parser.add_argument("--evidence-dir", type=Path, default=EVIDENCE,
                        help="Directory for validation evidence; workspace labs use their own evidence folder.")
    args = parser.parse_args()
    EVIDENCE = args.evidence_dir.resolve()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    report_path = EVIDENCE / ("validation.json" if args.live else "offline-validation.json")
    builder.main()
    validate_scoring_boundary(builder.build())
    tests = unittest.defaultTestLoader.discover(str(builder.ROOT / "scripts"), pattern="test_explorer.py")
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    report = {
        "timestamp": score.stamp(score.utcnow()), "offlineTestsRun": result.testsRun,
        "offlinePassed": result.wasSuccessful(), "liveChecks": [],
        "placementApiCalls": 0, "deployed": False, "portalRenderingVerified": False,
    }
    if not result.wasSuccessful():
        score.write_json(report_path, report)
        raise SystemExit(1)
    if args.live:
        subscription = azure("account", "show")["id"]
        try:
            report["liveChecks"] = validate_live(subscription)
        except (RuntimeError, AssertionError, OSError, score.PlacementError) as error:
            report["liveError"] = str(error)
            score.write_json(report_path, report)
            raise
    report["workbookSha256"] = hashlib.sha256(
        (builder.ROOT / "workbook" / "vm-capacity-checker.workbook").read_bytes()).hexdigest()
    score.write_json(report_path, report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
