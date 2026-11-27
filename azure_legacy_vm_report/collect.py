"""Discover VMs and VM Scale Sets across a tenant and filter/price legacy v1, v2 and v3 SKUs."""

from __future__ import annotations

import logging
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .arm import KIND_PERMISSION, ArmClient, ArmError
from .auth import AuthError, TokenProvider, is_guid
from .config import TenantSpec, valid_management_group_id
from .costmgmt import (
    ActualVmUsage,
    ScheduleCatalog,
    compute_billing_window,
    evaluate_quota_headroom,
    extract_cost_allocation_tag,
    fetch_active_vm_reservations,
    fetch_schedule_catalog,
    fetch_subscription_actual_costs,
    fetch_subscription_compute_quotas,
    infer_workload_and_schedule,
    match_reservation_for_vm,
)
from .dates import UTC
from .lifecycle import LifecycleVm, SKU_SOURCE, assess_sql, assess_windows
from .model import (
    COST_SOURCE_AUTO,
    COST_SOURCE_RETAIL,
    TYPE_VM,
    TYPE_VMSS,
    LegacyVmRecord,
    NameMaps,
    build_legacy_record,
    is_managed_pool_kind,
    is_power_state_billed,
    normalise_os_type,
    normalise_power_state,
    normalise_priority,
)
from .pricing import DEFAULT_HOURS_PER_MONTH, HikePolicy, PricingClient
from .skus import (
    LEGACY_GENERATIONS,
    SkuInfo,
    classify_vm_sku,
    diskless_pool_v5_sku,
    parent_unconstrained_sku,
)
from .transport import Transport

log = logging.getLogger("azure_legacy_vm_report.collect")

LEVEL_ERROR = "error"
LEVEL_WARNING = "warning"
LEVEL_INFO = "info"

FETCH_OK = "ok"
FETCH_FAILED = "failed"

ARG_VM_QUERY = """\
Resources
| where type in~ (
    'microsoft.compute/virtualmachines',
    'microsoft.compute/virtualmachinescalesets',
    'microsoft.batch/batchaccounts/pools',
    'microsoft.machinelearningservices/workspaces/computes'
)
| project id, name, type, subscriptionId, resourceGroup, location, tags,
    vmssId = tolower(tostring(properties.virtualMachineScaleSet.id)),
    vmSize = coalesce(
        tostring(properties.hardwareProfile.vmSize),
        tostring(properties.vmSize),
        tostring(properties.properties.vmSize)
    ),
    skuName = tostring(sku.name),
    skuCapacity = coalesce(
        toint(sku.capacity),
        toint(properties.scaleSettings.fixedScale.targetDedicatedNodes) + toint(properties.scaleSettings.fixedScale.targetLowPriorityNodes),
        toint(properties.properties.scaleSettings.minNodeCount)
    ),
    osType = coalesce(
        tostring(properties.storageProfile.osDisk.osType),
        tostring(properties.virtualMachineProfile.storageProfile.osDisk.osType)
    ),
    imagePublisher = coalesce(tostring(properties.storageProfile.imageReference.publisher), tostring(properties.virtualMachineProfile.storageProfile.imageReference.publisher)),
    imageOffer = coalesce(tostring(properties.storageProfile.imageReference.offer), tostring(properties.virtualMachineProfile.storageProfile.imageReference.offer)),
    imageSku = coalesce(tostring(properties.storageProfile.imageReference.sku), tostring(properties.virtualMachineProfile.storageProfile.imageReference.sku)),
    licenseType = coalesce(
        tostring(properties.licenseType),
        tostring(properties.virtualMachineProfile.licenseType)
    ),
    priority = coalesce(
        tostring(properties.priority),
        tostring(properties.virtualMachineProfile.priority)
    ),
    powerState = coalesce(
        tostring(properties.extended.instanceView.powerState.code),
        tostring(properties.allocationState),
        tostring(properties.properties.allocationState)
    )
"""


@dataclass
class Issue:
    level: str
    feature: str
    message: str

    def to_dict(self) -> Dict[str, str]:
        return {"level": self.level, "feature": self.feature, "message": self.message}


@dataclass
class CollectOptions:
    generations: Tuple[str, ...] = LEGACY_GENERATIONS
    subscription_filter: Tuple[str, ...] = ()
    management_group: str = ""
    include_vmss: bool = True
    include_deallocated_cost: bool = False
    hours_per_month: float = DEFAULT_HOURS_PER_MONTH
    cost_source: str = COST_SOURCE_AUTO
    as_of: Optional[datetime] = None
    use_resource_graph: bool = True
    resource_graph_api: str = "2022-10-01"
    compute_api: str = "2024-07-01"
    cost_management_api: str = "2023-11-01"
    subscriptions_api: str = "2022-12-01"
    tenants_api: str = "2022-12-01"
    timeout: float = 60.0
    max_retries: int = 4


