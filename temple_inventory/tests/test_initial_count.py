"""Native ledger regression tests for the initial-count API."""

from json import dumps
from unittest.mock import patch
from uuid import uuid4

import erpnext
import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost
from erpnext.stock.utils import get_stock_balance
from frappe.utils import add_days, get_time, nowdate

from temple_inventory import catalog, counts, native_api
from temple_inventory.tests.test_native_documents import NativeDocumentFixture

RECONCILIATION = "Stock Reconciliation"
REPOST = "Repost Item Valuation"


class InitialCountTests(NativeDocumentFixture):
	def setUp(self):
		from temple_inventory import initial_count

		self.addCleanup(frappe.clear_document_cache, "Company", self.company)
		super().setUp()
		self.api = initial_count
		self.day = add_days(nowdate(), -2)
		erpnext.is_perpetual_inventory_enabled(self.company)
		self.enterContext(patch.dict(frappe.local.enable_perpetual_inventory, {self.company: 0}))
		frappe.db.set_value("Company", self.company, "enable_perpetual_inventory", 0)
		frappe.clear_document_cache("Company", self.company)

	def _row(self, qty, valuation_rate=None, *, item=None, batch=None):
		row = {"item_code": item or self.item, "qty": qty}
		if valuation_rate is not None:
			row["valuation_rate"] = valuation_rate
		if batch is not None:
			row["batch_no"] = batch
		return row

	def _opening(self, warehouse, *rows, when="08:00:00"):
		doc = frappe.get_doc(
			{
				"doctype": RECONCILIATION,
				"purpose": "Opening Stock",
				"company": self.company,
				"posting_date": self.day,
				"posting_time": when,
				"set_posting_time": 1,
				"items": [{"warehouse": warehouse, **row} for row in rows],
			}
		).insert()
		doc.submit()
		return doc

	def _movement(self, kind, qty, source=None, target=None, *, when="11:00:00"):
		return self.submit(
			self.create(
				self.movement(
					kind,
					qty,
					source,
					target,
					posting_date=self.day,
					posting_time=when,
					set_posting_time=1,
					ti_time_mode="Manual",
				)
			)
		)

	def _room(self, warehouse, *rows, when=None):
		room = {"warehouse": warehouse, "rows": list(rows)}
		if when:
			room.update(posting_date=self.day, posting_time=when)
		return room

	def _state(self):
		return self.api.state(warehouses=[self.a, self.b])["rooms"]

	def _replace(self, rooms, before, request_id=None):
		return self.api.replace_openings(
			rooms=rooms,
			expected={room["warehouse"]: before[room["warehouse"]]["digest"] for room in rooms},
			request_id=request_id or str(uuid4()),
		)

	def _assert_native_balance(self, warehouse, qty, rate, *, item=None, batch=None):
		item = item or self.item
		self.assertEqual(get_stock_balance(item, warehouse, with_valuation_rate=True), (qty, rate))
		bin_qty = frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty")
		self.assertEqual(bin_qty or 0, qty)
		if batch:
			self.assertEqual(get_batch_qty(batch, warehouse, item, for_stock_levels=True), qty)

	def _queued_repost(self, *, warehouse=None, voucher=None, status="Queued"):
		doc = frappe.get_doc(
			{
				"doctype": REPOST,
				"name": f"TI-COUNT-REPOST-{uuid4()}",
				"company": self.company,
				"based_on": "Item and Warehouse" if warehouse else "Transaction",
				"warehouse": warehouse,
				"item_code": self.item if warehouse else None,
				"voucher_type": voucher.doctype if voucher else None,
				"voucher_no": voucher.name if voucher else None,
				"posting_date": self.day,
				"posting_time": "08:00:00",
				"docstatus": 1,
				"status": status,
			}
		)
		doc.db_insert()
		return doc.name

	def _assert_opening(self, state, warehouse, name, expected_rows):
		room = state[warehouse]
		self.assertEqual(room["other_documents"], [])
		self.assertEqual([opening["name"] for opening in room["openings"]], [name])
		self.assertEqual(room["balances"], expected_rows)
		self.assertEqual(room["openings"][0]["rows"], expected_rows)
		self.assertEqual(
			frappe.db.get_value(RECONCILIATION, name, ["purpose", "docstatus"]), ("Opening Stock", 1)
		)
		ledger = frappe.get_all(
			"Stock Ledger Entry",
			filters={"warehouse": warehouse},
			fields=["voucher_type", "voucher_no", "is_cancelled"],
		)
		self.assertEqual(
			{(row.voucher_type, row.voucher_no, row.is_cancelled) for row in ledger},
			{(RECONCILIATION, name, 0)},
		)

	def _batch_item(self):
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
		item = catalog.save_item(
			{
				"item_code": f"TI-COUNT-BATCH-{self.token}",
				"item_name": "Initial count batch item",
				"stock_uom": "Nos",
				"has_batch_no": 1,
				"has_expiry_date": 1,
			}
		)["item_code"]
		batch = catalog.create_batch(
			item,
			f"TI-COUNT-BATCH-{self.token}",
			manufacturing_date=self.day,
			expiry_date=add_days(nowdate(), 60),
		)["name"]
		return item, batch

	def _weight_item(self):
		return (
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": f"TI-COUNT-WEIGHT-{self.token}",
					"item_name": "Initial count weight item",
					"stock_uom": "Pound",
					"item_group": "All Item Groups",
					"is_stock_item": 1,
					"valuation_rate": 8,
				}
			)
			.insert()
			.name
		)

	def _recount(self):
		when = "10:00:00"
		baseline = counts.count_baseline(f"{self.day} {when}")["rows"]
		self.assertEqual([(row["item_code"], row["warehouse"]) for row in baseline], [(self.item, self.a)])
		baseline[0].update(actual_qty=8, review_state="Reviewed", reason="Initial count recount")
		draft = counts.save_count(
			str(uuid4()),
			{
				"company": self.company,
				"posting_date": self.day,
				"posting_time": when,
				"ti_time_mode": "Historical",
				"ti_count_review": baseline,
			},
		)
		native_api.submit_document(RECONCILIATION, draft["name"], draft["version"])
		return frappe.get_doc(RECONCILIATION, draft["name"])

	def _dependent_stock_names(self, voucher_names):
		linked = {}
		for doctype, field in (
			("Stock Reconciliation Item", "parent"),
			("Inventory Count Review", "parent"),
			("Stock Entry Detail", "parent"),
			("Stock Ledger Entry", "voucher_no"),
			("Serial and Batch Bundle", "voucher_no"),
			("Repost Item Valuation", "voucher_no"),
			("Comment", "reference_name"),
		):
			linked[doctype] = frappe.get_all(
				doctype, filters={field: ["in", voucher_names]}, pluck="name", limit_page_length=0
			)
		bundles = linked["Serial and Batch Bundle"]
		linked["Serial and Batch Entry"] = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": ["in", bundles]}, pluck="name", limit_page_length=0
		)
		return linked

	def test_initial_count_reset_folds_native_history_and_preserves_balances(self):
		original = self._opening(self.a, self._row(10, 10))
		original.cancel()
		amended = native_api.amend_document(RECONCILIATION, original.name, original.modified, str(uuid4()))
		amended = native_api.submit_document(RECONCILIATION, amended["name"], amended["version"])
		recount = self._recount()
		batch_item, batch = self._batch_item()
		batch_opening = self._opening(self.a, self._row(6, 7, item=batch_item, batch=batch), when="09:00:00")
		transfer = self._movement("Transfer", 3, self.a, self.b)
		issue = self._movement("Issue", 1, self.a, when="12:00:00")
		original.add_comment("Comment", text=f"Initial count fixture {self.token}")
		pending = frappe.get_all(
			"Repost Item Valuation",
			filters={"warehouse": ["in", [self.a, self.b]], "docstatus": 1, "status": "Queued"},
			pluck="name",
		)
		if pending:
			with (
				patch.object(frappe, "in_test", True),
				patch.object(frappe.db, "MAX_WRITES_PER_TRANSACTION", frappe.db.MAX_WRITES_PER_TRANSACTION),
				patch.dict(frappe.flags),
			):
				for name in pending:
					repost(frappe.get_doc("Repost Item Valuation", name))
		masters = (
			("Warehouse", self.a),
			("Warehouse", self.b),
			("Item", self.item),
			("Item", batch_item),
			("Batch", batch),
		)
		master_values = {key: frappe.get_doc(*key).as_dict() for key in masters}
		documents = {
			original.name: (RECONCILIATION, "Opening Stock", None, 2),
			amended.name: (RECONCILIATION, "Opening Stock", None, 1),
			batch_opening.name: (RECONCILIATION, "Opening Stock", None, 1),
			recount.name: (RECONCILIATION, "Stock Reconciliation", None, 1),
			transfer.name: ("Stock Entry", "Material Transfer", "Transfer", 1),
			issue.name: ("Stock Entry", "Material Issue", "Issue", 1),
		}
		linked = self._dependent_stock_names(list(documents))
		for doctype in (
			"Stock Reconciliation Item",
			"Inventory Count Review",
			"Stock Entry Detail",
			"Stock Ledger Entry",
			"Serial and Batch Bundle",
			"Serial and Batch Entry",
			"Comment",
		):
			self.assertTrue(linked[doctype], doctype)
		state = self.api.state()
		self.assertEqual(set(state["rooms"]), {self.a, self.b})
		self.assertTrue(state["summary"]["reset_needed"])
		self.assertEqual(len(state["rooms"][self.a]["openings"]), 2)
		self.assertEqual({row["name"] for row in state["rooms"][self.b]["other_documents"]}, {transfer.name})
		self._assert_native_balance(self.a, 4, 10)
		self._assert_native_balance(self.b, 3, 10)
		self._assert_native_balance(self.a, 6, 7, item=batch_item, batch=batch)

		plan = self.api.reset()
		self.assertTrue(plan["dry_run"])
		self.assertTrue(plan["confirm"], plan["blockers"])
		self.assertEqual(plan["blockers"], [])
		self.assertEqual(
			{
				row["name"]: (row["doctype"], row["purpose"], row["movement_kind"], row["docstatus"])
				for row in plan["documents"]
				if row["doctype"] != REPOST
			},
			documents,
		)
		self.assertEqual(set(plan["rooms"]), {self.a, self.b})
		for warehouse, when in ((self.a, "08:00:00"), (self.b, "11:00:00")):
			room = plan["rooms"][warehouse]
			self.assertEqual(room["before"], state["rooms"][warehouse]["balances"])
			self.assertEqual(room["after"], room["before"])
			self.assertEqual(room["posting_date"], self.day)
			self.assertEqual(get_time(room["posting_time"]), get_time(when))
		self.assertEqual(self.api.state(), state, "dry run must leave the entire fixture unchanged")

		result = self.api.reset(dry_run=0, confirm=plan["confirm"])
		self.assertFalse(result["dry_run"])
		self.assertEqual(set(result["openings"]), {self.a, self.b})
		after = self.api.state()
		self.assertFalse(after["summary"]["reset_needed"])
		for warehouse, name in result["openings"].items():
			self.assertNotIn(name, documents)
			self._assert_opening(after["rooms"], warehouse, name, plan["rooms"][warehouse]["before"])
			opening = after["rooms"][warehouse]["openings"][0]
			self.assertEqual(opening["posting_date"], plan["rooms"][warehouse]["posting_date"])
			self.assertEqual(opening["posting_time"], plan["rooms"][warehouse]["posting_time"])
		for name, (doctype, *_fields) in documents.items():
			self.assertFalse(frappe.db.exists(doctype, name), name)
		for doctype, names in linked.items():
			if names:
				self.assertFalse(frappe.db.exists(doctype, {"name": ["in", names]}), doctype)
		current_masters = {key: frappe.get_doc(*key).as_dict() for key in masters}
		for masters_by_key in (current_masters, master_values):
			batch_master = masters_by_key["Batch", batch]
			batch_master.pop("reference_doctype", None)
			batch_master.pop("reference_name", None)
		self.assertEqual(current_masters, master_values)
		self.assertNotIn(frappe.db.get_value("Batch", batch, "reference_name"), documents)
		self._assert_native_balance(self.a, 4, 10)
		self._assert_native_balance(self.b, 3, 10)
		self._assert_native_balance(self.a, 6, 7, item=batch_item, batch=batch)
		clean = self.api.reset()
		self.assertEqual(clean["documents"], [])
		self.assertEqual(clean["rooms"], {})

	def test_initial_count_reset_requires_the_current_confirmation(self):
		entry = self._movement("Receive", 2)
		plan = self.api.reset()
		self.assertEqual([row["name"] for row in plan["documents"]], [entry.name])
		self.assertTrue(plan["confirm"], plan["blockers"])
		with self.assertRaises(frappe.ValidationError):
			self.api.reset(dry_run=0)
		self.assertTrue(frappe.db.exists("Stock Entry", entry.name))
		frappe.db.set_value("Stock Entry", entry.name, "remarks", f"Modified {self.token}")
		changed = self.api.reset()
		self.assertEqual(changed["rooms"], plan["rooms"])
		self.assertNotEqual(changed["confirm"], plan["confirm"])
		with self.assertRaises(frappe.ValidationError):
			self.api.reset(dry_run=0, confirm=plan["confirm"])
		self.assertEqual(self.api.reset(), changed)
		self._assert_native_balance(self.a, 2, 10)

	def test_initial_count_ignores_out_of_scope_history_and_blocks_cross_scope_vouchers(self):
		outside = frappe.get_doc(
			{"doctype": "Stock Entry", "name": f"TI-OUTSIDE-{self.token}", "company": self.company}
		)
		outside.append("items", {"t_warehouse": self.loan_leaf, "item_code": self.item, "qty": 1})
		outside.db_insert()
		for row in outside.items:
			row.db_insert()
		self.assertEqual(self.api.state()["rooms"], {})
		with self.assertRaises(frappe.ValidationError):
			self.api.state(warehouses=[self.loan_leaf])
		self._movement("Receive", 2)
		preview = self.api.reset()
		self.assertTrue(preview["confirm"], preview["blockers"])
		self.api.reset(dry_run=0, confirm=preview["confirm"])
		self.assertTrue(frappe.db.exists("Stock Entry", outside.name))
		self.assertTrue(frappe.db.exists("Stock Entry Detail", outside.items[0].name))

		loan = self.loan()
		preview = self.api.reset()
		self.assertIsNone(preview["confirm"])
		self.assertTrue(
			any(row["name"] == loan.name and "outside" in row["reason"] for row in preview["blockers"]),
			preview["blockers"],
		)
		self.assertTrue(frappe.db.exists("Stock Entry", loan.name))

	def test_initial_count_supersedes_pending_reposts_with_scheduler_disabled(self):
		frappe.db.set_single_value("System Settings", "enable_scheduler", 0)
		frappe.db.set_value("Company", self.company, "enable_perpetual_inventory", 1)
		frappe.local.enable_perpetual_inventory[self.company] = 1
		opening = self._opening(self.a, self._row(5, 0))
		recount = self._recount()
		in_scope = {
			self._queued_repost(warehouse=self.a),
			self._queued_repost(voucher=recount, status="In Progress"),
		}
		unrelated = self._queued_repost(warehouse=self.loan_leaf)
		cross_scope = self._queued_repost(warehouse=self.a)
		frappe.db.set_value(
			REPOST,
			cross_scope,
			"items_to_be_repost",
			dumps([{"item_code": self.item, "warehouse": self.loan_leaf}]),
		)
		blocked = self.api.reset()
		self.assertIsNone(blocked["confirm"])
		self.assertTrue(
			any(row["name"] == cross_scope and "outside" in row["reason"] for row in blocked["blockers"]),
			blocked["blockers"],
		)
		frappe.db.delete(REPOST, {"name": cross_scope})
		preview = self.api.reset()
		self.assertTrue(preview["confirm"], preview["blockers"])
		self.assertTrue(in_scope <= {row["name"] for row in preview["documents"] if row["doctype"] == REPOST})
		result = self.api.reset(dry_run=0, confirm=preview["confirm"])
		for name in in_scope:
			self.assertFalse(frappe.db.exists(REPOST, name))
		self.assertFalse(frappe.db.exists(RECONCILIATION, opening.name))
		self.assertTrue(frappe.db.exists(REPOST, unrelated))
		voucher = frappe.get_doc(RECONCILIATION, result["openings"][self.a])
		pending = self._queued_repost(voucher=voucher)
		self._replace([self._room(self.a, self._row(8, 0))], self._state())
		self.assertFalse(frappe.db.exists(REPOST, pending))
		self._replace([self._room(self.a, self._row(9, 0))], self._state())
		self._assert_native_balance(self.a, 9, 0)

	def test_initial_count_attachment_added_after_preview_invalidates_confirmation(self):
		entry = self._movement("Receive", 2)
		before = self.api.reset()
		self.assertTrue(before["confirm"], before["blockers"])
		attachment = frappe.get_doc(
			{
				"doctype": "File",
				"name": f"TI-COUNT-FILE-{self.token}",
				"file_name": "count.csv",
				"file_url": f"/private/files/initial-count-{self.token}.csv",
				"is_private": 1,
				"attached_to_doctype": "Stock Entry",
				"attached_to_name": entry.name,
			}
		)
		attachment.db_insert()
		after = self.api.reset()
		self.assertEqual(before["rooms"], after["rooms"])
		self.assertNotEqual(before["confirm"], after["confirm"])
		self.assertEqual(
			[(row["name"], row["file_url"], row["is_private"]) for row in after["manifest"]["File"]],
			[(attachment.name, attachment.file_url, 1)],
		)
		with self.assertRaises(frappe.ValidationError):
			self.api.reset(dry_run=0, confirm=before["confirm"])
		self.assertTrue(frappe.db.exists("File", attachment.name))
		self.api.reset(dry_run=0, confirm=after["confirm"])
		self.assertFalse(frappe.db.exists("File", attachment.name))

	def test_initial_count_reset_blocks_unreproducible_native_values_and_mixed_layers(self):
		self._movement("Receive", 2)
		bin_name = frappe.db.get_value("Bin", {"warehouse": self.a, "item_code": self.item})
		sle_name = frappe.db.get_value("Stock Ledger Entry", {"warehouse": self.a, "item_code": self.item})
		self.assertTrue(self.api.reset()["confirm"])
		frappe.db.set_value("Bin", bin_name, "stock_value", 1)
		preview = self.api.reset()
		self.assertIsNone(preview["confirm"])
		self.assertTrue(
			any("native stock quantities or values" in row["reason"] for row in preview["blockers"])
		)
		frappe.db.set_value("Bin", bin_name, "stock_value", 20)
		frappe.db.set_value("Stock Ledger Entry", sle_name, "stock_queue", "[[1, 5], [1, 15]]")
		preview = self.api.reset()
		self.assertIsNone(preview["confirm"])
		self.assertTrue(any("Mixed stock valuation layers" in row["reason"] for row in preview["blockers"]))

	def test_initial_count_reset_distinguishes_mixed_batch_rates_from_zero_valued_batches(self):
		self._movement("Receive", 2)
		item, batch = self._batch_item()
		second = catalog.create_batch(
			item, f"{batch}-2", manufacturing_date=self.day, expiry_date=add_days(nowdate(), 90)
		)["name"]
		self._opening(
			self.a, self._row(2, 2, item=item, batch=batch), self._row(2, 8, item=item, batch=second)
		)
		self._opening(
			self.b, self._row(2, 0, item=item, batch=batch), self._row(2, 0, item=item, batch=second)
		)
		preview = self.api.reset()
		self.assertIsNone(preview["confirm"])
		self.assertEqual(
			[row["name"] for row in preview["blockers"] if "Mixed stock valuation layers" in row["reason"]],
			[self.a],
			preview["blockers"],
		)

	def test_initial_count_reset_blocks_stock_entry_project_and_pick_list_side_effects(self):
		entry = self._movement("Receive", 2)
		line = frappe.db.get_value("Stock Entry Detail", {"parent": entry.name})
		for field, label in (("project", "Project"), ("pick_list_item", "Pick List")):
			with self.subTest(field=field):
				frappe.db.set_value("Stock Entry Detail", line, field, f"TI-REFERENCE-{self.token}")
				preview = self.api.reset()
				self.assertIsNone(preview["confirm"])
				self.assertTrue(
					any(row["name"] == entry.name and label in row["reason"] for row in preview["blockers"]),
					preview["blockers"],
				)
				frappe.db.set_value("Stock Entry Detail", line, field, None)
		self.assertTrue(self.api.reset()["confirm"])

	def test_initial_count_reset_preview_checks_target_eligibility(self):
		self._movement("Receive", 2)
		for field, original, invalid in (
			("disabled", 0, 1),
			("is_stock_item", 1, 0),
			("has_serial_no", 0, 1),
		):
			with self.subTest(field=field):
				frappe.db.set_value("Item", self.item, field, invalid)
				preview = self.api.reset()
				self.assertIsNone(preview["confirm"])
				self.assertTrue(any(self.item in row["reason"] for row in preview["blockers"]))
				frappe.db.set_value("Item", self.item, field, original)
		self.assertTrue(self.api.reset()["confirm"])
		item, batch = self._batch_item()
		self._opening(self.a, self._row(2, 7, item=item, batch=batch), when="08:00:00")
		frappe.db.set_value("Batch", batch, "disabled", 1)
		preview = self.api.reset()
		self.assertIsNone(preview["confirm"])
		self.assertTrue(any("Invalid batch" in row["reason"] for row in preview["blockers"]))
		frappe.db.set_value("Batch", batch, "disabled", 0)
		weight = self._weight_item()
		self._opening(self.b, self._row(1.25, 8, item=weight))
		frappe.db.set_value("Item", weight, "stock_uom", "Nos")
		preview = self.api.reset()
		self.assertIsNone(preview["confirm"])
		self.assertTrue(any("whole-number" in row["reason"] for row in preview["blockers"]))

	def test_initial_count_reset_refuses_to_remove_a_voucher_with_gl_entries(self):
		entry = self._movement("Receive", 2)
		self.assertTrue(self.api.reset()["confirm"])
		gl = frappe.get_doc(
			{
				"doctype": "GL Entry",
				"name": f"TI-COUNT-GL-{self.token}",
				"docstatus": 1,
				"is_cancelled": 0,
				"company": self.company,
				"posting_date": self.day,
				"voucher_type": "Stock Entry",
				"voucher_no": entry.name,
				"debit": 20,
			}
		)
		# Only the voucher linkage matters to this guard. Avoid posting accounts.
		gl.db_insert()
		plan = self.api.reset()
		self.assertIsNone(plan["confirm"])
		self.assertTrue(
			any(row["name"] == entry.name and "GL Entry" in row["reason"] for row in plan["blockers"]),
			plan["blockers"],
		)
		with self.assertRaises(frappe.ValidationError):
			self.api.reset(dry_run=0, confirm="invalid-confirmation")
		self.assertTrue(frappe.db.exists("GL Entry", gl.name))
		self.assertTrue(frappe.db.exists("Stock Entry", entry.name))
		self._assert_native_balance(self.a, 2, 10)

	def test_initial_count_replace_openings_moves_stock_and_replays_without_writes(self):
		original = self._opening(self.a, self._row(10, 12))
		before = self._state()
		self.assertEqual(before[self.b]["openings"], [])
		self.assertEqual(before[self.b]["balances"], [])
		self.assertEqual(before[self.b]["other_documents"], [])
		self.assertTrue(before[self.b]["digest"])
		request_id = str(uuid4())
		rooms = [
			self._room(self.a, self._row(7), when="05:30:00"),
			self._room(self.b, self._row(3, 12), when="09:20:00"),
		]
		result = self._replace(rooms, before, request_id)
		after = self._state()
		self.assertEqual(set(result["openings"]), {self.a, self.b})
		self.assertFalse(frappe.db.exists(RECONCILIATION, original.name))
		for warehouse, qty in ((self.a, 7), (self.b, 3)):
			name = result["openings"][warehouse]
			self._assert_opening(after, warehouse, name, [{**self._row(qty, 12), "batch_no": None}])
			self._assert_native_balance(warehouse, qty, 12)
			self.assertNotEqual(before[warehouse]["digest"], after[warehouse]["digest"])
		new_a = after[self.a]["openings"][0]
		self.assertEqual(new_a["posting_time"], before[self.a]["openings"][0]["posting_time"])
		self.assertEqual(new_a["posting_date"], before[self.a]["openings"][0]["posting_date"])
		new_b = after[self.b]["openings"][0]
		self.assertEqual(new_b["posting_date"], self.day)
		self.assertEqual(get_time(new_b["posting_time"]), get_time("09:20:00"))
		writes = frappe.db.transaction_writes
		self.assertEqual(self._replace(rooms, before, request_id), result)
		self.assertEqual(frappe.db.transaction_writes, writes)
		changed = [self._room(self.a, self._row(5)), rooms[1]]
		with self.assertRaises(frappe.ValidationError):
			self._replace(changed, after, request_id)
		self.assertEqual(self._state(), after)

	def test_initial_count_replace_openings_empties_a_room_without_touching_other_rooms(self):
		batch_item, batch = self._batch_item()
		source = self._opening(self.a, self._row(5, 7, item=batch_item, batch=batch))
		untouched = self._opening(self.b, self._row(2, 11))
		before = self._state()
		frappe.db.set_value(
			"Batch",
			batch,
			{"reference_doctype": RECONCILIATION, "reference_name": source.name},
			update_modified=False,
		)
		request_id = str(uuid4())
		rooms = [self._room(self.a)]
		expected = {warehouse: room["digest"] for warehouse, room in before.items()}
		result = self.api.replace_openings(rooms, expected, request_id)
		self.assertEqual(result["openings"], {self.a: None})
		after = self._state()
		self.assertEqual(after[self.a]["openings"], [])
		self.assertEqual(after[self.a]["balances"], [])
		self.assertEqual(after[self.a]["other_documents"], [])
		self.assertEqual(after[self.b], before[self.b])
		self.assertTrue(frappe.db.exists(RECONCILIATION, untouched.name))
		self.assertFalse(frappe.db.exists(RECONCILIATION, source.name))
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"warehouse": self.a}))
		self.assertFalse(frappe.db.exists("Serial and Batch Bundle", {"voucher_no": source.name}))
		self._assert_native_balance(self.a, 0, 0, item=batch_item, batch=batch)
		self.assertTrue(frappe.db.exists("Batch", batch))
		self.assertFalse(frappe.db.get_value("Batch", batch, "reference_name"))

		renamed = frappe.rename_doc(
			"Warehouse",
			self.a,
			f"Initial count renamed {self.token}",
			force=True,
			show_alert=False,
			rebuild_search=False,
		)
		state = self.api.state(warehouses=[renamed], request_id=request_id)
		self.assertEqual(state["replacement"], {"openings": {renamed: None}})
		self.assertEqual(self.api.replace_openings(rooms, expected, request_id), result)

	def test_initial_count_replace_openings_rejects_a_stale_room_without_updating_either_room(self):
		self._opening(self.a, self._row(10, 12))
		self._opening(self.b, self._row(2, 12))
		stale = self._state()
		self._replace([self._room(self.b, self._row(1))], stale)
		current = self._state()
		self.assertEqual(current[self.a], stale[self.a])
		self.assertNotEqual(current[self.b]["digest"], stale[self.b]["digest"])
		with self.assertRaises(frappe.ValidationError):
			self._replace([self._room(self.a, self._row(7)), self._room(self.b, self._row(4))], stale)
		with self.assertRaises(frappe.ValidationError):
			self.api.replace_openings(
				[self._room(self.a, self._row(7))],
				{warehouse: room["digest"] for warehouse, room in stale.items()},
				str(uuid4()),
			)
		self.assertEqual(self._state(), current)
		self._assert_native_balance(self.a, 10, 12)
		self._assert_native_balance(self.b, 1, 12)

	def test_initial_count_replace_openings_rejects_other_stock_documents(self):
		self._opening(self.a, self._row(10, 12))
		conflict = self._movement("Issue", 1, self.a)
		state = self.api.state(warehouses=[self.b])
		self.assertEqual(set(state["rooms"]), {self.b})
		self.assertTrue(state["summary"]["reset_needed"])
		before = self._state()
		self.assertEqual([row["name"] for row in before[self.a]["other_documents"]], [conflict.name])
		with self.assertRaises(frappe.ValidationError):
			self._replace([self._room(self.a, self._row(5))], before)
		self.assertEqual(self._state(), before)

	def test_initial_count_replace_openings_enforces_quantity_units(self):
		pound = self._weight_item()
		before = self._state()
		with self.assertRaises(frappe.ValidationError):
			self._replace([self._room(self.a, self._row(1.25, 8), when="08:00:00")], before)
		self.assertEqual(self._state(), before)
		with self.assertRaises(frappe.ValidationError):
			self._replace([self._room(self.a, self._row(1.25, 8, item=pound))], before)
		self.assertEqual(self._state(), before)
		rooms = [self._room(self.a, self._row(1.25, item=pound), when="08:00:00")]
		result = self._replace(rooms, before)
		self._assert_opening(
			self._state(),
			self.a,
			result["openings"][self.a],
			[{**self._row(1.25, 8, item=pound), "batch_no": None}],
		)
		self._assert_native_balance(self.a, 1.25, 8, item=pound)
