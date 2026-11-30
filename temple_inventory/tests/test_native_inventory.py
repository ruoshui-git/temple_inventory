"""Rollback-only native integration runner.

Run with bench --site SITE execute
temple_inventory.tests.test_native_inventory.run. No reset or sample install occurs.
"""

import unittest
from unittest.mock import patch

import frappe

from temple_inventory.tests.test_activity_types import ActivityTypeTests
from temple_inventory.tests.test_adversarial import AdversarialTests
from temple_inventory.tests.test_browse_golden import BrowseGoldenTests
from temple_inventory.tests.test_catalog_batches import CatalogBatchesTests
from temple_inventory.tests.test_catalog_images import CatalogImagesTests
from temple_inventory.tests.test_catalog_items import CatalogItemsTests
from temple_inventory.tests.test_catalog_lifecycle import CatalogLifecycleTests
from temple_inventory.tests.test_catalog_pickers import CatalogPickersTests
from temple_inventory.tests.test_catalog_units import CatalogUnitsTests
from temple_inventory.tests.test_configuration import ConfigurationTests
from temple_inventory.tests.test_environment import EnvironmentTests
from temple_inventory.tests.test_furniture_seed import (
	FurnitureSeedIntegrationTests,
	FurnitureSeedUnitTests,
)
from temple_inventory.tests.test_imports import ItemImportTests
from temple_inventory.tests.test_initial_count import InitialCountTests
from temple_inventory.tests.test_item_images import ItemImageTests
from temple_inventory.tests.test_native_documents import NativeDocumentTests
from temple_inventory.tests.test_native_reports_as_of import NativeReportsAsOfTests
from temple_inventory.tests.test_native_reports_cache import NativeReportsCacheTests
from temple_inventory.tests.test_native_reports_expiry import NativeReportsExpiryTests
from temple_inventory.tests.test_native_reports_exports import NativeReportsExportsTests
from temple_inventory.tests.test_native_reports_filters import NativeReportsFiltersTests
from temple_inventory.tests.test_native_reports_loans import NativeReportsLoansTests
from temple_inventory.tests.test_native_reports_projections import NativeReportsProjectionsTests
from temple_inventory.tests.test_native_samples import (
	NativeSampleAttachmentTests,
	NativeSampleCatalogTests,
	NativeSampleTests,
	SampleGeneratorUnitTests,
	SampleMediaTests,
)
from temple_inventory.tests.test_native_warehouses import NativeWarehouseTests
from temple_inventory.tests.test_notifications import NotificationTests
from temple_inventory.tests.test_opening import OpeningStockTests
from temple_inventory.tests.test_opening_import import OpeningStockImportTests
from temple_inventory.tests.test_permissions import PermissionTests
from temple_inventory.tests.test_printing import PrintingTests
from temple_inventory.tests.test_read_performance import ReadPerformanceTests
from temple_inventory.tests.test_schema_audit import SchemaAuditTests
from temple_inventory.tests.test_search_scope import SearchScopeTests
from temple_inventory.tests.test_serial_reports import SerialReportTests
from temple_inventory.tests.test_serial_tracking import SerialTrackingTests
from temple_inventory.tests.test_table_preferences import TablePreferenceTests
from temple_inventory.tests.test_units import UnitTests
from temple_inventory.tests.test_warehouse_rename import WarehouseRenameTests


def _rollback_audit_snapshot():
	settings = frappe.db.sql(
		"select field, value from tabSingles where doctype='Temple Inventory Settings' order by field",
		as_dict=True,
	)
	counts = {
		doctype: frappe.db.count(doctype)
		for doctype in (
			"Warehouse",
			"Item",
			"Batch",
			"Stock Entry",
			"Stock Reconciliation",
			"Stock Ledger Entry",
			"Serial and Batch Bundle",
		)
	}
	return {"settings": [dict(row) for row in settings], "counts": counts}


def run(test_name=None):
	selected_names = {test_name} if isinstance(test_name, str) else set(test_name or ())
	suite = unittest.TestSuite()
	for case in (
		CatalogBatchesTests,
		CatalogImagesTests,
		CatalogItemsTests,
		CatalogLifecycleTests,
		CatalogPickersTests,
		CatalogUnitsTests,
		NativeReportsAsOfTests,
		NativeReportsCacheTests,
		NativeReportsExportsTests,
		NativeReportsExpiryTests,
		NativeReportsFiltersTests,
		NativeReportsLoansTests,
		NativeReportsProjectionsTests,
		NativeDocumentTests,
		AdversarialTests,
		OpeningStockTests,
		OpeningStockImportTests,
		InitialCountTests,
		BrowseGoldenTests,
		ConfigurationTests,
		NativeWarehouseTests,
		ItemImageTests,
		SampleMediaTests,
		SampleGeneratorUnitTests,
		NativeSampleAttachmentTests,
		NativeSampleCatalogTests,
		NativeSampleTests,
		TablePreferenceTests,
		NotificationTests,
		UnitTests,
		EnvironmentTests,
		FurnitureSeedUnitTests,
		FurnitureSeedIntegrationTests,
		SchemaAuditTests,
		SearchScopeTests,
		SerialTrackingTests,
		SerialReportTests,
		PrintingTests,
		ReadPerformanceTests,
		ActivityTypeTests,
		PermissionTests,
		WarehouseRenameTests,
		ItemImportTests,
	):
		# Feature suites inherit the shared savepoint setup and helpers. Run their
		# own scenarios once; the base document cases already run above.
		suite.addTests(
			test
			for test in unittest.defaultTestLoader.loadTestsFromTestCase(case)
			if test._testMethodName in case.__dict__
			and (not selected_names or test._testMethodName in selected_names)
		)
	if not suite.countTestCases():
		raise ValueError(f"No native inventory scenario matches test_name: {sorted(selected_names)}")
	previous_in_test = getattr(frappe.flags, "in_test", False)
	frappe.flags.in_test = True
	audit_before = _rollback_audit_snapshot()
	result = None
	try:
		# This command runs inside `bench execute`, which commits on successful
		# return. Keep every fixture in one owned transaction and reject any
		# inner commit so the command's outer commit has nothing to persist.
		with patch.object(
			frappe.db, "commit", side_effect=AssertionError("native inventory tests may not commit")
		):
			result = unittest.TextTestRunner(verbosity=2, durations=20).run(suite)
		if not result.wasSuccessful():
			raise AssertionError("Native inventory integration tests failed")
	finally:
		frappe.db.rollback()
		frappe.flags.in_test = previous_in_test
	audit_after = _rollback_audit_snapshot()
	if audit_after != audit_before:
		raise AssertionError(
			f"Rollback-only native tests changed persistent data: {audit_before!r} -> {audit_after!r}"
		)
	return {
		"tests": result.testsRun,
		"failures": len(result.failures),
		"errors": len(result.errors),
		"rollback_audit": {"before": audit_before, "after": audit_after},
	}