@dataclass
class TenantData:
    spec: TenantSpec
    display_name: str = ""
    default_domain: str = ""
    subscription_count: Optional[int] = None
    total_resources_scanned: int = 0
    total_instances_scanned: int = 0
    modern_resources_skipped: int = 0
    cost_management_subs_queried: int = 0
    cost_management_subs_succeeded: int = 0
    observed_discount_pct: Optional[float] = None
    observed_retail_ratio: Optional[float] = None
    last_month_label: str = ""
    current_month_label: str = ""
    records: List[LegacyVmRecord] = field(default_factory=list)
    lifecycle_vms: List[LifecycleVm] = field(default_factory=list)
    issues: List[Issue] = field(default_factory=list)
    fetch_status: str = FETCH_FAILED
    discovery_method: str = ""
    fatal: bool = False

    @property
    def has_errors(self) -> bool:
        return self.fatal or any(issue.level == LEVEL_ERROR for issue in self.issues)


def collect_tenant(
    spec: TenantSpec,
    *,
    tokens: TokenProvider,
    transport: Transport,
    endpoint: str,
    pricing: PricingClient,
    policy: HikePolicy,
    options: CollectOptions,
    sleep: Optional[Callable[[float], None]] = None,
) -> TenantData:
    """Gather all v1, v2 and v3 VM and VMSS deployments visible in one tenant."""
    data = TenantData(spec=spec, display_name=spec.name or spec.tenant_id)
    token_key = spec.tenant_id
    try:
        token = tokens.get_token(token_key)
    except AuthError as exc:
        data.issues.append(Issue(LEVEL_ERROR, "authentication", str(exc)))
        data.fatal = True
        return data

    if not is_guid(spec.tenant_id):
        if is_guid(token.tenant_id):
            spec = data.spec = replace(spec, tenant_id=token.tenant_id.lower())
        else:
            data.issues.append(Issue(
                LEVEL_WARNING, "tenant",
                f"Could not resolve tenant GUID for {token_key}; use the tenant GUID with --tenant."
            ))

    extra: Dict[str, Any] = {"sleep": sleep} if sleep else {}
    client = ArmClient(
        token_key, tokens, endpoint, transport,
        timeout=options.timeout, max_retries=options.max_retries, **extra,
    )
    names = _collect_names(client, data, options)
    target_subs = _resolve_target_subscriptions(data, names, options.subscription_filter)
    if options.management_group:
        if not valid_management_group_id(options.management_group):
            data.issues.append(Issue(LEVEL_ERROR, "management-group", "Invalid management group ID."))
            data.fatal = True
            return data
        try:
            descendants = client.list_all(
                f"/providers/Microsoft.Management/managementGroups/{options.management_group}/descendants",
                "2020-05-01",
            )
        except ArmError as exc:
            data.issues.append(Issue(
                LEVEL_ERROR, "management-group",
                f"Could not list descendants of management group {options.management_group}: {exc}. "
                "No tenant-wide fallback was attempted."
            ))
            data.fatal = True
            return data
        group_subs = {
            str(item.get("id") or "").split("/")[-1].lower()
            for item in descendants
            if len(str(item.get("id") or "").split("/")) == 3
            and str(item.get("id") or "").lower().startswith("/subscriptions/")
            and is_guid(str(item.get("id") or "").split("/")[-1])
        }
        target_subs = sorted(group_subs.intersection(target_subs) if options.subscription_filter else group_subs)
        if not target_subs:
            data.issues.append(Issue(
                LEVEL_ERROR, "management-group",
                f"No visible descendant subscriptions matched management group {options.management_group}; "
                "no tenant-wide scan was attempted."
            ))
            data.fatal = True
            return data
        data.issues.append(Issue(
            LEVEL_INFO, "management-group",
            f"Scanning {len(target_subs)} visible descendant subscription(s) of {options.management_group}. "
            "Visibility depends on the caller's permissions."
        ))

    raw_rows: Optional[List[Dict[str, Any]]] = None
    arg_succeeded = False
    if options.use_resource_graph:
        raw_rows = _try_resource_graph(client, data, target_subs, options)
        arg_succeeded = raw_rows is not None

    if raw_rows is None:
        raw_rows = _collect_via_compute_arm(client, data, names, target_subs, options)

    if raw_rows is None:
        data.fatal = True
        return data

    data.fetch_status = FETCH_OK
    allowed_gens: Set[str] = {g.lower() for g in options.generations}
    include_modern = any(g in allowed_gens for g in ("v4", "v5", "v6"))
    allowed_subs: Optional[Set[str]] = {s.lower() for s in target_subs} if target_subs else None

    window = compute_billing_window(options.as_of or datetime.now(UTC))
    data.last_month_label = window.last_month_label
    data.current_month_label = window.current_month_label

    candidates: List[Tuple[Dict[str, Any], SkuInfo, bool, str, int]] = []
    subs_with_legacy: Dict[str, List[str]] = {}

    # Identify Flexible VM Scale Sets that already have child Microsoft.Compute/virtualMachines
    # in the result set so we never double-count the parent scale set and its child VMs.
    vmss_with_child_vms: Set[str] = {
        str(r.get("vmssId") or "").strip().lower()
        for r in raw_rows
        if str(r.get("type") or "").strip().lower() == "microsoft.compute/virtualmachines"
        and str(r.get("vmssId") or "").strip()
    }

    for row in raw_rows:
        rtype = str(row.get("type") or "").strip().lower()
        rid = str(row.get("id") or "")
        if rtype == "microsoft.compute/virtualmachinescalesets" and rid.lower() in vmss_with_child_vms:
            continue
        is_scale_resource = rtype in (
            "microsoft.compute/virtualmachinescalesets",
            "microsoft.batch/batchaccounts/pools",
            "microsoft.machinelearningservices/workspaces/computes",
        )
        if rtype == "microsoft.compute/virtualmachinescalesets" and not options.include_vmss:
            continue
        sub_id = str(row.get("subscriptionId") or "").strip().lower()
        if allowed_subs is not None and sub_id not in allowed_subs:
            continue

        raw_sku = str(row.get("skuName") or row.get("vmSize") or "").strip()
        if not raw_sku:
            continue
        capacity = _safe_int(row.get("skuCapacity"), default=1) if is_scale_resource else 1
        data.total_resources_scanned += 1
        data.total_instances_scanned += max(0, capacity)

        sku_info = classify_vm_sku(raw_sku, include_modern_regional=include_modern)
        if sku_info is None:
            data.modern_resources_skipped += 1
            continue
        row_reg = str(row.get("location") or "uksouth").strip().lower()
        if (
            not include_modern
            and sku_info.is_current_family
            and policy.hike_pct_for(sku_info, row_reg)[0] <= 0.0
        ):
            data.modern_resources_skipped += 1
            continue
        if sku_info.generation.lower() not in allowed_gens:
            continue

        candidates.append((row, sku_info, is_scale_resource, sub_id, capacity))
        if rid and sub_id:
            subs_with_legacy.setdefault(sub_id, []).append(rid)

    catalog = ScheduleCatalog()
    if arg_succeeded:
        catalog = fetch_schedule_catalog(
            client,
            target_subs if target_subs else None,
            api_version=options.resource_graph_api,
        )

    # Also check AKS agentPoolProfiles for any legacy node pools that have no backing VMSS in raw_rows
    for pool in catalog.aks_pools:
        if allowed_subs is not None and pool.subscription_id not in allowed_subs:
            continue
        sku_info = classify_vm_sku(pool.vm_size, include_modern_regional=include_modern)
        if sku_info is None or sku_info.generation.lower() not in allowed_gens:
            continue
        if (
            not include_modern
            and sku_info.is_current_family
            and policy.hike_pct_for(sku_info, pool.location)[0] <= 0.0
        ):
            continue
        # Check if a backing VMSS in the nodeResourceGroup already represents this pool
        already_present = any(
            sub_id == pool.subscription_id
            and str(r.get("resourceGroup") or "").strip().lower() == pool.node_resource_group
            and (
                str((r.get("tags") or {}).get("aks-managed-poolName") or "").strip().lower() == pool.pool_name.lower()
                or pool.pool_name.lower() in str(r.get("name") or "").strip().lower()
            )
            for r, _, _, sub_id, _ in candidates
        )
        if not already_present and options.include_vmss:
            synth_id = f"{pool.cluster_id}/agentPools/{pool.pool_name}"
            synth_row: Dict[str, Any] = {
                "id": synth_id,
                "name": f"{pool.cluster_name}/{pool.pool_name}",
                "type": "Microsoft.ContainerService/managedClusters",
                "subscriptionId": pool.subscription_id,
                "resourceGroup": pool.resource_group,
                "location": pool.location,
                "skuName": pool.vm_size,
                "skuCapacity": pool.count,
                "osType": pool.os_type,
                "powerState": f"PowerState/{pool.power_state.lower()}",
                "tags": {"aks-managed-poolName": pool.pool_name},
            }
            candidates.append((synth_row, sku_info, True, pool.subscription_id, pool.count))

    if candidates:
        catalog.reservations = fetch_active_vm_reservations(client)
        sub_region_pairs = [
            (sub_id, str(r.get("location") or "uksouth").strip().lower())
            for r, _, _, sub_id, _ in candidates
        ]
        catalog.quota_by_sub_region_family = fetch_subscription_compute_quotas(
            client,
            sub_region_pairs,
            api_version=options.compute_api,
        )

    usage_by_rid: Dict[str, ActualVmUsage] = {}
    if candidates and options.cost_source != COST_SOURCE_RETAIL:
        cm_client = ArmClient(
            token_key, tokens, endpoint, transport,
            timeout=min(options.timeout, 30.0), max_retries=6, **extra,
        )
        # Query subscriptions with the largest active legacy vCPU footprint first.
        # Only query subscriptions that have at least one resource (active or deallocated).
        sub_vcpus: Dict[str, int] = {}
        inst_counts_by_sub: Dict[str, Dict[str, int]] = {}
        for row, sku_info, is_vmss, sub_id, capacity in candidates:
            pstate = normalise_power_state(row.get("powerState"), capacity=capacity if is_vmss else None)
            weight = sku_info.vcpus * max(1, capacity) * (10 if pstate != "Deallocated" else 1)
            sub_vcpus[sub_id] = sub_vcpus.get(sub_id, 0) + weight
            rid_str = str(row.get("id") or "").strip().lower()
            if rid_str and sub_id:
                inst_counts_by_sub.setdefault(sub_id, {})[rid_str] = max(1, capacity)

        ordered_subs = sorted(subs_with_legacy.keys(), key=lambda s: (-sub_vcpus.get(s, 0), s))

        def _query_one_sub(sub_id: str) -> Tuple[str, Dict[str, ActualVmUsage], Optional[str]]:
            u_map, err_msg = fetch_subscription_actual_costs(
                cm_client,
                sub_id,
                subs_with_legacy[sub_id],
                window,
                api_version=options.cost_management_api,
                instance_counts_by_rid=inst_counts_by_sub.get(sub_id),
            )
            return sub_id, u_map, err_msg

        data.cost_management_subs_queried = len(ordered_subs)
        # Pace Cost Management queries smoothly (~1.0s interval after the initial 6-query burst)
        # so we stay inside Azure Cost Management's 12-queries-per-10s bucket without 429 penalties.
        pace_fn = sleep or time.sleep
        cm_results = []
        for idx, sub_id in enumerate(ordered_subs):
            if idx >= 6 and sleep is None:
                pace_fn(1.0)
            cm_results.append(_query_one_sub(sub_id))

        throttled_count = 0
        mismatched_currencies: Set[str] = set()
        for sub_id, sub_usage, warn in cm_results:
            if warn:
                if "429" in warn or "TooManyRequests" in warn or "throttled" in warn.lower():
                    throttled_count += 1
                else:
                    data.issues.append(Issue(
                        LEVEL_INFO,
                        "cost-management",
                        f"{warn}; using schedule-adjusted Retail rates for {names.subscription_label(sub_id)}.",
                    ))
            else:
                sub_mismatch = {
                    u.currency.upper()
                    for u in sub_usage.values()
                    if u.currency and u.currency.upper() != pricing.currency.upper()
                }
                if sub_mismatch:
                    mismatched_currencies.update(sub_mismatch)
                else:
                    data.cost_management_subs_succeeded += 1
                    usage_by_rid.update(sub_usage)

        if mismatched_currencies:
            found_cur = ", ".join(sorted(mismatched_currencies))
            suggested_cur = sorted(mismatched_currencies)[0]
            data.issues.append(Issue(
                LEVEL_WARNING,
                "cost-management-currency",
                f"Cost Management returned billed spend in {found_cur} while --currency {pricing.currency} was "
                f"requested; re-run with --currency {suggested_cur} to use actual billed costs (using "
                f"{pricing.currency} schedule-adjusted Retail rates instead).",
            ))

        if throttled_count:
            data.issues.append(Issue(
                LEVEL_INFO,
                "cost-management",
                f"Cost Management rate-limited on {throttled_count} subscription(s) "
                f"({data.cost_management_subs_succeeded} top subscription(s) succeeded); "
                "using schedule-adjusted Retail rates for the remainder.",
            ))

    # Concurrently pre-warm Retail Prices API cache for all unique (region, sku) pairs
    # and resolve workload deployment kind + Wave 2 diskless pool targets upfront.
    price_pairs: List[Tuple[str, str]] = []
    resolved_workloads: List[Tuple[str, str, float, str, str]] = []
    for row, sku_info, _, sub_id, _ in candidates:
        rid_str = str(row.get("id") or "")
        reg_l = str(row.get("location") or "uksouth").strip().lower()
        tags_raw = row.get("tags") if isinstance(row.get("tags"), dict) else {}
        sched_inf = catalog.by_resource_id.get(rid_str.lower())
        dep_kind, sched_sum, inf_hrs = infer_workload_and_schedule(
            resource_type_raw=str(row.get("type") or ""),
            name=str(row.get("name") or ""),
            resource_group=str(row.get("resourceGroup") or ""),
            subscription_id=sub_id,
            tags=tags_raw,
            schedule_info=sched_inf,
            aks_pools_by_key=catalog.aks_pools_by_key,
            default_hours=options.hours_per_month,
        )
        if is_managed_pool_kind(dep_kind):
            eff_v5_sku, eff_q_fam = diskless_pool_v5_sku(sku_info.target_v5_sku, sku_info.target_quota_family)
        else:
            eff_v5_sku, eff_q_fam = sku_info.target_v5_sku, sku_info.target_quota_family
        resolved_workloads.append((dep_kind, sched_sum, inf_hrs, eff_v5_sku, eff_q_fam))
        for cand_sku in (
            sku_info.sku,
            sku_info.parent_sku,
            eff_v5_sku,
            parent_unconstrained_sku(eff_v5_sku),
            sku_info.target_current_sku,
            parent_unconstrained_sku(sku_info.target_current_sku),
        ):
            if cand_sku:
                price_pairs.append((reg_l, cand_sku))
    pricing.prewarm(price_pairs)

    # Pre-calculate cumulative target vCPU quota demand per (subscription, region, target_quota_family)
    # and match Reserved Instances in Running-first, largest-vCPU-first priority order.
    fleet_quota_demand: Dict[Tuple[str, str, str], int] = {}
    target_vcpu_cache: Dict[str, int] = {}
    for idx_c, (row, sku_info, is_vmss, sub_id, capacity) in enumerate(candidates):
        reg_l = str(row.get("location") or "uksouth").strip().lower()
        _, _, _, eff_v5_sku, eff_q_fam = resolved_workloads[idx_c]
        fam_l = (eff_q_fam or "").strip().lower()
        pstate = normalise_power_state(row.get("powerState"), capacity=capacity if is_vmss else None)
        if eff_v5_sku not in target_vcpu_cache:
            tgt_info = classify_vm_sku(eff_v5_sku, include_modern_regional=True)
            target_vcpu_cache[eff_v5_sku] = tgt_info.vcpus if tgt_info is not None else sku_info.vcpus
        per_inst_vcpus = max(sku_info.vcpus, target_vcpu_cache[eff_v5_sku])
        if fam_l and is_power_state_billed(pstate) and capacity > 0:
            q_key = (sub_id, reg_l, fam_l)
            fleet_quota_demand[q_key] = fleet_quota_demand.get(q_key, 0) + (per_inst_vcpus * capacity)

    ri_match_by_idx: Dict[int, Tuple[str, str]] = {}
    ri_order = sorted(
        range(len(candidates)),
        key=lambda idx: (
            0
            if is_power_state_billed(
                normalise_power_state(
                    candidates[idx][0].get("powerState"),
                    capacity=candidates[idx][4] if candidates[idx][2] else None,
                )
            )
            and candidates[idx][4] > 0
            else 1,
            -(candidates[idx][1].vcpus * max(1, candidates[idx][4])),
            idx,
        ),
    )
    for idx in ri_order:
        row, sku_info, is_vmss, sub_id, capacity = candidates[idx]
        reg_l = str(row.get("location") or "uksouth").strip().lower()
        pstate = normalise_power_state(row.get("powerState"), capacity=capacity if is_vmss else None)
        ri_match_by_idx[idx] = match_reservation_for_vm(
            catalog.reservations,
            subscription_id=sub_id,
            region=reg_l,
            sku=sku_info.sku,
            parent_sku=sku_info.parent_sku,
            instance_count=capacity,
            ri_purchase_blocked=sku_info.ri_purchase_blocked,
            vcpus_per_instance=sku_info.vcpus,
            power_state=pstate,
            mg_ancestors=catalog.mg_ancestors_by_sub.get(sub_id),
        )

    for idx, (row, sku_info, is_vmss, sub_id, capacity) in enumerate(candidates):
        rid = str(row.get("id") or "")
        rname = str(row.get("name") or "")
        rg_name = str(row.get("resourceGroup") or "")
        region = str(row.get("location") or "uksouth").strip().lower()
        os_type = normalise_os_type(row.get("osType"), row.get("licenseType"))
        license_type = str(row.get("licenseType") or "").strip()
        priority = normalise_priority(row.get("priority"))
        power_state = normalise_power_state(row.get("powerState"), capacity=capacity if is_vmss else None)
        tags = row.get("tags") if isinstance(row.get("tags"), dict) else {}
        sched_info = catalog.by_resource_id.get(rid.lower())
        deployment_kind, schedule_summary, inferred_hours, eff_v5_sku, eff_q_fam = resolved_workloads[idx]

        quote = pricing.quote(
            sku_info,
            region,
            os_type=os_type,
            license_type=license_type,
            priority=priority,
        )
        target_v5_quote = pricing.quote_target_sku(
            eff_v5_sku,
            sku_info.vcpus,
            region,
            os_type=os_type,
            license_type=license_type,
            priority=priority,
        )
        target_current_quote = pricing.quote_target_sku(
            sku_info.target_current_sku,
            sku_info.vcpus,
            region,
            os_type=os_type,
            license_type=license_type,
            priority=priority,
        )
        mg_label = catalog.management_groups_by_sub.get(sub_id, "Tenant Root")
        cost_tag = extract_cost_allocation_tag(tags)
        ri_status, ri_expiry = ri_match_by_idx[idx]
        adv_info = catalog.advisor_by_resource_id.get(rid.lower())
        fam_l = (eff_q_fam or "").strip().lower()
        per_inst_vcpus = max(sku_info.vcpus, target_vcpu_cache.get(eff_v5_sku, sku_info.vcpus))
        this_needed_vcpus = per_inst_vcpus * max(1, capacity)
        active_fleet_vcpus = fleet_quota_demand.get((sub_id, region, fam_l), 0)
        eff_fleet_vcpus = (
            active_fleet_vcpus
            if is_power_state_billed(power_state) and capacity > 0
            else active_fleet_vcpus + this_needed_vcpus
        )
        q_status = evaluate_quota_headroom(
            catalog.quota_by_sub_region_family,
            subscription_id=sub_id,
            region=region,
            target_quota_family=eff_q_fam,
            needed_vcpus=this_needed_vcpus,
            fleet_needed_vcpus=eff_fleet_vcpus,
        )
        record = build_legacy_record(
            resource_id=rid,
            name=rname,
            resource_type=TYPE_VMSS if is_vmss else TYPE_VM,
            tenant_id=data.spec.tenant_id,
            tenant_name=data.display_name,
            subscription_id=sub_id,
            subscription_name=names.subscription_label(sub_id),
            resource_group=rg_name,
            region=region,
            sku_info=sku_info,
            instance_count=capacity,
            os_type=os_type,
            license_type=license_type,
            priority=priority,
            power_state=power_state,
            quote=quote,
            policy=policy,
            hours_per_month=options.hours_per_month,
            include_deallocated_cost=options.include_deallocated_cost,
            cost_source=options.cost_source,
            actual_usage=usage_by_rid.get(rid.lower()),
            schedule_info=sched_info,
            deployment_kind=deployment_kind,
            schedule_summary=schedule_summary,
            inferred_hours_per_month=inferred_hours,
            target_v5_quote=target_v5_quote,
            target_current_quote=target_current_quote,
            management_group=mg_label,
            cost_allocation_tag=cost_tag,
            ri_status=ri_status,
            ri_expiry_date=ri_expiry,
            advisor_info=adv_info,
            target_quota_family=eff_q_fam,
            quota_status=q_status,
        )
        data.records.append(record)

    # Detect observed negotiated EA/MACC consumption discount from Cost Management actuals vs Retail
    discount_ratios: List[float] = []
    for rec in data.records:
        if (
            rec.actual_last_month_cost is not None
            and rec.actual_last_month_cost > 0
            and rec.actual_last_month_hours is not None
            and rec.actual_last_month_hours >= 100.0
            and rec.hourly_rate > 0
        ):
            eff_hr = rec.actual_last_month_cost / rec.actual_last_month_hours
            ratio = eff_hr / rec.hourly_rate
            if 0.40 <= ratio <= 0.96:
                discount_ratios.append(ratio)

    if len(discount_ratios) >= 3:
        med_ratio = statistics.median(discount_ratios)
        disc_pct = round((1.0 - med_ratio) * 100.0, 1)
        if disc_pct >= 2.0:
            data.observed_discount_pct = disc_pct
            data.observed_retail_ratio = round(med_ratio, 3)
            data.issues.append(Issue(
                LEVEL_INFO,
                "negotiated-discount",
                f"Observed negotiated EA/MACC consumption discount in Cost Management actuals: ~{disc_pct:.1f}% "
                f"below public Retail PAYG ({med_ratio:.3f}x retail). Current, Feb 2027 and Target v5/v6 PAYG "
                "costs preserve this discount; 3-Year RI estimates use public RI rates (RIs do not stack with "
                "MACC/ACD discounts).",
            ))

    data.records.sort(
        key=lambda r: (
            -r.monthly_delta,
            -r.current_monthly,
            -r.provisioned_current_monthly,
            r.generation,
            r.sku,
            r.subscription_name.lower(),
            r.name.lower(),
        )
    )
    _collect_lifecycle_inventory(client, data, raw_rows, names, target_subs, options, policy, vmss_with_child_vms)
    return data


