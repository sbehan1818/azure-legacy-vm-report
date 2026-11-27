"""Lifecycle inventory, scoping and read-only behaviour."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
import urllib.parse
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Mapping, Optional

from azure_legacy_vm_report.arm import ArmClient, ArmError
from azure_legacy_vm_report.cli import run_cli
from azure_legacy_vm_report.collect import CollectOptions, collect_tenant
from azure_legacy_vm_report.config import TenantSpec
from azure_legacy_vm_report.dates import UTC
from azure_legacy_vm_report.demo import SUB_CORE, SUB_DATA, TENANT_ALPHA, DemoTokens, DemoTransport
from azure_legacy_vm_report.lifecycle import assess_sql, assess_windows
from azure_legacy_vm_report.pricing import HikePolicy, PricingClient
from azure_legacy_vm_report.skus import classify_vm_sku
from azure_legacy_vm_report.transport import Response


class ScopeTransport(DemoTransport):
    def __init__(self, descendants: Optional[list] = None) -> None:
        super().__init__()
        self.descendants = descendants
        self.calls = []

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes], timeout: float,
    ) -> Response:
        path = urllib.parse.urlsplit(url).path
        self.calls.append((method, path, body))
        if path == "/providers/Microsoft.Management/managementGroups/demo/descendants":
            if self.descendants is None:
                return Response(403, {}, b'{"error":{"code":"AuthorizationFailed"}}')
            return Response(200, {}, json.dumps({"value": self.descendants}).encode())
        return super().request(method, url, headers, body, timeout)


def collect(transport: ScopeTransport, options: CollectOptions):
    return collect_tenant(
        TenantSpec(tenant_id=TENANT_ALPHA), tokens=DemoTokens(), transport=transport,
        endpoint="https://management.azure.com", pricing=PricingClient(transport, offline=True),
        policy=HikePolicy(), options=options,
    )


class InventoryParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_inventory = False
        self.rows = []

    def handle_starttag(self, tag, attrs) -> None:
        attrs = dict(attrs)
        if tag == "table" and attrs.get("id") == "all-vms-0":
            self.in_inventory = True
        elif tag == "tr" and self.in_inventory and "data-generation" in attrs:
            self.rows.append(attrs)

    def handle_endtag(self, tag) -> None:
        if tag == "table" and self.in_inventory:
            self.in_inventory = False


class LifecycleTests(unittest.TestCase):
    def test_inference_and_support_boundaries(self) -> None:
        row = {"imagePublisher": "MicrosoftSQLServer", "imageOffer": "SQL2016-WS2012R2",
               "imageSku": "Enterprise"}
        os = assess_windows(row, date(2026, 10, 13))
        self.assertEqual(os.product, "Windows Server 2012 R2")
        self.assertEqual(os.status, "Support ended; ESU period")
        self.assertEqual(assess_windows(row, date(2026, 10, 14)).status,
                         "Support and listed ESU period ended")
        self.assertEqual(assess_sql("SQL2016-WS2012R2", date(2026, 7, 14)).status,
                         "Supported; end announced")
        self.assertEqual(assess_sql("SQL2016-WS2012R2", date(2026, 7, 15)).status,
                         "Support ended; ESU period")
        self.assertEqual(assess_windows({"imagePublisher": "other", "imageSku": "2016"}, date.today()).product,
                         "Unknown")
        self.assertEqual(assess_windows({**row, "osType": "Linux"}, date.today()).product, "Unknown")
        self.assertEqual(assess_sql("custom-2016", date.today()).product, "Unknown")
        generic = classify_vm_sku("Standard_Z4_v3", include_modern_regional=True)
        self.assertIsNotNone(generic)
        self.assertTrue(generic.inferred)

    def test_demo_outputs_include_modern_vms_and_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            result = run_cli(["--demo", "--all", "--no-open", "--out-dir", tmp,
                              "--as-of", "2026-11-27"], stdout=io.StringIO(), stderr=err)
            self.assertEqual(result, 0, err.getvalue())
            payload = json.loads(next(Path(tmp).glob("*.json")).read_text(encoding="utf-8"))
            records = {v["name"]: v for v in payload["tenants"][0]["lifecycle_vms"]}
            self.assertEqual(records["vm-sql-legacy-01"]["finding_count"], 3)
            self.assertEqual(records["vm-sql-legacy-01"]["windows"]["product"], "Windows Server 2012 R2")
            self.assertEqual(records["vm-sql-legacy-01"]["sql"]["product"], "SQL Server 2016")
            self.assertEqual(records["vm-modern-v5-01"]["windows"]["product"], "Windows Server 2022")
            self.assertEqual(records["vm-modern-v5-01"]["sql"]["status"], "Unknown")
            self.assertEqual(records["vm-jump-b4ms-01"]["windows"]["product"], "Windows Server 2016")
            self.assertEqual(records["vm-jump-b4ms-01"]["sql"]["product"], "SQL Server 2016")
            html = next(Path(tmp).glob("*.html")).read_text(encoding="utf-8")
            self.assertIn("<title>Azure VM Lifecycle and Cost Report</title>", html)
            for heading in ("VM SKU lifecycle", "Windows OS lifecycle", "SQL Server lifecycle",
                            "Overlap: two or more findings", "All VM and scale set inventory"):
                self.assertIn(heading, html)
            parser = InventoryParser()
            parser.feed(html)
            self.assertEqual(len(parser.rows), len(records))
            matching = [row for row in parser.rows if row["data-generation"] == "v1"
                        and row["data-windows"] == "Windows Server 2016"
                        and row["data-sql"] == "SQL Server 2016"]
            self.assertEqual(len(matching), 1)
            self.assertTrue(any(row["data-generation"] == "v5" and row["data-sql"] == "Unknown"
                                for row in parser.rows))
            with next(Path(tmp).glob("*-lifecycle.csv")).open(encoding="utf-8-sig", newline="") as stream:
                rows = {r["name"]: r for r in csv.DictReader(stream)}
            self.assertEqual(rows["vm-sql-legacy-01"]["finding_count"], "3")
            self.assertEqual(rows["vm-modern-v5-01"]["sql_status"], "Unknown")

    def test_inventory_remains_when_no_skus_match_cost_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            result = run_cli(["--demo", "--no-open", "--out-dir", tmp, "--generation", "v4",
                              "--include-regional-skus"], stdout=io.StringIO(), stderr=err)
            self.assertEqual(result, 0, err.getvalue())
            html = next(Path(tmp).glob("*.html")).read_text(encoding="utf-8")
            self.assertIn("No legacy v1, v2 or v3 VM SKUs", html)
            parser = InventoryParser()
            parser.feed(html)
            self.assertTrue(any(row["data-generation"] == "v1" for row in parser.rows))
            self.assertTrue(any(row["data-generation"] == "v5" for row in parser.rows))

    def test_management_group_scopes_and_never_widens(self) -> None:
        items = [{"id": f"/subscriptions/{SUB_DATA}"}, {"id": "/providers/Microsoft.Management/managementGroups/child"}]
        transport = ScopeTransport(items)
        data = collect(transport, CollectOptions(management_group="demo",
                                                  as_of=datetime(2026, 11, 27, tzinfo=UTC)))
        self.assertFalse(data.fatal)
        self.assertTrue(data.lifecycle_vms)
        self.assertEqual({vm.subscription_id for vm in data.lifecycle_vms}, {SUB_DATA})
        self.assertTrue(all(
            method == "GET" or (method == "POST" and (
                path == "/providers/Microsoft.ResourceGraph/resources" or path.endswith("/providers/Microsoft.CostManagement/query")
            )) for method, path, _ in transport.calls
        ))
        graph_requests = [json.loads(body) for method, path, body in transport.calls
                          if path == "/providers/Microsoft.ResourceGraph/resources" and body]
        self.assertTrue(all(request["subscriptions"] == [SUB_DATA] for request in graph_requests))
        self.assertTrue(all(SUB_CORE not in path for _, path, _ in transport.calls))

        for descendants in (None, [], items):
            with self.subTest(descendants=descendants):
                transport = ScopeTransport(descendants)
                options = CollectOptions(management_group="demo", subscription_filter=(SUB_CORE,))
                data = collect(transport, options)
                self.assertTrue(data.fatal)
                self.assertFalse(any(path == "/providers/Microsoft.ResourceGraph/resources"
                                     for _, path, _ in transport.calls))

    def test_subscription_scope_and_unavailable_sql_inventory(self) -> None:
        class DeniedSql(ScopeTransport):
            def request(self, method, url, headers, body, timeout):
                if urllib.parse.urlsplit(url).path.endswith("/providers/Microsoft.SqlVirtualMachine/sqlVirtualMachines"):
                    return Response(403, {}, b'{"error":{"code":"AuthorizationFailed"}}')
                return super().request(method, url, headers, body, timeout)

        data = collect(DeniedSql(), CollectOptions(subscription_filter=(SUB_DATA,)))
        self.assertFalse(data.fatal)
        self.assertEqual({vm.subscription_id for vm in data.lifecycle_vms}, {SUB_DATA})
        sql_vm = next(vm for vm in data.lifecycle_vms if vm.name == "vm-sql-legacy-01")
        self.assertEqual(sql_vm.sql_registration, "Unavailable")
        self.assertEqual(sql_vm.sql.product, "Unknown")
        self.assertTrue(any(issue.feature == "sql-inventory" for issue in data.issues))

    def test_management_group_pagination(self) -> None:
        class PagedScope(ScopeTransport):
            def request(self, method, url, headers, body, timeout):
                parsed = urllib.parse.urlsplit(url)
                if parsed.path == "/providers/Microsoft.Management/managementGroups/demo/descendants":
                    if "page=2" in parsed.query:
                        payload = {"value": [{"id": f"/subscriptions/{SUB_DATA}"}]}
                    else:
                        payload = {
                            "value": [{"id": f"/subscriptions/{SUB_CORE}"}],
                            "nextLink": "https://management.azure.com/providers/Microsoft.Management/"
                                        "managementGroups/demo/descendants?page=2",
                        }
                    return Response(200, {}, json.dumps(payload).encode())
                return super().request(method, url, headers, body, timeout)

        data = collect(PagedScope(), CollectOptions(management_group="demo"))
        self.assertFalse(data.fatal)
        self.assertEqual({vm.subscription_id for vm in data.lifecycle_vms}, {SUB_CORE, SUB_DATA})

    def test_arm_rejects_non_read_requests(self) -> None:
        transport = ScopeTransport([])
        client = ArmClient(TENANT_ALPHA, DemoTokens(), "https://management.azure.com", transport)
        with self.assertRaises(ArmError):
            client.post_json("/subscriptions/" + SUB_CORE + "/providers/Microsoft.Compute/virtualMachines/x",
                             "2024-07-01", {})
        self.assertFalse(transport.calls)


if __name__ == "__main__":
    unittest.main()
