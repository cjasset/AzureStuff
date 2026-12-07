"""Build AzureStuff's standalone Azure VM Capacity Checker with the standard library."""

import json
from pathlib import Path
import uuid

ROOT = Path(__file__).resolve().parents[1]
TITLE = "Azure VM Capacity Checker"
SEED = "resourcecontainers\n| take 1\n| summarize Seed=count()\n"
ZONE_SUBSCRIPTIONS = "resourcecontainers\n| where type =~ 'microsoft.resources/subscriptions'\n"
ZONE_PAGE_SIZE = 20
ZONE_SCOPE_LIMIT = 20000
SPOT_THROTTLING_GUIDANCE = (
    "**Spot placement API throttling**\n\n"
    "Spot placement checks are subject to service rate limits and may fail with "
    "**HTTP 429 (Too Many Requests)**. If throttled, select **Clear placement result** "
    "to prevent refreshes from resubmitting the request. **Wait at least one hour before "
    "submitting another Spot placement check, or longer if the service specifies a longer "
    "`Retry-After` interval.** Avoid repeated retries or refreshing active results.\n\n"
    "The one-hour wait is conservative guidance for this workbook, not a published Microsoft "
    "throttle limit or a guarantee that throttling will have cleared."
)


def text(name, markdown):
    return {"type": 1, "name": name, "content": {"json": markdown}}


def parameter(name, kind=1, value="", **settings):
    if "query" in settings:
        settings.setdefault("timeContext", {"durationMs": 0})
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "vm-placement-explorer:" + name)),
        "version": "KqlParameterItem/1.0", "name": name, "type": kind, "value": value,
        **settings,
    }


def choice(name, label, options, value):
    return parameter(
        name, 2, value, label=label, isRequired=True,
        jsonData=json.dumps([{"value": key, "label": title} for key, title in options]),
    )


def parameters(name, values, style="pills"):
    item = {"type": 9, "name": name, "content": {
        "version": "KqlParameterItem/1.0", "style": style, "parameters": values,
    }}
    if style == "above":
        item.update(customWidth="100", styleSettings={"margin": "0", "padding": "4px 0"})
    return item


def group(name, selector, value, items, comparison="isEqualTo"):
    return {
        "type": 12, "name": name,
        "conditionalVisibility": {"parameterName": selector, "comparison": comparison, "value": value},
        "content": {"version": "NotebookGroup/1.0", "groupType": "editable", "items": items},
    }


def navigation():
    return {"type": 11, "name": "tabs", "content": {
        "version": "LinkItem/1.0", "style": "tabs", "links": [
            {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, "vm-placement-explorer:tab:" + key)),
             "cellValue": "View", "linkTarget": "parameter", "linkLabel": label,
             "subTarget": key, "preText": "", "style": "link"}
            for key, label in [("start", "Start"), ("zones", "Zone mappings"),
                               ("checks", "SKU, quota & placement")]
        ],
    }}


def arm(path, table, columns, method="GETARRAY", batch_disabled=False, data=None):
    return json.dumps({
        "version": "ARMEndpoint/1.0", "method": method, "path": path,
        "data": data, "headers": [], "urlParams": [], "batchDisabled": batch_disabled,
        "transformers": [{"type": "jsonpath", "settings": {
            "tablePath": table,
            "columns": [{"columnid": name, "path": field} for name, field in columns],
        }}],
    })


def query(name, title, source, kind=1):
    content = {
        "version": "KqlItem/1.0", "title": title, "queryType": kind, "query": source,
        "size": 1, "visualization": "table", "showExportToExcel": True,
        "exportToExcelOptions": "all",
        "noDataMessage": (
            "Unknown: no evidence returned. Check selection, permissions and query errors. "
            "An empty result is not a pass."
        ),
    }
    if kind == 1:
        content.update(resourceType="microsoft.resourcegraph/resources",
                       crossComponentResources=["{SubscriptionSelection}"])
    return {"type": 3, "name": name, "content": content}


def merge_record(name="SkuRecord", table="sku-evidence"):
    merge_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "vm-placement-explorer:" + table + "-record"))
    return parameter(name, isHiddenWhenLocked=True, queryType=7, query=json.dumps({
        "version": "Merge/1.0",
        "merges": [{"id": merge_id, "mergeType": "table", "leftTable": table}],
        "projectRename": [{
            "originalName": f"[{table}].{name}", "mergedName": name, "fromId": merge_id,
        }],
    }))


def subscription_query():
    return SEED + """| project RawSubscription="{SubscriptionSelection:escapejson}"
| extend value=tolower(extract('(?i)^(?:/subscriptions/)?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?$', 1, RawSubscription))
| project value"""


def family_query():
    return SEED + """| project Families=set_union(dynamic([{AvailableFamilies}]), dynamic([]))
| mv-expand Family=Families limit 2000
| extend value=tostring(Family)
| where isnotempty(value) and value != 'value::all'
| distinct value
| project value, label=value
| order by label asc"""


def zone_page_query():
    return ZONE_SUBSCRIPTIONS + f"""| summarize Total=count()
| where Total > 0
| extend PageCount=iff(Total > {ZONE_SCOPE_LIMIT}, 1, toint(ceiling(Total / {ZONE_PAGE_SIZE}.0)))
| mv-expand Page=range(0, PageCount-1, 1) limit 1000
| extend Page=tolong(Page)
| order by Page asc
| project value=iff(Total > {ZONE_SCOPE_LIMIT}, '-1', tostring(Page)),
    label=iff(Total > {ZONE_SCOPE_LIMIT}, 'Scope too large - select fewer subscriptions',
        strcat('Subscriptions ', tolong(Page)*{ZONE_PAGE_SIZE}+1, '-',
            min_of((tolong(Page)+1)*{ZONE_PAGE_SIZE}, Total), ' of ', Total))"""