def _safe_int(value: Any, *, default: int = 1) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _collect_lifecycle_inventory(
    client: ArmClient, data: TenantData, rows: Sequence[Dict[str, Any]], names: NameMaps,
    target_subs: Sequence[str], options: CollectOptions, policy: HikePolicy, vmss_with_child_vms: Set[str],
) -> None:
    subs = set(target_subs) or {
        str(row.get("subscriptionId") or "").lower() for row in rows if row.get("subscriptionId")
    }
    sql_by_vm: Dict[str, List[str]] = {}
    failed_subs: Set[str] = set()
    for sub_id in sorted(subs):
        try:
            sql_vms = client.list_all(
                f"/subscriptions/{sub_id}/providers/Microsoft.SqlVirtualMachine/sqlVirtualMachines", "2023-10-01"
            )
        except ArmError as exc:
            failed_subs.add(sub_id)
            data.issues.append(Issue(
                LEVEL_WARNING, "sql-inventory",
                f"Could not list registered SQL VMs in subscription {names.subscription_label(sub_id)}: {exc}. "
                "SQL version is unknown for affected VMs."
            ))
            continue
        for item in sql_vms:
            props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
            rid = str(props.get("virtualMachineResourceId") or "").strip().lower()
            if rid:
                sql_by_vm.setdefault(rid, []).append(str(props.get("sqlImageOffer") or ""))
            else:
                data.issues.append(Issue(
                    LEVEL_WARNING, "sql-inventory", "A SQL VM registration has no VM resource ID and cannot be matched."
                ))

    as_of = (options.as_of or datetime.now(UTC)).date()
    cost_by_id = {record.resource_id.lower(): record for record in data.records}
    for row in rows:
        rtype = str(row.get("type") or "").lower()
        if rtype not in ("microsoft.compute/virtualmachines", "microsoft.compute/virtualmachinescalesets"):
            continue
        rid = str(row.get("id") or "")
        sub_id = str(row.get("subscriptionId") or "").strip().lower()
        if not rid or (target_subs and sub_id not in subs):
            continue
        if rtype.endswith("virtualmachinescalesets") and (
            not options.include_vmss or rid.lower() in vmss_with_child_vms
        ):
            continue
        sku = str(row.get("skuName") or row.get("vmSize") or "")
        info = classify_vm_sku(sku, include_modern_regional=True)
        cost = cost_by_id.get(rid.lower())
        retirement = info.retirement_date if info and not info.inferred else ""
        status = f"Model: {info.lifecycle_stage}" if info and not info.inferred else "Unknown"
        pct: Optional[float] = cost.hike_pct if cost else None
        reason = cost.hike_reason if cost else "Not assessed by the existing cost model"
        if cost is None and info is not None and policy.name == "service-health":
            pct, reason = policy.hike_pct_for(info, str(row.get("location") or ""))
        offers = sql_by_vm.get(rid.lower(), [])
        registration = "Unavailable" if sub_id in failed_subs else ("Registered" if offers else "Not found")
        offer = offers[0] if len(set(offers)) == 1 else ""
        if len(set(offers)) > 1:
            registration = "Conflicting registrations"
            data.issues.append(Issue(LEVEL_WARNING, "sql-inventory", f"Conflicting SQL VM offers for {rid}."))
        data.lifecycle_vms.append(LifecycleVm(
            resource_id=rid, name=str(row.get("name") or ""), resource_type=rtype,
            subscription_id=sub_id, subscription_name=names.subscription_label(sub_id),
            resource_group=str(row.get("resourceGroup") or ""), region=str(row.get("location") or ""),
            sku=sku, os_type=str(row.get("osType") or "Unknown"),
            windows=assess_windows(row, as_of), sql=assess_sql(offer, as_of), sql_registration=registration,
            sku_status=status, sku_retirement=retirement, sku_hike_pct=pct, sku_hike_reason=reason,
            sku_source=SKU_SOURCE if info and not info.inferred else "",
            sku_has_finding=bool((retirement and retirement != "Not announced") or (pct is not None and pct > 0)),
        ))
