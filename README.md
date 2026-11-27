---
title: Azure Legacy VM Reporting Tool
description: Read-only Azure VM cost, retirement and software lifecycle reporting.
---

# Azure VM Lifecycle and Cost Report

This private working copy builds on [Dan Fears' Azure Legacy VM Reporting Tool](https://github.com/danielfears/azure-legacy-vm-report),
adding Windows Server and SQL Server lifecycle assessments and overlapping-risk reporting.
The original [MIT license](LICENSE) and attribution are retained.

Inventories every deployed **v1, v2 and v3 Azure Virtual Machine** (and **Virtual Machine Scale Set**)
across one or more Azure tenants, calculates their **current monthly cost**, and projects what they
will cost in **February 2027** after the announced Azure price hikes. It also assesses Windows and
SQL Server lifecycle across discovered VM sizes and highlights overlapping findings.

It is a single Python 3 command-line tool with **no third-party dependencies** and is **read-only**:
it changes nothing in Azure.

```text
azure-legacy-vm-report
```

## Guide

[Quick start](#quick-start) | [Permissions](#required-azure-permissions-rbac) |
[Scope and authentication](#scope--authentication) | [Capabilities](#what-it-discovers--models) |
[Lifecycle interpretation](#interpreting-lifecycle-and-overlap-findings) |
[Outputs and examples](#output-formats) | [Privacy](#network--privacy) |
[Troubleshooting](#troubleshooting) | [Development](#development--tests)

## Quick start

Requirements: **Python 3.9 or later**, Git to clone the repository, and **Azure CLI** installed
and available as `az` for interactive live scans. Demo mode requires no Azure account or Azure CLI.
The Python package has no third-party runtime dependencies. GitHub authentication is needed to clone
this private repository; Azure authentication is separate.

```powershell
# Clone your private repository (requires GitHub access), then enter the checkout
git clone https://github.com/scottbehan_microsoft/azure-legacy-vm-report.git
cd azure-legacy-vm-report

# Install once (puts `azure-legacy-vm-report` on your PATH)
pip install -e .

# Scan your signed-in Azure CLI tenant -> writes & opens the interactive HTML report
az login --use-device-code --allow-no-subscriptions
azure-legacy-vm-report

# Add extra output formats with simple flags
azure-legacy-vm-report --csv              # HTML + CSV spreadsheets
azure-legacy-vm-report --csv --json       # HTML + CSV + JSON
azure-legacy-vm-report --all              # HTML + CSV + JSON + Markdown + terminal summary

# Try it offline with synthetic data (no Azure login required)
azure-legacy-vm-report --demo
```

```sh
# Or run directly from a checkout without installing:
# Windows PowerShell:  .\azure-legacy-vm-report.ps1
# Linux / macOS:       ./azure-legacy-vm-report
# WSL -> Windows CLI:  ./azure-legacy-vm-report-windows
```

## Required Azure permissions (RBAC)

Strictly **read-only**; optional billing and reservation enrichments degrade gracefully if unavailable:

| Role | Purpose | If absent |
|---|---|---|
| **Reader** *(required)* | Discovers VMs, VMSS, AKS/Batch/ML pools, schedules, Management Groups, Advisor alerts and regional Compute vCPU quotas. | Unreadable subscriptions are skipped. |
| **Cost Management Reader** *(recommended)* | Queries per-VM `ActualCost` and `UsageQuantity` and auto-detects negotiated EA/MCA/MACC discounts vs Retail PAYG. | Falls back to schedule-adjusted Retail rates. |
| **Reservations Reader** *(optional)* | Matches active Single, Management Group and Shared VM Reserved Instances (including Instance Size Flexibility). | Marks RIs as unchecked / PAYG. |

Management group scans additionally require permission to read the management group hierarchy and its
visible descendant subscriptions. Reader access is required on the subscriptions to read their VM and
SQL VM resources. Missing access limits the report; a failed management group lookup never falls back
to a tenant-wide scan.

## Scope & authentication

Scans the active `az` CLI tenant by default, or multi-tenant / Service Principal targets via CLI flags or [`config.example.json`](config.example.json) (`clientSecretEnv` names an environment variable; secrets are never stored in config files):

```sh
azure-legacy-vm-report --all-tenants
azure-legacy-vm-report --tenant <tenant-id-or-domain> --subscription <sub-guid>
azure-legacy-vm-report --management-group <management-group-id>
export AZURE_LEGACY_VM_REPORT_SP_SECRET="..." && azure-legacy-vm-report --config config.json
azure-legacy-vm-report --cloud AzureUSGovernment   # AzureCloud | AzureUSGovernment | AzureChinaCloud
```

`--management-group` includes visible descendant subscriptions, including nested groups. Combine it
with `--subscription` to scan only subscriptions in both selections. Use the management group ID,
not its display name. Resource visibility is limited by the caller's permissions.

## What it discovers & models

- **All VM-backed compute:** Standalone VMs, Uniform & Flexible VM Scale Sets (child VMs deduplicated), AKS node pools (correlated to `<cluster>/<pool>`, including scaled-to-zero pools), Azure Batch pools and Azure ML compute.
- **Legacy SKU classification:** Detects explicit `_v1`, `_v2` and `_v3` SKUs (including constrained-core `Standard_DS14-4_v2` / `E16-4s_v3` and HPC/GPU series) plus unversioned `v1` SKUs (`Standard_B1ls`–`B20ms`, `D1`–`D14`, `DS1`–`DS14`, `F1`–`F16s`, `G1`–`GS5`, `L4s`–`L32s`, `A0`–`A11`, `NP`, `HC`, `HB`, `H`, `M`, `NC`/`ND`/`NV`, `DCs`). Modern `v4`–`v7` SKUs — and active non-EoL `_v2`/`_v3` families (`Bsv2`, `Basv2`, `Bpsv2`, `Lsv3`, `Lasv3`, `NCasT4_v3`) in `0%`-hike regions — are skipped automatically so migrated `Bv1 -> Bsv2` workloads drop off subsequent scans (pass `--include-regional-skus` to include them everywhere).
- **Current monthly spend (`--cost-source auto|last-month|mtd|retail`):** Queries Cost Management actual billed spend (capturing negotiated EA/MCA/MACC discounts, AHB/BYOL, and real start/stop or autoscale duty cycles, with MTD extrapolation for new VMs). Where Cost Management is unavailable, infers duty-cycle hours from Portal auto-shutdown schedules, runbook tags and AKS/Monitor autoscale rules before falling back to `730h/mo` Retail rates.
- **Migration sizing & Wave Planner:**
  - **Wave 1 — Drop-in `v5` resize (`az vm resize` / `az vmss update`):** Maps temp-disk VMs to `Ddsv5` / `Edsv5` / `Dldsv5` (preventing ARM temp-disk resize errors), 7 GiB/vCPU `D11`–`D15` / `DS11`–`DS15` to `E`-series, and constrained-core SKUs to matching `E*-*ds_v5` active vCPU caps.
  - **Wave 2 — Managed pool rolling replace (`az aks nodepool add`):** Targets cheaper diskless `Dsv5` / `Esv5` / `Dlsv5` SKUs on AKS, Databricks, OpenShift, Batch and ML pools.
  - **Wave 3 — Gen2 / NVMe & specialised rebuild:** Covers `v6`/`v7` strategic targets and proportional `NVadsA10_v5` / `NC` GPU replacements, quoting live PAYG and **3-Year RI** rates alongside observed EA/MCA discounts.
- **Readiness enrichments:** Matches active RIs (vs the **01/07/2026** legacy RI purchase/renewal block), joins Azure Advisor idle/right-size recommendations, checks cumulative regional `v5` vCPU family quota headroom across all subscriptions, and rolls up CAF parent Management Groups and cost-allocation tags.
- **OS and SQL lifecycle:** Assesses Windows Server versions inferred from Microsoft Marketplace image
  metadata and SQL Server versions inferred from registered SQL VM image offers. The lifecycle inventory
  also includes modern VMs excluded from the legacy cost report. Custom images, upgraded guests and
  unregistered SQL installations can be unknown or differ from the installed version.
- **Overlap:** Lists VMs with two or more SKU, Windows or SQL findings, including all announced future
  support end dates. A price increase from the existing model counts as a SKU finding. Unknown is not
  counted as healthy or as a finding; ESU dates do not confirm enrollment or eligibility.

Lifecycle dates are a bundled catalogue checked on 2026-11-27, not a live Microsoft lifecycle feed.
Check the source URLs and update the tool when Microsoft changes dates. Retirement and price assumptions
may vary by cloud and subscription; confirm them against the customer's Azure Service Health notices.
SQL VM collection failures and missing registrations are shown explicitly. A missing registration does
not prove SQL Server is absent. VM scale set results describe the model rather than each guest instance.

### Interpreting lifecycle and overlap findings

| Area | Evidence and meaning |
|---|---|
| VM SKU | Known SKU catalogue retirement dates and the selected price-hike model. An announced retirement or a positive modelled price increase counts as one finding. |
| Windows Server | Microsoft Marketplace image publisher, offer and SKU identify a best-effort Windows version. A known support-end date counts as one finding, even when it is still in the future. |
| SQL Server | Registered SQL VM image offers identify a best-effort SQL version. A known support-end date counts as one finding, even when it is still in the future. |
| Overlap | `finding_count` is the sum of those three areas (0-3); two or more places the VM in the overlap table. It is not a count of already-expired products or a severity score. |
| Unknown | Evidence or a catalogue match is missing. This is not a clean bill of health and adds no finding. Linux guests are not assessed for a Windows Server lifecycle. |

Product statuses distinguish **Supported; end announced**, **Support ended; ESU period**,
**Support and listed ESU period ended**, and **Support ended; ESU end unknown**.
ESU means Extended Security Updates: a listed period does not prove that the VM is enrolled,
licensed or eligible. Use the per-product Microsoft source links and evidence in the report
to validate findings against the actual installed guest versions.

The lifecycle inventory includes discovered standalone VMs and VM scale set models across sizes,
including modern sizes excluded from legacy cost totals. It is not a guest software scanner:
in-place OS/SQL upgrades, custom images, missing SQL registrations and collection errors require
manual verification. A zero legacy-cost total does not imply zero lifecycle findings.

### February 2027 price-hike models (effective `01/02/2027`)

| Option | Behaviour |
|---|---|
| `--hike-model service-health` *(default)* | **+25%** globally on End-of-Life `v1`/`v2` series (`Bv1, D/Ds, F/Fs, G/Gs, Ls, NP, HC, Av2, Amv2, Dv2/Dsv2, Fsv2, Lsv2`), plus regional hikes (`northeurope` +17%, `francecentral`/`francesouth` +11%, `westeurope`/`norwayeast`/`norwaywest` +9%, `southeastasia` +8%) on non-excluded `v2`/`v3` series (`0%` elsewhere unless `--v3-hike` is set). |
| `--hike-model legacy-25` | Blanket **+25%** across all `v1`, `v2` and `v3` legacy SKUs. |
| `--v1-hike P --v2-hike P --v3-hike P` | Custom percentage hike per generation (also adjustable live in the HTML report). |

## Output formats

Running `azure-legacy-vm-report` with no flags writes and opens the **HTML** dashboard in `~/azure-legacy-vm-reports` (`--out-dir DIR`, `0700`/`0600` permissions on POSIX). Add `--csv`, `--json`, `--md`, `--console` or `--all` for extra formats (`--format FMT[,FMT]` selects an exact subset; `--no-open` skips launching a browser):

- `….html`: Offline interactive dashboard with a 5-card KPI brief, tabbed zero-scroll views (*By Subscription*, *By SKU*, *By Wave*, *By Management Group*, *VM Inventory*), live Stay-vs-Migrate tickboxes, `v5`/`v6` PAYG & 3Y RI tier switcher, *Stop Advisor idle VMs* toggle, and *Hiked* / *Active* filters.
- `…-vms.csv`, `…-skus.csv`, `…-subscriptions.csv`, `…-summary.csv`, `…-lifecycle.csv`: Spreadsheet exports (protected against CSV formula injection). Filter `finding_count` in the lifecycle export for overlap.
- `….json` & `….md`: Full machine-readable JSON payload and GitHub-flavoured Markdown summary.

The HTML dashboard also includes VM SKU, Windows OS and SQL Server lifecycle tables and an
overlap table for VMs with at least two findings. The JSON payload includes lifecycle details,
and the lifecycle CSV supports filtering and follow-up outside the dashboard.

### Synthetic example reports

The checked-in [example reports](example-reports) use synthetic demo data, not a customer inventory:

- [HTML dashboard](example-reports/azure-legacy-vm-report-20261127000000.html) (download and open locally).
- [Lifecycle and overlap CSV](example-reports/azure-legacy-vm-report-20261127000000-lifecycle.csv).
- [Full JSON report](example-reports/azure-legacy-vm-report-20261127000000.json).

Generate fresh examples with `azure-legacy-vm-report --demo --all --no-open`.

## Network & privacy

- **Read-only Azure & pricing calls:** Contacts Azure Resource Manager (`management.azure.com` or selected `--cloud`) and the public Azure Retail Prices API (`prices.azure.com`; skip with `--offline-prices`).
- **Read-only enforcement:** Azure Resource Manager requests are restricted to GET and the read-only
  Resource Graph and Cost Management query POST endpoints. The tool does not install agents, enable
  extensions, enroll ESU, resize VMs or modify Azure resources. Report files are written locally.
- **Cached GitHub release check:** Checks `api.github.com/repos/danielfears/azure-legacy-vm-report/releases/latest` at most once per 24 hours (`2.5s` timeout, silent fail-open if blocked) to surface an update link when running an outdated version. Skipped automatically on `--demo` and `--offline-prices`, or disabled via `--no-update-check` / `AZURE_LEGACY_VM_REPORT_NO_UPDATE_CHECK=1`.
- **Upstream update notices:** The release check still targets the original project, not this private
  copy; its notices do not indicate whether these lifecycle additions are current.
- **Zero browser telemetry:** Generated HTML reports enforce `Content-Security-Policy: default-src 'none'` and make zero network requests when opened.
- **Local data handling:** Real reports can contain tenant and subscription identifiers, resource
  names, tags and cost data. Keep them out of Git, even in a private repository. Use environment
  variables for service principal secrets; do not commit credentials or populated local config files.

## Troubleshooting

| Symptom | Action |
|---|---|
| `azure-legacy-vm-report` is not found | Run `python -m pip install -e .` from the checkout, or use the platform launcher shown above. Confirm Python's scripts directory is on `PATH`. |
| Azure login or tenant access fails | Confirm `az` is installed, run `az login --use-device-code --allow-no-subscriptions`, and select the intended tenant with `--tenant`. Verify Reader access at the scanned scope. |
| Subscriptions are missing | Check tenant selection, RBAC and subscription filters. For management groups, use the group ID and verify hierarchy access; failures never broaden the scan to the whole tenant. |
| Actual costs or reservations are unavailable | Check the optional roles above and the report's collection issues. Fallback estimates and unchecked reservations are not equivalent to verified billed cost or RI coverage. |
| SQL or Windows versions are unknown | Review image evidence, SQL VM registration and collection issues; verify the installed version manually. |
| Resource Graph fails | Retry with `--no-arg` to use per-subscription ARM Compute discovery. This does not bypass Azure permissions. |
| No browser opens | Find the HTML file in the output directory and open it locally, or use `--open`. Use `--no-open` for unattended runs. |

Run `azure-legacy-vm-report --help` for the complete CLI reference. `--verbose` adds diagnostic
details; review logs for resource identifiers before sharing them. `--offline-prices` uses bundled
pricing and skips the update check, but live inventory still requires Azure connectivity.

For automation, use `--no-open` and check the exit code: **0** success, **1** failure (nothing
could be analysed), **2** invalid usage, **3** partial results with tenant errors, **130** interrupted.
Review collection issues even when report files were produced.

## Development & tests

```sh
python -m unittest discover -s tests -v
azure-legacy-vm-report --demo --all --no-open
```