def zone_scope_query():
    columns = [
        f"Slot{slot:02d}{suffix}=tostring(Batch[{slot}].{field})"
        for slot in range(ZONE_PAGE_SIZE)
        for suffix, field in (("Id", "id"), ("Name", "name"))
    ]
    return ZONE_SUBSCRIPTIONS + f"""| order by subscriptionId asc
| summarize Subscriptions=make_list(pack('id', subscriptionId, 'name', name), {ZONE_SCOPE_LIMIT}), Total=count()
| extend Page=toint("{{ZonePage:escapejson}}")
| extend Valid=Total > 0 and Total <= {ZONE_SCOPE_LIMIT} and isnotnull(Page)
    and Page >= 0 and Page*{ZONE_PAGE_SIZE} < Total
| extend Batch=iff(Valid,
    array_slice(Subscriptions, Page*{ZONE_PAGE_SIZE}, (Page+1)*{ZONE_PAGE_SIZE}-1), dynamic([]))
| project """ + ",\n    ".join(columns)


def zone_slot_parameters():
    result = []
    for slot in range(ZONE_PAGE_SIZE):
        for suffix in ("Id", "Name"):
            column = f"Slot{slot:02d}{suffix}"
            name = "Zone" + column
            merge_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "vm-placement-explorer:" + name))
            result.append(parameter(name, isHiddenWhenLocked=True, queryType=7, query=json.dumps({
                "version": "Merge/1.0",
                "merges": [{"id": merge_id, "mergeType": "table", "leftTable": "zone-page-scope"}],
                "projectRename": [{
                    "originalName": "[zone-page-scope]." + column, "mergedName": name, "fromId": merge_id,
                }],
            })))
    return result


def access_zone_query():
    return SEED + """| project Sku=parse_json(tostring(dynamic({SkuRecord:json})))
| extend Matches=tostring(Sku.name) =~ "{Sku:escapejson}"
    and tostring(Sku.family) =~ "{Family:escapejson}"
    and tostring(Sku.resourceType) =~ 'virtualMachines'
| extend Info=iff(array_length(Sku.locationInfo) > 0, Sku.locationInfo, dynamic([{}]))
| mv-expand Info limit 2000
| extend Zones=iff(Matches and tostring(Info.location) =~ "{Region:escapejson}"
    and isnotnull(array_length(Info.zones)), Info.zones, dynamic([]))
| extend Zones=array_concat(dynamic(['Regional']), Zones)
| mv-expand Zone=Zones limit 2000
| extend value=tostring(Zone)
| where isnotempty(value)
| distinct value
| extend label=iff(value == 'Regional', 'Regional (nonzonal)', strcat('Logical zone ', value)),
    Sort=iff(value == 'Regional', 0, 1)
| order by Sort asc, value asc
| project value, label"""


def zone_items():
    scoped_arg = {"queryType": 1, "resourceType": "microsoft.resourcegraph/resources",
                  "crossComponentResources": ["{ZoneSubscriptions}"]}
    region_query = arm(
        "/subscriptions/{ZoneAnchor}/locations?api-version=2022-12-01", "$.value",
        [("value", "$.name"), ("label", "$.displayName")], method="GET", batch_disabled=True)
    scope = query("zone-page-scope", "Subscription scope for the selected mapping batch", zone_scope_query())
    scope["content"]["crossComponentResources"] = ["{ZoneSubscriptions}"]
    scope["conditionalVisibility"] = {
        "parameterName": "View", "comparison": "isEqualTo", "value": "__zone_scope_data__",
    }
    tables = []
    for slot in range(ZONE_PAGE_SIZE):
        selected = f"ZoneSlot{slot:02d}Id"
        label = f"ZoneSlot{slot:02d}Name"
        table = query(
            f"zone-mappings-{slot:02d}", "{" + label + "} ({" + selected + "}) / {ZoneRegion}",
            arm("/subscriptions/{" + selected + "}/locations?api-version=2022-12-01",
                "$.value[?(@.name=='{ZoneRegion}')].availabilityZoneMappings[*]",
                [("LogicalZone", "$.logicalZone"), ("PhysicalZone", "$.physicalZone")],
                method="GET", batch_disabled=True), 12)
        table["conditionalVisibility"] = {
            "parameterName": selected, "comparison": "isNotEqualTo", "value": "",
        }
        tables.append(table)
    help_item = text("zone-help",
             "## Compare subscription zone mappings\n\n"
             "Choose one or more subscriptions, or **All**, then choose **one region**. "
             "All means subscriptions available to the current tenant/portal subscription filter, "
             "not subscriptions you cannot access. No VM inventory is required.\n\n"
             "Each page contains up to **20 subscriptions**, ordered by subscription ID, "
             "with a separate mapping table for each subscription. "
             "Use **Subscription batch** to view the remaining subscriptions. Each loaded page makes "
             "one read-only locations request per subscription; **no placement-score calls**. "
             "Changing the region reloads the selected batch, not every subscription.\n\n"
             "Each table lists every returned logical/physical zone pair, without assuming three zones. "
             "Empty mappings mean **Unknown / not returned**, not available capacity. "
             "A failed subscription request displays its query error; it is not silently omitted. "
             "Wait for scope and all subscription tables to finish updating after changing selectors. "
             "Physical zone IDs are not datacenter addresses. Mappings do not prove SKU access or capacity. "
             "Scopes above 20,000 subscriptions must be narrowed; they are not silently truncated.")
    return [
        parameters("zone-subscription-selector", [
            parameter("ZoneSubscriptions", 6, [], label="Subscriptions (one, several, or All)",
                      isRequired=True, multiSelect=True,
                      typeSettings={"additionalResourceOptions": ["value::all"], "showDefault": False}),
        ]),
        group("zone-subscriptions-selected", "ZoneSubscriptions", "", [
            parameters("zone-anchor", [
                parameter("ZoneAnchor", isHiddenWhenLocked=True,
                          query=ZONE_SUBSCRIPTIONS + "| top 1 by subscriptionId asc\n| project value=subscriptionId",
                          **scoped_arg),
            ]),
            group("zone-anchor-ready", "ZoneAnchor", "", [
                parameters("zone-region-selector", [
                    parameter("ZoneRegion", 2, label="Mapping region", isRequired=True,
                              multiSelect=False, queryType=12, query=region_query,
                              typeSettings={"additionalResourceOptions": [], "showDefault": False}),
                ]),
                group("zone-region-selected", "ZoneRegion", "", [
                    parameters("zone-batch-selector", [
                        parameter("ZonePage", 2, "0", label="Subscription batch (up to 20)",
                                  isRequired=True, multiSelect=False, query=zone_page_query(),
                                  typeSettings={"additionalResourceOptions": [], "showDefault": False},
                                  **scoped_arg),
                    ]),
                    help_item,
                    scope,
                    parameters("zone-slot-values", zone_slot_parameters()),
                    group("zone-batch-missing", "ZoneSlot00Id", "", [
                        text("zone-batch-error",
                             "Resolving the mapping batch. If no subscription tables appear, "
                             "check subscription scope, batch selection, "
                             "query errors and Resource Graph permissions. If the scope exceeds "
                             "20,000 subscriptions, select a smaller set. No mappings are implied."),
                    ]),
                    *tables,
                ], "isNotEqualTo"),
            ], "isNotEqualTo"),
        ], "isNotEqualTo"),
    ]