def _collect_names(client: ArmClient, data: TenantData, options: CollectOptions) -> NameMaps:
    names = NameMaps(tenant_name=data.spec.name)
    try:
        for entry in client.list_all("/tenants", options.tenants_api):
            tid = str(entry.get("tenantId") or "").strip().lower()
            if tid == data.spec.tenant_id.lower():
                names.tenant_name = names.tenant_name or str(entry.get("displayName") or "").strip()
                names.default_domain = str(entry.get("defaultDomain") or "").strip()
                break
    except ArmError as exc:
        log.debug("Could not read /tenants for %s: %s", data.spec.tenant_id, exc)

    if names.tenant_name:
        data.display_name = names.tenant_name
    if names.default_domain:
        data.default_domain = names.default_domain

    try:
        subs = client.list_all("/subscriptions", options.subscriptions_api)
        for sub in subs:
            sid = str(sub.get("subscriptionId") or "").strip().lower()
            sname = str(sub.get("displayName") or "").strip()
            if is_guid(sid):
                names.subscriptions[sid] = sname or sid
        data.subscription_count = len(names.subscriptions)
    except ArmError as exc:
        data.issues.append(Issue(
            LEVEL_WARNING, "subscriptions",
            f"Could not list subscriptions ({exc}); subscription IDs will be shown instead of names."
        ))
    return names


