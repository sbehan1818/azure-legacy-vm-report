"""Best-effort lifecycle assessment from Azure resource metadata."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Dict, Mapping, Optional, Tuple

CATALOG_CHECKED = "2026-11-27"
WINDOWS_ESU = "https://learn.microsoft.com/en-us/lifecycle/faq/extended-security-updates"
SQL_ESU = "https://learn.microsoft.com/en-us/lifecycle/faq/sql-server-extended-security-updates"
SKU_SOURCE = "https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirements-and-capacity-restrictions"

# Dates are Microsoft-published calendar dates, rather than the UTC end-of-day
# timestamps shown in some lifecycle pages.
WINDOWS_DATES: Dict[str, Tuple[str, str, str]] = {
    "2008": ("2020-01-14", "2024-01-09", "windows-server-2008"),
    "2008 R2": ("2020-01-14", "2024-01-09", "windows-server-2008-r2"),
    "2012": ("2023-10-10", "2026-10-13", "windows-server-2012"),
    "2012 R2": ("2023-10-10", "2026-10-13", "windows-server-2012-r2"),
    "2016": ("2027-01-12", "2030-01-08", "windows-server-2016"),
    "2019": ("2029-01-09", "", "windows-server-2019"),
    "2022": ("2031-10-14", "", "windows-server-2022"),
    "2025": ("2034-11-14", "", "windows-server-2025"),
}
SQL_DATES: Dict[str, Tuple[str, str, str]] = {
    "2008": ("2019-07-09", "", "microsoft-sql-server-2008"),
    "2008 R2": ("2019-07-09", "", "microsoft-sql-server-2008-r2"),
    "2012": ("2022-07-12", "2025-07-08", "microsoft-sql-server-2012"),
    "2014": ("2024-07-09", "2027-07-12", "sql-server-2014"),
    "2016": ("2026-07-14", "2029-07-17", "sql-server-2016"),
    "2017": ("2027-10-12", "", "sql-server-2017"),
    "2019": ("2030-01-08", "", "sql-server-2019"),
    "2022": ("2033-01-11", "", "sql-server-2022"),
    "2025": ("2036-01-06", "", "sql-server-2025"),
}


@dataclass(frozen=True)
class ProductLifecycle:
    product: str = "Unknown"
    support_end: str = ""
    esu_start: str = ""
    esu_end: str = ""
    status: str = "Unknown"
    source: str = ""
    esu_source: str = ""
    evidence: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _assess(kind: str, version: str, evidence: str, as_of: date) -> ProductLifecycle:
    catalog = WINDOWS_DATES if kind == "Windows Server" else SQL_DATES
    entry = catalog.get(version)
    if not entry:
        return ProductLifecycle(evidence=evidence)
    end, esu_end, slug = entry
    if as_of <= date.fromisoformat(end):
        status = "Supported; end announced"
    elif esu_end and as_of <= date.fromisoformat(esu_end):
        status = "Support ended; ESU period"
    elif esu_end:
        status = "Support and listed ESU period ended"
    else:
        status = "Support ended; ESU end unknown"
    return ProductLifecycle(
        product=f"{kind} {version}", support_end=end, esu_start=end if esu_end else "",
        esu_end=esu_end, status=status,
        source=f"https://learn.microsoft.com/en-us/lifecycle/products/{slug}",
        esu_source=(WINDOWS_ESU if kind == "Windows Server" else SQL_ESU)
        if esu_end and not (kind == "SQL Server" and version == "2012") else "",
        evidence=evidence,
    )


def assess_windows(row: Mapping[str, Any], as_of: date) -> ProductLifecycle:
    publisher = str(row.get("imagePublisher") or "").lower()
    offer = str(row.get("imageOffer") or "")
    sku = str(row.get("imageSku") or "")
    evidence = f"Image: {publisher}/{offer}/{sku}" if publisher or offer or sku else "Image metadata unavailable"
    version = ""
    if str(row.get("osType") or "").lower() == "linux":
        return ProductLifecycle(evidence=f"OS type Linux; {evidence}")
    if publisher == "microsoftwindowsserver" and offer.lower() == "windowsserver":
        match = re.match(r"^(2008|2012|2016|2019|2022|2025)(?:[-_](r2))?(?:[-_]|$)", sku, re.I)
        if match:
            version = match.group(1) + (" R2" if match.group(2) else "")
    elif publisher == "microsoftsqlserver":
        match = re.search(r"(?:^|[-_])WS(2008|2012|2016|2019|2022|2025)(R2)?(?:[-_]|$)", offer, re.I)
        if match:
            version = match.group(1) + (" R2" if match.group(2) else "")
    return _assess("Windows Server", version, evidence, as_of)


def assess_sql(offer: str, as_of: date) -> ProductLifecycle:
    evidence = f"SQL VM image offer: {offer}" if offer else "No SQL VM image offer available"
    match = re.match(r"^SQL(2008|2012|2014|2016|2017|2019|2022|2025)(R2)?(?:[-_]|$)", offer, re.I)
    version = match.group(1) + (" R2" if match.group(2) else "") if match else ""
    return _assess("SQL Server", version, evidence, as_of)


@dataclass(frozen=True)
class LifecycleVm:
    resource_id: str
    name: str
    resource_type: str
    subscription_id: str
    subscription_name: str
    resource_group: str
    region: str
    sku: str
    os_type: str
    windows: ProductLifecycle
    sql: ProductLifecycle
    sql_registration: str
    sku_status: str
    sku_retirement: str
    sku_hike_pct: Optional[float]
    sku_hike_reason: str
    sku_source: str
    sku_has_finding: bool

    @property
    def finding_count(self) -> int:
        return sum((self.sku_has_finding, bool(self.windows.support_end), bool(self.sql.support_end)))

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["finding_count"] = self.finding_count
        data["catalog_checked"] = CATALOG_CHECKED
        return data