def sku_seed(regional=False):
    return SEED + """| project Sku=parse_json(tostring(dynamic({SkuRecord:json}))),
    CheckedSubscription="{Subscription:escapejson}", CheckedRegion=tolower("{Region:escapejson}"),
    CheckedSku="{Sku:escapejson}", CheckedZone=""" + ("'Regional'" if regional else '"{Zone:escapejson}"') + """
| extend RecordMatches=tostring(Sku.name) =~ CheckedSku
    and tostring(Sku.resourceType) =~ 'virtualMachines'
    and tostring(Sku.family) =~ "{Family:escapejson}" and isnotempty("{Family:escapejson}")
    and isnotempty(CheckedSubscription) and isnotempty(CheckedRegion) and isnotempty(CheckedSku),
    Regional=CheckedZone =~ 'Regional',
    RegionAdvertised=coalesce(array_index_of(parse_json(tolower(tostring(Sku.locations))), CheckedRegion) >= 0, false)
"""


def access_query():
    return access_evaluation(sku_seed())


def all_zone_access_query():
    seed = sku_seed(regional=True) + """| extend RegionRecord=parse_json(tostring(dynamic({RegionRecord:json})))
| extend MappingMatches=tostring(RegionRecord.name) =~ CheckedRegion
    and tostring(RegionRecord.id) =~ strcat('/subscriptions/', CheckedSubscription, '/locations/', CheckedRegion)
| extend Mappings=iff(MappingMatches and array_length(RegionRecord.availabilityZoneMappings) > 0,
        RegionRecord.availabilityZoneMappings, dynamic([{}])),
    Locations=iff(array_length(Sku.locationInfo) > 0, Sku.locationInfo, dynamic([{}]))
| mv-expand L=Locations limit 2000
| mv-expand M=Mappings limit 2000
| extend Candidates=set_union(dynamic(['Regional']),
    iff(RecordMatches and tostring(L.location) =~ CheckedRegion
        and isnotnull(array_length(L.zones)), L.zones, dynamic([])),
    iff(MappingMatches and isnotempty(tostring(M.logicalZone)),
        pack_array(tostring(M.logicalZone)), dynamic([])))
| mv-expand Candidate=Candidates limit 2000
| extend CheckedZone=tostring(Candidate)
| where isnotempty(CheckedZone)
| summarize by SkuText=tostring(Sku), CheckedSubscription, CheckedRegion, CheckedSku,
    CheckedZone, RecordMatches, RegionAdvertised
| extend Sku=parse_json(SkuText), Regional=CheckedZone =~ 'Regional'
"""
    return access_evaluation(seed) + """
| project AvailabilityZone=iff(CheckedZone =~ 'Regional', 'Regional (nonzonal)', CheckedZone),
    Restrictions=case(Status == 'Restricted', 'Restricted',
        Status == 'Not restricted - access only', 'Not restricted', 'Unknown'),
    AdvertisedBySku, Reason, ReasonCodes, NextStep, EvaluatedAt
| extend Sort=iff(AvailabilityZone == 'Regional (nonzonal)', 0, 1)
| order by Sort asc, AvailabilityZone asc
| project-away Sort"""