def _resolve_target_subscriptions(
    data: TenantData, names: NameMaps, explicit: Sequence[str]
) -> List[str]:
    if explicit:
        missing = [s for s in explicit if names.subscriptions and s.lower() not in names.subscriptions]
        if missing:
            data.issues.append(Issue(
                LEVEL_WARNING, "subscriptions",
                f"Subscription filter includes ID(s) not returned by /subscriptions: {', '.join(missing)}"
            ))
        return [s.lower() for s in explicit]
    return list(names.subscriptions.keys())


def _try_resource_graph(
    client: ArmClient,
    data: TenantData,
    target_subs: Sequence[str],
    options: CollectOptions,
) -> Optional[List[Dict[str, Any]]]:
    try:
        rows = client.query_resource_graph(
            ARG_VM_QUERY,
            subscriptions=target_subs if target_subs else None,
            api_version=options.resource_graph_api,
        )
        data.discovery_method = "Azure Resource Graph"
        return rows
    except ArmError as exc:
        log.debug("Resource Graph query failed for %s: %s", data.spec.tenant_id, exc)
        data.issues.append(Issue(
            LEVEL_INFO, "resource-graph",
            f"Azure Resource Graph was unavailable ({exc}); falling back to per-subscription Compute API."
        ))
        return None


def _collect_via_compute_arm(
    client: ArmClient,
    data: TenantData,
    names: NameMaps,
    target_subs: Sequence[str],
    options: CollectOptions,
) -> Optional[List[Dict[str, Any]]]:
    subs = list(target_subs) or ([data.spec.subscription_hint] if is_guid(data.spec.subscription_hint) else [])
    if not subs:
        data.issues.append(Issue(
            LEVEL_ERROR, "compute",
            "No visible subscriptions were found to scan via the Compute API."
        ))
        return None

    rows: List[Dict[str, Any]] = []
    any_ok = False
    for sub_id in subs:
        try:
            vms = client.list_all(
                f"/subscriptions/{sub_id}/providers/Microsoft.Compute/virtualMachines",
                options.compute_api,
                params={"$expand": "instanceView"},
            )
            any_ok = True
            for vm in vms:
                rows.append(_normalise_arm_vm(vm, sub_id))
        except ArmError as exc:
            hint = " (Reader access is required on the subscription)" if exc.kind == KIND_PERMISSION else ""
            data.issues.append(Issue(
                LEVEL_WARNING, "compute",
                f"Could not list VMs in subscription {names.subscription_label(sub_id)}: {exc}{hint}"
            ))
            continue

        if options.include_vmss:
            try:
                vmss_list = client.list_all(
                    f"/subscriptions/{sub_id}/providers/Microsoft.Compute/virtualMachineScaleSets",
                    options.compute_api,
                )
                for vmss in vmss_list:
                    rows.append(_normalise_arm_vmss(vmss, sub_id))
            except ArmError as exc:
                data.issues.append(Issue(
                    LEVEL_WARNING, "compute-vmss",
                    f"Could not list VM scale sets in subscription {names.subscription_label(sub_id)}: {exc}"
                ))

    if not any_ok:
        data.issues.append(Issue(
            LEVEL_ERROR, "compute",
            "Could not list virtual machines in any subscription for this tenant."
        ))
        return None
    data.discovery_method = "ARM Microsoft.Compute API"
    return rows


