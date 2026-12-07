# Azure VM Capacity Checker

A standalone Azure Monitor workbook for subscription-specific zone mappings,
VM SKU restrictions, quota headroom and explicitly requested Spot placement scores.
It does not depend on the retirement workbook or on finding existing VMs.

**A successful check is not a capacity reservation or deployment guarantee.**
SKU access, regional quota and point-in-time Spot placement likelihood are
separate signals; none replaces workload validation or an actual deployment.

[![Deploy to Azure](https://aka.ms/deploytoazurebutton)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2Fcjasset%2FAzureStuff%2Fmain%2Fworkbooks%2Fazure-vm-capacity-checker%2Fworkbook%2Fazuredeploy.json)

[Download workbook JSON](https://raw.githubusercontent.com/cjasset/AzureStuff/main/workbooks/azure-vm-capacity-checker/workbook/vm-capacity-checker.workbook)
| [Download ARM template](https://raw.githubusercontent.com/cjasset/AzureStuff/main/workbooks/azure-vm-capacity-checker/workbook/azuredeploy.json)

## Open or deploy

1. Select **Deploy to Azure**, choose a subscription/resource group and deploy.
   No local build is required. Maintainers can regenerate the published artifacts
   with `python .\scripts\build_workbook.py` from this workbook project folder.
2. In Azure Monitor > Workbooks > New > Advanced Editor, replace the gallery
   template JSON with [the generated workbook](workbook/vm-capacity-checker.workbook),
   then Apply. Alternatively, deploy [the ARM template](workbook/azuredeploy.json)
   to an explicitly selected resource group. It creates **one workbook only**.
3. Choose the **Zone mappings** or **SKU, quota & placement** tab. Each tab has
   independent scope controls. Start does not render a mappings grid.
   All selectable dropdowns are grouped at the top of their tab, before help and
   results. Checks use three compact rows with standard labels above the controls:
   Subscription + Region; VM family + VM SKU; Additional VMs + Quota type +
   Spot scope + Evidence display. Controls wrap on narrower screens.
   Native parameter dependencies resolve subscription normalization and cascading
   family/SKU options within their respective rows.
   The mappings order is Subscriptions, Mapping region, Subscription batch.

There is no backend, ingestion pipeline or recurring score collection. Azure
credentials and customer data are not embedded in the distributed workbook.
Clear active Spot requests before saving/sharing the workbook.
No Azure resources are deployed by the build or test scripts.

## Zone mappings, access and quota

- The separate **Zone mappings** tab accepts one subscription, several, or **All**
  through the native subscription picker, and requires **one region** before rows
  render. All respects the current tenant/portal subscription filter; it does not
  imply access to every subscription in an organization. No VM inventory is needed.
- Each subscription has its own mapping table, headed by subscription name/GUID.
  Tables list all returned logical/physical zone pairs, without assuming three
  zones. Empty mappings are Unknown / not returned, not evidence of access or
  capacity. Request failures remain visible on the affected query. Physical zone
  IDs are not datacenter addresses.
- **Subscription batch** pages through the entire selected scope in groups of
  **20**, ordered by subscription ID. Each page makes a direct, resource-scoped
  locations GET per populated subscription slot. There are no tenant-root `/batch`
  requests: that endpoint works directly in Azure but is rejected by Workbooks'
  ARM data source. One shared ARG query resolves the page; local Merge parameters
  reuse its IDs/names without extra ARG calls per slot. Unused or invalid slots
  are explicitly cleared and do not send ARM requests. The region picker uses
  the first subscription's locations list. Changing region reloads only the selected
  batch, never every batch. Scopes above 20,000 subscriptions must be narrowed;
  they return an explicit scope warning rather than silently truncating.
- Region dropdowns use direct, unbatched ARM GET requests, parsing the locations
  API's `value` array explicitly. No selector calls a placement-score API.
  Query-backed parameters have an explicit time context. In the single-subscription
  checks tab, a hidden ARG parameter normalizes the native
  subscription picker's `/subscriptions/<guid>` resource path to a bare GUID
  once, before ARM paths, quota filters and captured placement requests use it. It also
  accepts a bare GUID; malformed selections block downstream requests with an
  explicit message. Resource Graph queries retain the native subscription picker
  as their resource scope, not the normalized text GUID. No existing VM inventory
  is required.
- Choose a **VM family**, then a **VM SKU** from that family. The single-select
  SKU control immediately follows the family control, before instance count,
  deployment type or explanatory text. The
  dropdowns use paginated Compute SKU metadata for the selected subscription and
  region, not existing VM inventory or a static catalogue. Families are distinct
  Compute/quota family IDs. The family candidates refresh when subscription/region
  changes; the SKU list is filtered by family. Workbooks drops selections that are
  absent from refreshed options. Access/quota additionally reject a stale SKU whose
  family does not match the current family selection.
- Restricted SKUs remain in the dropdown so their access restrictions can be
  investigated. A listed family/SKU does not imply access, quota or capacity.
  Empty/error lists require investigation, not a green result. Dropdown changes
  only read metadata; they never request placement scores.
- **SKU access by AZ** is a customer-readable table, not a JSON grid. It includes
  Regional (nonzonal) plus the distinct AZs returned by the subscription's region
  mappings or advertised by the selected SKU. Each row shows **Restricted** (red),
  **Not restricted** (green), or **Unknown** (amber), whether the SKU advertises
  that placement, a plain-language explanation, readable restriction reason codes,
  and a next step. A region-wide restriction applies to every AZ; zonal
  restrictions apply only to their matching zones. Not restricted means access
  metadata is clear, **not** that physical capacity is available.
- The AZ table uses a conservative restriction evaluator. Mapped AZs not
  advertised by the SKU are Unknown unless an explicit
  restriction applies. Missing/ambiguous restrictions or a stale SKU/family cannot
  become a green result. Stale region mappings cannot introduce AZs from another
  subscription or region. AZs are not hard-coded to 1-3; if both sources lack zone
  information, no zones are invented. An unlisted AZ is not evidence of access.
- The all-AZ table replaces the redundant **Selected-scope detail** control and
  table. It always includes Regional (nonzonal) and all returned AZs; Regional
  does not mean every zone. **Spot scope** configures the next explicit
  Spot request only; Zonal does not choose one AZ or filter SKU access.
- Every customer selection control is a dropdown. Additional VMs offers
  **1, 10, 20, ..., 100**. Placement uses explicit Check/Clear action buttons;
  no snapshot paste box or external script is required.
- Raw SKU/region JSON is hidden by default. Choose **Evidence display > Tables +
  raw metadata** only for troubleshooting. The region metadata read
  is a resource-scoped locations GET; it does not request placement scores.
  Hidden SKU/region text parameters start empty and obtain their values from
  local Merge queries, following the working mapping-slot pattern; no literal
  `{}` record is saved as a preselected value. Until records bind, explicit
  Unknown/loading messages replace dependent summaries rather than running
  queries with unset parameters. Quota requires the SKU record only; the AZ
  table also requires the region record. The explicit Spot check remains independent.
  Wait for all results to update after changing scope. A failed SKU API, missing SKU,
  ambiguous restriction or unadvertised placement is Unknown, not permission to deploy.
- Quota uses Azure Resource Graph's built-in `QuotaResources` index, which can lag
  or be absent. Regular VMs must meet **both regional-total and family vCPU
  headroom**. Spot uses regional Spot vCPU quota (`lowPriorityCores`). Missing or
  duplicate metrics are Unknown. No customer Log Analytics tables are needed.
  Quota remains a separate numeric table with labeled vCPU limit, current usage,
  requested vCPUs, remaining vCPUs and shortfall; it is not duplicated as zonal quota.
  Its leading **Quota check** column is green/Sufficient when remaining vCPUs
  cover the full request, yellow/Partial when some remain but not enough,
  red/None available when remaining vCPUs are zero or negative, and gray/Unknown
  for missing, ambiguous or invalid evidence. A positive configured limit alone
  is not enough for green. Regular deployments need both regional-total and
  family rows to be sufficient; one green row is not overall approval.
- Requested quota is SKU `vCPUs` times **additional instances**, not active guest
  vCPUs (`vCPUsAvailable`) and not a migration delta. Existing capacity is not credited.
  Quota is regional, not a separate allowance in each zone. Validate material
  quota decisions with Azure Quotas/CLI before deployment.

Subscription Reader or equivalent read access is needed for location, SKU and
ARG data. Saving/deploying a shared workbook requires workbook write permission.
These checks do not evaluate Azure Policy, every deployment constraint, or
physical capacity and must not be combined into an overall green approval.

## Placement: explicit Spot check inside the workbook

1. Select the subscription, region, VM family/SKU, additional instance count,
   and **Spot scope** at the top.
2. Select **Check Spot placement - regional/zonal**. The button captures that
   configuration into an initially empty hidden global parameter. This primary
   action is a prominent, portal-themed button below the selectors, beside a
   warning about service throttling. Clear is a secondary button.
3. Review the **Captured Spot request** and the parsed result table. Changing
   dropdowns does not change the captured request or submit a new configuration.
   Use Check again to submit a different configuration.
4. Select **Clear placement result** when finished to disarm future refreshes.
   Clear before saving/sharing the workbook; this does not cancel an in-flight call.
   To deliberately repeat an identical configuration after waiting, Clear and
   then Check again.

No scripts, JSON import, supporting service or extra Azure resources are needed.
The workbook uses its native ARM data source and the signed-in caller's permissions.
The caller needs **Compute Recommendations Role**. The one scoring source is a
direct, unbatched `POST` to `placementScores/spot/generate?api-version=2025-06-05`.
It submits one region/SKU/count/scope, not every dropdown option or every subscription.
There is no regular-placement scoring call, automatic fallback, configured
application-level retry, pagination or polling.

**Workbook-only limitation:** refreshing or reopening active results may repeat
the captured POST. No persisted cache or shared cooldown is enforced. Clearing
the captured request hides/disarms the source. The distributed definition starts
with an empty request, so initial opening and selectors alone do not request scores.
Native portal execution and any platform-level retries are outside this source's
control; it must not be described as a hard one-call or cross-session throttle guard.

Microsoft documents HTTP 429 for Spot rate limiting, notes that Spot scoring
internally uses GET APIs/counts toward GET quota, and recommends caching identical
configurations for **15-30 minutes**. That is not a published numeric request limit.
**If a request fails with HTTP 429 (Too Many Requests), select Clear placement
result and wait at least one hour before submitting another Spot placement check.
If the service specifies a longer Retry-After interval, wait for that interval
instead.** Avoid repeated retries or refreshing active results. This one-hour
wait is conservative workbook guidance, not a published Microsoft throttle
limit or a guarantee that throttling will have cleared. The warning appears
next to the Check button and in the placement guidance.
The earlier helper's blanket one-attempt-per-30-minutes rule was an implementation
policy, **not** an Azure placement API limit. A regular-placement-specific numeric
throttle limit has not been established from the referenced documentation.

Spot remains an **explicit backup signal**, not regular-VM capacity, reserved
capacity or protection against eviction. The **Quota type** dropdown controls
the separate regional quota table; the placement action always uses Spot.
Zonal count is evaluated independently in each returned zone, not divided among zones.
The result table filters to the captured region/SKU and regional/zonal row shape.
High/Medium/Low are point-in-time likelihoods; restricted SKU, insufficient quota,
missing/stale data, empty results and query/API errors are not deployment approval.

The optional legacy [CLI helper](scripts/placement_score.py) remains available for
maintainer use and retains its local cache/cooldown tests. It is not required by,
called from, or imported into the workbook. Its cache does not protect native
workbook requests, and its policy is not a Microsoft-documented rate limit.

## Build and validate

```powershell
python .\scripts\build_workbook.py
python -m unittest discover -s .\scripts -p test_explorer.py -v
```

For the same read-only live query fixtures used during development, using the
current Azure CLI subscription:

```powershell
python .\scripts\validate_explorer.py --live
```

This writes requests, results and a validation summary under `evidence`. It calls
Resource Graph, SKU and location read APIs, **never** either placement-score API.
It does not deploy or update resources. Authenticate through Azure CLI according
to your organization's requirements; validation does not require browser automation.

Tests use fake transports and clocks: **zero live placement requests**. They cover
exact call counts, cache/cooldown persistence and boundaries, concurrent calls,
429 handling, explicit-only Spot fallback, input/output shape, scope checks and
the generated workbook's single-resource, default-disarmed and explicit-Spot-only boundaries.

Local tests do not establish portal rendering, live ARG query acceptance or
customer RBAC/API availability. Validate those in the target Azure environment
before distribution. Do not probe score APIs merely to test workbook refreshes.
Use one deliberate Spot check in an approved browser for portal verification,
then clear the active request. Follow your organization's browser and authentication policies.

## Sources

- [Location and physical/logical zone mappings](https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/list-locations?view=rest-resources-2022-12-01)
- [Compute Resource SKUs](https://learn.microsoft.com/en-us/rest/api/compute/resource-skus/list)
- [VM quotas](https://learn.microsoft.com/en-us/azure/virtual-machines/quotas)
- [Workbook ARM data source](https://learn.microsoft.com/en-us/azure/azure-monitor/visualize/workbooks-data-sources#azure-resource-manager)
- [Regular placement scoring and access requirements](https://learn.microsoft.com/en-us/azure/virtual-machines/compute-placement-score)
- [Spot placement scoring](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/spot-placement-score)