def access_evaluation(seed):
    return seed + """| extend Locations=iff(array_length(Sku.locationInfo) > 0, Sku.locationInfo, dynamic([{}]))
| mv-expand L=Locations limit 2000
| summarize ZonesAdvertised=countif(tostring(L.location) =~ CheckedRegion
    and array_index_of(L.zones, CheckedZone) >= 0)
    by SkuText=tostring(Sku), CheckedSubscription, CheckedRegion, CheckedSku, CheckedZone,
       RecordMatches, Regional, RegionAdvertised
| extend Sku=parse_json(SkuText)
| extend RestrictionsKnown=isnotnull(array_length(Sku.restrictions)) and array_length(Sku.restrictions) <= 2000,
    HasRestrictions=coalesce(array_length(Sku.restrictions) > 0, false)
| extend Rows=iff(HasRestrictions, Sku.restrictions, dynamic([{}]))
| mv-expand R=Rows limit 2000
| extend Kind=tostring(R.type), Info=parse_json(tolower(tostring(R.restrictionInfo.locations))),
    Values=parse_json(tolower(tostring(R['values']))), Zones=R.restrictionInfo.zones
| extend Scope=iff(array_length(Info) > 0, Info, iff(Kind =~ 'Location', Values, dynamic(null))),
    Conflict=coalesce(Kind =~ 'Location' and array_length(Info) > 0 and array_length(Values) > 0
        and ((array_index_of(Info, CheckedRegion) >= 0) != (array_index_of(Values, CheckedRegion) >= 0)), false),
    Malformed=Kind =~ 'Location' and (
        (isnotempty(tostring(R.restrictionInfo.locations)) and isnull(array_length(Info))) or
        (isnotempty(tostring(R['values'])) and isnull(array_length(Values))))
| extend ScopeKnown=coalesce(array_length(Scope) > 0, false),
    ScopeMatches=coalesce(array_index_of(Scope, CheckedRegion) >= 0, false),
    ZoneKnown=coalesce(array_length(Zones) > 0, false),
    ZoneMatches=coalesce(array_index_of(Zones, CheckedZone) >= 0, false)
| extend Blocked=HasRestrictions and ScopeKnown and ScopeMatches and not(Conflict) and not(Malformed)
        and (Kind =~ 'Location' or (Kind =~ 'Zone' and not(Regional) and ZoneKnown and ZoneMatches)),
    Uncertain=HasRestrictions and (Kind !in~ ('Location', 'Zone') or
        (Kind =~ 'Location' and (not(ScopeKnown) or Conflict or Malformed)) or
        (Kind =~ 'Zone' and not(Regional) and (not(ScopeKnown) or (ScopeMatches and not(ZoneKnown)))))
| summarize Blocks=countif(Blocked), Unknowns=countif(Uncertain),
    RegionBlocks=countif(Blocked and Kind =~ 'Location'),
    ZoneBlocks=countif(Blocked and Kind =~ 'Zone'),
    QuotaBlocks=countif(Blocked and tostring(R.reasonCode) =~ 'QuotaId'),
    ReasonCodes=make_set_if(tostring(R.reasonCode), Blocked, 20)
    by CheckedSubscription, CheckedRegion, CheckedSku, CheckedZone,
       RecordMatches, Regional, RegionAdvertised, RestrictionsKnown, ZonesAdvertised
| extend Status=case(not(RecordMatches), 'Unknown - no matching SKU',
    Blocks > 0, 'Restricted',
    not(RegionAdvertised) or not(RestrictionsKnown) or Unknowns > 0
        or (not(Regional) and ZonesAdvertised == 0), 'Unknown - incomplete placement evidence',
    'Not restricted - access only')
| extend Reason=case(not(RecordMatches), 'No matching SKU record was returned for the current selection.',
    RegionBlocks > 0, 'A subscription-level region restriction applies to this SKU.',
    ZoneBlocks > 0, 'A subscription-level restriction applies to this SKU in this availability zone.',
    not(RegionAdvertised), 'This region is not advertised by the selected SKU record.',
    not(RestrictionsKnown) or Unknowns > 0, 'Restriction information is missing or cannot be safely interpreted.',
    not(Regional) and ZonesAdvertised == 0, 'This availability zone is not advertised by the selected SKU record.',
    'No applicable region or zone access restriction was returned.'),
    AdvertisedBySku=iff(not(RecordMatches), 'Unknown',
        iff(Regional, iff(RegionAdvertised, 'Yes - regional', 'No'), iff(ZonesAdvertised > 0, 'Yes', 'No'))),
    ReasonCodes=strcat_array(ReasonCodes, ', '),
    NextStep=case(QuotaBlocks > 0, 'Review quota and request an increase.',
    Blocks > 0, 'Request subscription-specific SKU region/zone access through Azure support.',
    Status startswith 'Unknown', 'Check the raw record, API errors, zone selection and permissions.',
    'Continue with quota, Azure Policy and placement checks; this is not capacity approval.'),
    EvaluatedAt=now()
| project CheckedSubscription, CheckedRegion, CheckedSku, CheckedZone, Status, AdvertisedBySku,
    Reason, ReasonCodes, NextStep, EvaluatedAt"""