def _resource_group_from_id(resource_id: str) -> str:
    parts = resource_id.split("/")
    for idx, token in enumerate(parts):
        if token.lower() == "resourcegroups" and idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


def _normalise_arm_vm(vm: Mapping[str, Any], sub_id: str) -> Dict[str, Any]:
    rid = str(vm.get("id") or "")
    props = vm.get("properties") if isinstance(vm.get("properties"), dict) else {}
    hw = props.get("hardwareProfile") if isinstance(props.get("hardwareProfile"), dict) else {}
    storage = props.get("storageProfile") if isinstance(props.get("storageProfile"), dict) else {}
    os_disk = storage.get("osDisk") if isinstance(storage.get("osDisk"), dict) else {}
    image = storage.get("imageReference") if isinstance(storage.get("imageReference"), dict) else {}
    vmss_ref = props.get("virtualMachineScaleSet") if isinstance(props.get("virtualMachineScaleSet"), dict) else {}
    iview = props.get("instanceView") if isinstance(props.get("instanceView"), dict) else {}
    statuses = iview.get("statuses") if isinstance(iview.get("statuses"), list) else []
    power_code = ""
    for st in statuses:
        if isinstance(st, dict) and str(st.get("code") or "").lower().startswith("powerstate/"):
            power_code = str(st.get("code"))
            break
    return {
        "id": rid,
        "name": str(vm.get("name") or ""),
        "type": "Microsoft.Compute/virtualMachines",
        "subscriptionId": sub_id,
        "resourceGroup": _resource_group_from_id(rid),
        "location": str(vm.get("location") or ""),
        "tags": vm.get("tags") if isinstance(vm.get("tags"), dict) else {},
        "vmssId": str(vmss_ref.get("id") or "").strip().lower(),
        "vmSize": str(hw.get("vmSize") or ""),
        "osType": str(os_disk.get("osType") or ""),
        "imagePublisher": str(image.get("publisher") or ""),
        "imageOffer": str(image.get("offer") or ""),
        "imageSku": str(image.get("sku") or ""),
        "licenseType": str(props.get("licenseType") or ""),
        "priority": str(props.get("priority") or ""),
        "powerState": power_code,
    }