def quota_query():
    return sku_seed(regional=True) + """| extend Caps=iff(array_length(Sku.capabilities) > 0, Sku.capabilities, dynamic([{}]))
| mv-expand C=Caps limit 2000
| summarize CoreEntries=countif(tostring(C.name) =~ 'vCPUs'),
    Cores=max(iff(tostring(C.name) =~ 'vCPUs', tolong(C.value), tolong('')))
    by Family=tolower(tostring(Sku.family)), CheckedSubscription, CheckedRegion, CheckedSku, RecordMatches
| extend Count=tolong("{Count:escapejson}"), Priority="{Priority:escapejson}"
| extend Demand=Cores * Count,
    Metrics=iff(Priority == 'spot', pack_array('lowprioritycores'), pack_array('cores', Family))
| mv-expand Metric=Metrics
| extend Metric=tostring(Metric)
| join kind=leftouter (
    QuotaResources
    | where type =~ 'microsoft.compute/locations/usages'
    | where subscriptionId =~ "{Subscription:escapejson}" and location =~ "{Region:escapejson}"
    | mv-expand Q=properties.value limit 2000
    | project Metric=tolower(tostring(Q.name.value)), QuotaLimit=tolong(Q['limit']), Usage=tolong(Q.currentValue)
    | summarize Records=count(), QuotaLimit=max(QuotaLimit), Usage=max(Usage) by Metric
) on Metric
| extend Remaining=QuotaLimit - Usage,
    Known=coalesce(RecordMatches and CoreEntries == 1 and Cores > 0 and Count > 0 and Count <= 2147483647
        and isnotempty(Family) and Records == 1 and isnotnull(QuotaLimit) and isnotnull(Usage)
        and QuotaLimit >= 0 and Usage >= 0, false)
| extend Status=case(not(Known), 'Unknown - missing/ambiguous quota or SKU metadata',
        Remaining < Demand, 'Insufficient quota', 'Sufficient - quota only'),
    QuotaAvailability=case(not(Known), 'Unknown', Remaining >= Demand, 'Sufficient',
        Remaining > 0, 'Partial', 'None available'),
    Shortfall=iff(Known, max_of(Demand - Remaining, tolong(0)), tolong('')),
    RequestedCores=iff(CoreEntries == 1 and Cores > 0 and Count > 0, Demand, tolong('')),
    Evidence='Indexed Azure Resource Graph quota; may lag live usage. Regional quota, not per-zone capacity.',
    EvaluatedAt=now()
| project QuotaAvailability, CheckedSubscription, CheckedRegion, CheckedSku, Priority, Metric, Count, Cores,
    RequestedCores, QuotaLimit, Usage, Remaining, Shortfall, Status, Evidence, EvaluatedAt"""


def spot_check_actions():
    notice = text("spot-throttling-notice", SPOT_THROTTLING_GUIDANCE)
    notice["content"]["style"] = "warning"
    actions = [text("spot-check-heading", "### Run a Spot placement check"), notice]
    for scope, zonal in (("regional", False), ("zonal", True)):
        captured = json.dumps({
            "subscriptionId": "{Subscription}", "region": "{Region}", "sku": "{Sku}",
            "count": "{Count}", "scope": scope, "zonal": zonal,
        })
        actions.append(group("spot-action-" + scope, "ScoreScope", scope, [{
            "type": 11, "name": "spot-check-" + scope,
            "styleSettings": {"padding": "12px 0"},
            "content": {
                "version": "LinkItem/1.0", "style": "paragraph", "links": [{
                    "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "vm-placement-explorer:spot-check:" + scope)),
                    "cellValue": "SpotRequest", "linkTarget": "parameter",
                    "linkLabel": "Check Spot placement - " + scope,
                    "subTarget": captured, "style": "primary",
                }],
            },
        }]))
    return group("spot-check-actions", "Sku", "", actions, "isNotEqualTo")


def spot_placement_source():
    return arm(
        "/subscriptions/{SpotRequest:$.subscriptionId}/providers/Microsoft.Compute/"
        "locations/{SpotRequest:$.region}/placementScores/spot/generate?api-version=2025-06-05",
        "$.placementScores[?(@.region=='{SpotRequest:$.region}' && @.sku=='{SpotRequest:$.sku}'"
        " && (('{SpotRequest:$.scope}'=='zonal' && @.availabilityZone)"
        " || ('{SpotRequest:$.scope}'=='regional' && !@.availabilityZone)))]",
        [("Region", "$.region"), ("Sku", "$.sku"), ("LogicalZone", "$.availabilityZone"),
         ("SpotScore", "$.score"), ("SpotQuotaHint", "$.isQuotaAvailable")],
        method="POST", batch_disabled=True,
        data='{"desiredLocations":["{SpotRequest:$.region}"],'
             '"desiredSizes":[{"sku":"{SpotRequest:$.sku}"}],'
             '"desiredCount":{SpotRequest:$.count},"availabilityZones":{SpotRequest:$.zonal}}',
    )


def spot_result_items():
    result = query("spot-placement-result", "Spot placement likelihood - backup signal only", spot_placement_source(), 12)
    result["content"]["noDataMessage"] = (
        "Unknown: the API returned no matching scores for the captured SKU, region and regional/zonal scope. "
        "This is not a Low score or evidence of available capacity. Inspect API/query errors."
    )
    result["content"]["gridSettings"] = {
        "formatters": [{
            "columnMatch": "SpotScore", "formatter": 18,
            "formatOptions": {"thresholdsOptions": "colors", "thresholdsGrid": [
                {"operator": "==", "thresholdValue": status, "representation": color, "text": "{0}{1}"}
                for status, color in (("High", "green"), ("Medium", "orange"), ("Low", "red"))
            ] + [
                {"operator": "==", "thresholdValue": status, "representation": color, "text": label}
                for status, color, label in (
                    ("InsufficientQuota", "red", "Insufficient quota"),
                    ("RestrictedSkuNotAvailable", "red", "SKU restricted"),
                    ("DataNotFoundOrStale", "orange", "Unknown - missing/stale data"))
            ] + [{"operator": "Default", "representation": "orange", "text": "Unknown / {0}{1}"}]},
        }],
        "labelSettings": [
            {"columnId": "LogicalZone", "label": "Logical AZ (blank = nonzonal)"},
            {"columnId": "SpotScore", "label": "Spot allocation likelihood / API status"},
            {"columnId": "SpotQuotaHint", "label": "Spot API quota hint (not the quota check)"},
        ],
    }
    return [
        text("spot-help",
             "## Placement likelihood: explicit Spot check\n\n"
             "Choose the subscription, region, VM family/SKU, instance count and **Spot scope** "
             "above, then select **Check Spot placement**. No scripts or JSON paste are needed. "
             "The button captures that configuration; changing dropdowns does not submit a new score request.\n\n"
             "**Spot is a backup signal only, not regular-VM capacity or protection from eviction.** "
             "The quota-type dropdown controls the separate quota check; this action always calls Spot. "
             "No regular-placement calls, automatic fallback, polling or application-level retries are configured.\n\n"
             "**Refresh warning:** refreshing or reopening active results may repeat the captured POST. "
             "Use **Clear placement result** to disarm future refreshes; this does not cancel an in-flight call. "
             "Clear before saving/sharing the workbook. There is no shared cache or enforced cooldown. "
             "Microsoft recommends reusing identical Spot results for 15-30 minutes; this is caching guidance, "
             "not a documented one-call-per-30-minutes limit. Avoid repeatedly checking the same configuration. "
             "\n\n" + SPOT_THROTTLING_GUIDANCE + "\n\n"
             "Zonal count is evaluated independently in each returned zone. Scores are point-in-time "
             "likelihoods, never reserved capacity. Missing/stale data, empty results and API errors are "
             "**Unknown**, not deployment approval. The caller needs Compute Recommendations Role."),
        group("spot-not-requested", "SpotRequest", "", [
            text("spot-not-requested-message",
                 "**Not requested.** Select **Check Spot placement** above to submit one selected configuration."),
        ]),
        group("spot-requested", "SpotRequest", "", [
            text("spot-captured-scope",
                 "### Captured Spot request\n\n"
                 "**Subscription:** {SpotRequest:$.subscriptionId} | **Region:** {SpotRequest:$.region} | "
                 "**SKU:** {SpotRequest:$.sku} | **Instances:** {SpotRequest:$.count} | "
                 "**Scope:** {SpotRequest:$.scope}\n\n"
                 "These are the last explicitly requested values, not necessarily the current dropdown values. "
                 "Refreshing active results can repeat this request."),
            {"type": 11, "name": "spot-clear", "content": {
                "version": "LinkItem/1.0", "style": "paragraph", "links": [{
                    "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "vm-placement-explorer:spot-clear")),
                    "cellValue": "SpotRequest", "linkTarget": "parameter",
                    "linkLabel": "Clear placement result", "subTarget": "", "style": "secondary",
                }],
            }},
            result,
        ], "isNotEqualTo"),
    ]