def _normalise_arm_vmss(vmss: Mapping[str, Any], sub_id: str) -> Dict[str, Any]:
    rid = str(vmss.get("id") or "")
    sku = vmss.get("sku") if isinstance(vmss.get("sku"), dict) else {}
    props = vmss.get("properties") if isinstance(vmss.get("properties"), dict) else {}
    vmp = props.get("virtualMachineProfile") if isinstance(props.get("virtualMachineProfile"), dict) else {}
    storage = vmp.get("storageProfile") if isinstance(vmp.get("storageProfile"), dict) else {}
    os_disk = storage.get("osDisk") if isinstance(storage.get("osDisk"), dict) else {}
    image = storage.get("imageReference") if isinstance(storage.get("imageReference"), dict) else {}
    return {
        "id": rid,
        "name": str(vmss.get("name") or ""),
        "type": "Microsoft.Compute/virtualMachineScaleSets",
        "subscriptionId": sub_id,
        "resourceGroup": _resource_group_from_id(rid),
        "location": str(vmss.get("location") or ""),
        "tags": vmss.get("tags") if isinstance(vmss.get("tags"), dict) else {},
        "skuName": str(sku.get("name") or ""),
        "skuCapacity": sku.get("capacity", 0),
        "osType": str(os_disk.get("osType") or ""),
        "imagePublisher": str(image.get("publisher") or ""),
        "imageOffer": str(image.get("offer") or ""),
        "imageSku": str(image.get("sku") or ""),
        "licenseType": str(vmp.get("licenseType") or ""),
        "priority": str(vmp.get("priority") or ""),
        "powerState": "PowerState/running" if _safe_int(sku.get("capacity"), default=0) > 0 else "PowerState/deallocated",
    }


def merge_repeats(results: Sequence[TenantData]) -> Tuple[List[TenantData], List[TenantData]]:
    """Keep one result per tenant GUID so duplicate specs never double-count VMs."""
    kept: Dict[str, TenantData] = {}
    order: List[str] = []
    dropped: List[TenantData] = []
    for item in results:
        key = item.spec.tenant_id.lower()
        if key not in kept:
            kept[key] = item
            order.append(key)
        else:
            dropped.append(item)
            if not kept[key].fatal and item.fatal:
                continue
            if kept[key].fatal and not item.fatal:
                kept[key] = item
    return [kept[key] for key in order], dropped