def build():
    locations = "/subscriptions/{Subscription}/locations?api-version=2022-12-01"
    region_query = arm(locations, "$.value", [("value", "$.name"), ("label", "$.displayName")],
                       method="GET", batch_disabled=True)
    sku_path = ("/subscriptions/{Subscription}/providers/Microsoft.Compute/skus"
                "?api-version=2021-07-01&$filter=location eq '{Region}'")
    family_candidates = arm(
        sku_path, "$[?(@.resourceType=='virtualMachines' && @.family)]",
        [("value", "$.family"), ("label", "$.family")])
    sku_options = arm(
        sku_path, "$[?(@.resourceType=='virtualMachines' && @.family=='{Family}')]",
        [("value", "$.name"), ("label", "$.name")])
    sku_query = arm(
        sku_path,
        "$[?(@.resourceType=='virtualMachines' && @.name=='{Sku}')]",
        [("SkuRecord", "$"), ("Sku", "$.name"), ("Family", "$.family"),
         ("LocationsAndZones", "$.locationInfo"), ("Restrictions", "$.restrictions"),
         ("Capabilities", "$.capabilities")],
    )
    raw_sku = query("sku-evidence", "Advanced: raw subscription-specific SKU metadata", sku_query, 12)
    raw_region = query(
        "sku-region-evidence", "Advanced: region zone-mapping metadata",
        arm(locations, "$.value[?(@.name=='{Region}')]", [("RegionRecord", "$")],
            method="GET", batch_disabled=True), 12)
    for source in (raw_sku, raw_region):
        source["conditionalVisibility"] = {
            "parameterName": "SkuEvidenceView", "comparison": "isEqualTo", "value": "raw",
        }
    zone_access = query("sku-access-by-zone", "SKU access by AZ / {Sku} / {Region}", all_zone_access_query())
    zone_access["content"]["gridSettings"] = {
        "formatters": [{
            "columnMatch": "Restrictions", "formatter": 18,
            "formatOptions": {"thresholdsOptions": "colors", "thresholdsGrid": [
                {"operator": "==", "thresholdValue": status, "representation": color, "text": "{0}{1}"}
                for status, color in (("Restricted", "red"), ("Not restricted", "green"), ("Unknown", "orange"))
            ] + [{"operator": "Default", "representation": "orange", "text": "Unknown"}]},
        }],
        "labelSettings": [{"columnId": column, "label": label} for column, label in (
            ("AvailabilityZone", "Availability zone"), ("Restrictions", "Access restriction"),
            ("AdvertisedBySku", "Advertised by SKU"), ("ReasonCodes", "Restriction reason codes"),
            ("NextStep", "Next step"), ("EvaluatedAt", "Checked at"))],
    }
    quota = query("quota", "Regional quota headroom for additional instances", quota_query())
    quota["content"]["gridSettings"] = {
        "formatters": [{
            "columnMatch": "QuotaAvailability", "formatter": 18,
            "formatOptions": {"thresholdsOptions": "colors", "thresholdsGrid": [
                {"operator": "==", "thresholdValue": status, "representation": color, "text": "{0}{1}"}
                for status, color in (("Sufficient", "green"), ("Partial", "yellow"),
                                      ("None available", "red"), ("Unknown", "gray"))
            ] + [{"operator": "Default", "representation": "gray", "text": "Unknown"}]},
        }],
        "labelSettings": [{"columnId": column, "label": label} for column, label in (
            ("QuotaAvailability", "Quota check"), ("Metric", "Quota metric"),
            ("Count", "Additional VMs"), ("Cores", "vCPUs per VM"),
            ("RequestedCores", "Requested vCPUs"), ("QuotaLimit", "vCPU limit"),
            ("Usage", "Current vCPU usage"), ("Remaining", "Remaining vCPUs"),
            ("Shortfall", "vCPU shortfall"), ("EvaluatedAt", "Checked at"))],
    }
    checks = [
        parameters("vm-selectors", [
            parameter("AvailableFamilies", 2, ["value::all"], isHiddenWhenLocked=True,
                      multiSelect=True, quote='"', delimiter=",", defaultValue="value::all",
                      queryType=12, query=family_candidates,
                      typeSettings={"additionalResourceOptions": ["value::all"], "showDefault": False}),
            parameter("Family", 2, label="VM family", isRequired=True, multiSelect=False,
                      queryType=1, query=family_query(), resourceType="microsoft.resourcegraph/resources",
                      crossComponentResources=["{SubscriptionSelection}"],
                      typeSettings={"additionalResourceOptions": [], "showDefault": False}),
            parameter("Sku", 2, label="VM SKU", isRequired=True, multiSelect=False,
                      queryType=12, query=sku_options,
                      typeSettings={"additionalResourceOptions": [], "showDefault": False}),
        ], style="above"),
        parameters("check-inputs", [
            choice("Count", "Additional VMs",
                   [(str(count), str(count)) for count in [1, *range(10, 101, 10)]], "1"),
            choice("Priority", "Quota type", [
                ("regular", "Regular VMs"), ("spot", "Spot VMs")], "regular"),
            choice("ScoreScope", "Spot scope", [
                ("regional", "Regional (nonzonal)"), ("zonal", "Zonal (per-zone count)")], "regional"),
            choice("SkuEvidenceView", "Evidence display", [
                ("summary", "Tables only"), ("raw", "Tables + raw metadata")], "summary"),
        ], style="above"),
        group("selected-family", "Family", "", [
        spot_check_actions(),
        text("check-caveats",
             "## SKU access and quota\n\nChoose a **VM family**, then choose a **VM SKU** from that family "
             "in the selected subscription and region. Family values are the Compute/quota family IDs. "
             "Restricted SKUs remain selectable so you can inspect their access restrictions; "
             "appearing in either list is **not** deployment approval. "
             "If a list is empty or fails to load, check the selection and API/query errors; "
             "empty lists are not evidence of access or available capacity.\n\n"
             "**Additional instances** means new allocation, with no credit for existing VMs. "
             "Regular VMs must pass **both** regional-total and family quota. "
             "Spot uses its regional Spot vCPU quota. Quota is regional, not per-zone physical capacity. "
             "**Quota colors:** green = remaining vCPUs cover the full request; yellow = some remain "
             "but not enough; red = none remain; gray = evidence is missing or ambiguous. "
             "Both regular quota rows must be green to cover the request; one green row is not enough.\n\n"
             "Wait for the SKU record and summaries to finish updating after changing subscription, region or SKU. "
             "Failures, missing data and empty results are **Unknown**, not approval. "
             "No check here validates Azure Policy or your complete deployment configuration."),
        group("selected-sku", "Sku", "", [
            raw_sku,
            raw_region,
            parameters("sku-record", [merge_record(), merge_record("RegionRecord", "sku-region-evidence")]),
            text("az-access-help",
                 "### Access restrictions by availability zone\n\n"
                 "The table lists **Regional (nonzonal)** plus logical AZs from this subscription's region "
                 "mappings and the selected SKU's advertised zones. **Restricted** means an applicable "
                 "restriction was returned; **Not restricted** means no applicable access restriction was "
                 "returned, **not** a capacity guarantee. Missing, mismatched or ambiguous evidence is "
                 "**Unknown**. A region-wide restriction applies to every AZ. "
                 "Quota is shown separately below because quota is regional, not per-AZ.\n\n"
                 "JSON is hidden by default. Choose **Tables + raw metadata** only for troubleshooting."),
            group("sku-record-pending", "SkuRecord", "", [
                text("sku-record-warning",
                     "**Unknown - SKU metadata has not reached the summaries.** "
                     "Wait for loading to finish. If this persists, choose **Tables + raw metadata** "
                     "and inspect the SKU query and its errors. A populated raw query with no summary "
                     "indicates a record-binding problem, not an access restriction or approval."),
            ]),
            group("sku-record-ready", "SkuRecord", "", [
                group("region-record-pending", "RegionRecord", "", [
                    text("region-record-warning",
                         "**Unknown - region metadata has not reached the AZ summary.** "
                         "Wait for loading to finish. If this persists, choose **Tables + raw metadata** "
                         "and inspect the region query and its errors. No AZ conclusion is available."),
                ]),
                group("region-record-ready", "RegionRecord", "", [zone_access], "isNotEqualTo"),
                quota,
            ], "isNotEqualTo"),
        ], "isNotEqualTo"),
        ], "isNotEqualTo"),
    ]
    return {
        "version": "Notebook/1.0",
        "$schema": "https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json",
        "items": [
            text("intro",
                 "# " + TITLE + "\n\n"
                 "Explore subscription-specific **zone mappings, SKU access, quota and placement likelihood** "
                 "without deploying VMs. These are separate signals, not a combined deployment approval.\n\n"
                 "**Start:** choose a tab. Zone mappings has an independent subscription/region scope; "
                 "SKU, quota and placement checks remain single-subscription. No mapping grid is "
                 "rendered on opening. Spot scoring requires an explicit check; refreshing active results "
                 "may repeat the captured request."),
            parameters("view-selection", [
                parameter("View", value="start", isHiddenWhenLocked=True),
                parameter("SpotRequest", isHiddenWhenLocked=True, isGlobal=True),
            ]),
            navigation(),
            group("zone-view", "View", "zones", zone_items()),
            group("checks-view", "View", "checks", [
            parameters("scope", [
                parameter("SubscriptionSelection", 6, label="Subscription", isRequired=True, multiSelect=False,
                          typeSettings={"additionalResourceOptions": [], "showDefault": False}),
                    parameter("Subscription", value="", isHiddenWhenLocked=True,
                              queryType=1, query=subscription_query(),
                              resourceType="microsoft.resourcegraph/resources",
                              crossComponentResources=["{SubscriptionSelection}"]),
                    parameter("Region", 2, label="Region", isRequired=True,
                              multiSelect=False, queryType=12, query=region_query,
                              typeSettings={"additionalResourceOptions": [], "showDefault": False}),
            ], style="above"),
            group("subscription-selected", "SubscriptionSelection", "", [
                group("subscription-unresolved", "Subscription", "", [
                    text("subscription-error",
                         "Resolving the selected subscription to its GUID. If this message remains, "
                         "reselect the subscription and check the subscription query/Resource Graph permissions. "
                         "No region, SKU or quota request is sent until the subscription is resolved."),
                ]),
                group("subscription-resolved", "Subscription", "", [
                group("region-selected", "Region", "", [
                    *checks,
                ], "isNotEqualTo"),
                ], "isNotEqualTo"),
            ], "isNotEqualTo"),
            *spot_result_items(),
            ]),
            text("references",
                 "## Sources, permissions and limits\n\n"
                 "- [Subscription location / zone mappings](https://learn.microsoft.com/en-us/rest/api/resources/"
                 "subscriptions/list-locations?view=rest-resources-2022-12-01)\n"
                 "- [Compute SKU access](https://learn.microsoft.com/en-us/rest/api/compute/resource-skus/list)"
                 " - subscription Reader or equivalent read permissions.\n"
                 "- [VM quota](https://learn.microsoft.com/en-us/azure/virtual-machines/quotas)"
                 " - indexed `QuotaResources` may lag or be missing; validate material decisions with Azure Quotas.\n"
                 "- [Regular placement scoring](https://learn.microsoft.com/en-us/azure/virtual-machines/compute-placement-score)"
                 " - approved subscription access and recommendation permissions; API version "
                 "`2026-10-05-preview`. Current guidance describes production support but restricted access.\n"
                 "- [Spot placement scoring](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/spot-placement-score)"
                 " - Compute Recommendations Role; API version `2025-06-05`.\n\n"
                 "Scores are point-in-time recommendations, never reserved capacity. Microsoft recommends "
                 "caching identical Spot configurations for 15-30 minutes; this workbook does not enforce "
                 "a persistent cache or shared cooldown. A documented numeric regular-placement throttle "
                 "has not been established here, and this workbook does not call regular scoring."),
        ],
    }


def main():
    workbook = build()
    directory = ROOT / "workbook"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "vm-capacity-checker.workbook").write_text(
        json.dumps(workbook, indent=2) + "\n", encoding="utf-8")
    template = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {
            "workbookDisplayName": {"type": "string", "defaultValue": TITLE},
            "workbookId": {"type": "string", "defaultValue": "[newGuid()]"},
        },
        "resources": [{
            "name": "[parameters('workbookId')]", "type": "microsoft.insights/workbooks",
            "location": "[resourceGroup().location]", "apiVersion": "2022-04-01", "kind": "shared",
            "properties": {
                "displayName": "[parameters('workbookDisplayName')]",
                "serializedData": json.dumps(workbook, separators=(",", ":")),
                "version": "1.0", "category": "workbook", "sourceId": "Azure Monitor",
            },
        }],
    }
    (directory / "azuredeploy.json").write_text(json.dumps(template, indent=2) + "\n", encoding="utf-8")
    print(f"Built workbook and one-resource ARM template in {directory}")


if __name__ == "__main__":
    main()
