"""Fold inventory history into native opening stock documents during initial counting."""

# ruff: noqa: RUF001 — Chinese UI punctuation is intentional.

from collections import defaultdict
from datetime import date, time
from hashlib import sha256
from json import dumps, loads
from math import isclose

import frappe
from erpnext import is_perpetual_inventory_enabled
from erpnext.stock.doctype.bin.bin import Bin, get_last_sle_values
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.valuation import round_off_if_near_zero
from frappe.defaults import add_default
from frappe.model.meta import get_field_precision
from frappe.utils import cint, flt, get_time

from temple_inventory.initial_count_cleanup import (
	NATIVE_VOUCHERS,
	REPOST,
	build_cleanup_manifest,
	cleanup_blockers,
	delete_vouchers,
)
from temple_inventory.native_access import check_document_scope, require_app, retry_native_request
from temple_inventory.native_api import _request_key
from temple_inventory.native_stock import number, validate_precision, warehouse_scopes
from temple_inventory.opening import set_valuation_rate_or_allow_zero
from temple_inventory.posting_time import reject_future_posting
from temple_inventory.read_cache import invalidate_after_commit
from temple_inventory.roles import ADMINISTRATOR

OPENING = "Opening Stock"
RECONCILIATION = "Stock Reconciliation"
RECEIPT_PARENT = "__temple_inventory_initial_count"
LINES = (
	("Stock Reconciliation Item", RECONCILIATION, ("warehouse",)),
	("Inventory Count Review", RECONCILIATION, ("warehouse",)),
	("Stock Entry Detail", "Stock Entry", ("s_warehouse", "t_warehouse")),
	("Purchase Receipt Item", "Purchase Receipt", ("warehouse", "rejected_warehouse")),
	("Delivery Note Item", "Delivery Note", ("warehouse",)),
)
DESCRIPTOR_FIELDS = ("doctype", "name", "purpose", "movement_kind", "docstatus", "modified")
LEDGER_FIELDS = (
	"name",
	"modified",
	"voucher_type",
	"voucher_no",
	"warehouse",
	"company",
	"item_code",
	"posting_date",
	"posting_time",
	"posting_datetime",
	"creation",
	"is_cancelled",
	"docstatus",
	"qty_after_transaction",
	"actual_qty",
	"valuation_rate",
	"stock_value",
	"stock_value_difference",
	"stock_queue",
	"batch_no",
	"serial_no",
	"serial_and_batch_bundle",
)


def _require_administrator():
	require_app()
	if frappe.session.user != "Administrator" and not frappe.db.exists(
		"Has Role", {"parent": frappe.session.user, "parenttype": "User", "role": ADMINISTRATOR}
	):
		frappe.throw("Inventory Administrator access is required.", frappe.PermissionError)
	frappe.has_permission(RECONCILIATION, "read", throw=True)
	settings = frappe.db.get_single_value("Temple Inventory Settings", "company")
	if not settings:
		frappe.throw("Configure the inventory company first.")
	return settings


def _values(doctype, filters, fields, *, lock=False):
	return frappe.db.get_values(
		doctype, filters, list(fields), as_dict=True, order_by="name", for_update=lock
	)


def _scope_warehouses(company, *, lock=False):
	if lock:
		# Native location changes lock the same Warehouse rows. Lock the topology,
		# including parents, before deciding which leaves are eligible for deletion.
		_values("Warehouse", {"company": company}, ("name",), lock=True)
		frappe.db.sql("select field from tabSingles where doctype = 'Temple Inventory Settings' for update")
		_values(
			"Temple Inventory Allowed Warehouse",
			{"parent": "Temple Inventory Settings"},
			("name",),
			lock=True,
		)
	settings, _visible, physical, _leased, _damaged = warehouse_scopes()
	return set(physical) if settings.company == company else set()


def _readable(doctype, names):
	if names and set(
		frappe.get_list(doctype, filters={"name": ["in", sorted(names)]}, pluck="name", limit_page_length=0)
	) != set(names):
		frappe.throw(
			"The initial count includes records outside your inventory permissions.", frappe.PermissionError
		)


def _digest(value):
	return sha256(dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _json(value, kind, label):
	try:
		value = frappe.parse_json(value)
	except ValueError:
		frappe.throw(f"{label} must be valid JSON.")
	if not isinstance(value, kind):
		frappe.throw(f"Invalid {label}.")
	return value


def _name(value):
	if not isinstance(value, str) or not value or not value.strip() or len(value) > 140:
		frappe.throw("Invalid Item, Batch or Warehouse name.")
	return value


def _row(item, batch, qty, rate):
	return {
		"item_code": item,
		"batch_no": batch or None,
		"qty": float(qty),
		"valuation_rate": float(rate or 0),
	}


def _row_key(row):
	return row["item_code"], row["batch_no"] or ""


def _same_number(first, second):
	return isclose(float(first or 0), float(second or 0), rel_tol=0, abs_tol=1e-8)


def _currency_precision():
	return get_field_precision(frappe.get_meta("Stock Ledger Entry").get_field("stock_value"))


def _same_native_values(before, after, precision):
	return _same_number(before[0], after[0]) and all(
		flt(old, precision) == flt(new, precision) for old, new in zip(before[1:], after[1:], strict=True)
	)


def _posting(row):
	if row and row.posting_date and row.posting_time is not None:
		return str(row.posting_date), get_time(row.posting_time).isoformat()
	return None, None


def _opening_rows(doc, rows, ledger, entries):
	result = []
	for row in rows:
		if row.batch_no or not row.serial_and_batch_bundle:
			result.append(_row(row.item_code, row.batch_no, row.qty, row.valuation_rate))
		else:
			result.extend(
				_row(row.item_code, part.batch_no, part.qty, part.incoming_rate)
				for part in entries[row.serial_and_batch_bundle]
				if part.batch_no
			)
	if not result or not ledger:
		return None
	posting_date, posting_time = _posting(doc)
	if not posting_date or not posting_time:
		return None
	return {
		"name": doc.name,
		"posting_date": posting_date,
		"posting_time": posting_time,
		"rows": sorted(result, key=_row_key),
	}


class InventorySnapshot:
	def __init__(self, company, warehouses, *, lock=False):
		self.company = company
		self.warehouses = warehouses
		self.vouchers = {}
		self.locations = defaultdict(set)
		self.ledger = defaultdict(list)
		self.bins = defaultdict(list)
		self.rows = defaultdict(list)
		self.entries = defaultdict(list)
		self.issues = defaultdict(set)
		self.latest = {}
		self.openings = {}
		self.active_rooms = set()
		self.balances = defaultdict(list)
		if not warehouses:
			return
		if lock:
			for warehouse in sorted(warehouses):
				frappe.db.get_value("Warehouse", warehouse, "name", for_update=True)
		self._read(lock)
		self._collect_openings()
		self.balances = self._balances()

	def _read(self, lock):
		warehouse_filter = {"warehouse": ("in", sorted(self.warehouses))}
		bundles = set()
		dimensions = tuple(dimension.fieldname for dimension in get_inventory_dimensions())
		for line in _values("Stock Ledger Entry", warehouse_filter, (*LEDGER_FIELDS, *dimensions), lock=lock):
			key = (line.voucher_type or "", line.voucher_no or "")
			self.ledger[key].append(line)
			self.locations[key].add(line.warehouse)
			self.active_rooms.add(line.warehouse)
			if any(line[field] for field in dimensions):
				self.issues[line.warehouse].add("Stock uses an inventory dimension outside the room model.")
			if line.serial_and_batch_bundle:
				bundles.add(line.serial_and_batch_bundle)
		for child, parent, fields in LINES:
			for field in fields:
				for row in _values(
					child,
					{field: warehouse_filter["warehouse"], "parenttype": parent},
					("parent", field),
					lock=lock,
				):
					self.locations[parent, row.parent].add(row[field])
		names_by_type = defaultdict(set)
		for doctype, name in self.locations:
			names_by_type[doctype].add(name)
		for doctype, names in names_by_type.items():
			self._read_vouchers(doctype, names, lock)
			for row in _values(
				"Stock Ledger Entry",
				{"voucher_type": doctype, "voucher_no": ("in", sorted(names))},
				("voucher_no", "warehouse"),
				lock=lock,
			):
				self.locations[doctype, row.voucher_no].add(row.warehouse)
		for child, parent, fields in LINES:
			if not names_by_type[parent]:
				continue
			detail = ("item_code", "qty", "valuation_rate", "batch_no", "serial_and_batch_bundle")
			columns = (
				("parent", *fields, *detail) if child == "Stock Reconciliation Item" else ("parent", *fields)
			)
			for line in _values(
				child,
				{"parent": ("in", sorted(names_by_type[parent])), "parenttype": parent},
				columns,
				lock=lock,
			):
				key = (parent, line.parent)
				self.locations[key].update(line[field] for field in fields if line[field])
				if child == "Stock Reconciliation Item":
					self.rows[key].append(line)
					if line.serial_and_batch_bundle:
						bundles.add(line.serial_and_batch_bundle)
		if bundles:
			for part in _values(
				"Serial and Batch Entry",
				{"parent": ("in", sorted(bundles))},
				(
					"parent",
					"batch_no",
					"serial_no",
					"qty",
					"incoming_rate",
					"stock_value_difference",
					"docstatus",
					"is_cancelled",
				),
				lock=lock,
			):
				self.entries[part.parent].append(part)
		for row in _values(
			"Bin",
			warehouse_filter,
			(
				"name",
				"modified",
				"warehouse",
				"item_code",
				"actual_qty",
				"valuation_rate",
				"stock_value",
			),
			lock=lock,
		):
			self.bins[row.warehouse].append(row)
			if any(
				not _same_number(value, 0) for value in (row.actual_qty, row.valuation_rate, row.stock_value)
			):
				self.active_rooms.add(row.warehouse)

	def _read_vouchers(self, doctype, names, lock):
		if doctype in NATIVE_VOUCHERS:
			fields = [
				"name",
				"company",
				"purpose",
				"docstatus",
				"modified",
				"posting_date",
				"posting_time",
				"amended_from",
				"ti_request_key",
			]
			if doctype == "Stock Entry":
				fields.extend(
					("ti_movement_kind", "work_order", "job_card", "purchase_order", "subcontracting_order")
				)
			for row in _values(doctype, {"name": ("in", sorted(names))}, fields, lock=lock):
				row.doctype = doctype
				row.movement_kind = row.get("ti_movement_kind")
				self.vouchers[doctype, row.name] = row
		elif doctype and frappe.db.exists("DocType", doctype):
			meta = frappe.get_meta(doctype)
			if not (meta.issingle or meta.istable or meta.is_virtual):
				fields = ["name", "modified", "docstatus"]
				fields.extend(field for field in ("purpose", "ti_movement_kind") if meta.has_field(field))
				for row in _values(doctype, {"name": ("in", sorted(names))}, fields, lock=lock):
					row.doctype = doctype
					row.movement_kind = row.get("ti_movement_kind")
					self.vouchers[doctype, row.name] = row
		for name in names:
			key = (doctype, name)
			self.vouchers.setdefault(key, frappe._dict(doctype=doctype, name=name))

	def _collect_openings(self):
		for key, doc in self.vouchers.items():
			locations = self.locations[key]
			self.active_rooms.update(locations & self.warehouses)
			active_ledger = [
				line for line in self.ledger[key] if not line.is_cancelled and line.docstatus == 1
			]
			if (
				doc.doctype == RECONCILIATION
				and doc.purpose == OPENING
				and doc.docstatus == 1
				and len(locations) == 1
				and len(active_ledger) == len(self.ledger[key])
				and doc.company == self.company
			):
				opening = _opening_rows(doc, self.rows[key], active_ledger, self.entries)
				if opening:
					self.openings[key] = opening

	def _balances(self):
		balances = defaultdict(list)
		batches = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
		for lines in self.ledger.values():
			for line in lines:
				if line.is_cancelled or line.docstatus != 1:
					continue
				pair = (line.warehouse, line.item_code)
				prev = self.latest.get(pair)
				if not prev or (line.posting_datetime, line.creation, line.name) > (
					prev.posting_datetime,
					prev.creation,
					prev.name,
				):
					self.latest[pair] = line
				if line.serial_and_batch_bundle:
					for part in self.entries[line.serial_and_batch_bundle]:
						if part.batch_no and part.docstatus == 1 and not part.is_cancelled:
							values = batches[pair][part.batch_no]
							values[0] += float(part.qty or 0)
							values[1] += float(part.stock_value_difference or 0)
				elif line.batch_no:
					values = batches[pair][line.batch_no]
					values[0] += float(line.actual_qty or 0)
					values[1] += float(line.stock_value_difference or 0)
		bins = {(row.warehouse, row.item_code): row for rows in self.bins.values() for row in rows}
		for pair in sorted(bins.keys() | self.latest.keys()):
			warehouse, item = pair
			bin_row = bins.get(pair, frappe._dict())
			ledger = self.latest.get(pair, frappe._dict())
			qty = float(bin_row.actual_qty or 0)
			if not _same_number(qty, ledger.qty_after_transaction):
				self.issues[warehouse].add(f"Bin and ledger quantities differ for {item}.")
			allocations = [
				(batch, amount, value)
				for batch, (amount, value) in sorted(batches[pair].items())
				if not _same_number(amount, 0)
			]
			if allocations:
				if not _same_number(sum(amount for _, amount, _ in allocations), qty):
					self.issues[warehouse].add(f"Batch and Bin quantities differ for {item}.")
				balances[warehouse].extend(
					_row(item, batch, amount, value / amount) for batch, amount, value in allocations
				)
			elif not _same_number(qty, 0):
				balances[warehouse].append(_row(item, None, qty, bin_row.valuation_rate))
		return balances

	def descriptor(self, key):
		doc = self.vouchers[key]
		result = {field: doc.get(field) for field in DESCRIPTOR_FIELDS}
		result["modified"] = str(doc.modified) if doc.modified else None
		return result

	def native_values(self, warehouse):
		bins = {row.item_code: row for row in self.bins[warehouse]}
		ledger = {item: row for (location, item), row in self.latest.items() if location == warehouse}
		result = {}
		for item in sorted(bins.keys() | ledger.keys()):
			bin_row = bins.get(item, frappe._dict())
			latest = ledger.get(item, frappe._dict())
			values = (
				float(bin_row.actual_qty or 0),
				float(bin_row.valuation_rate or 0),
				float(bin_row.stock_value or 0),
				float(latest.stock_value or 0),
			)
			result[item] = (values, bin_row, latest)
		return result

	def room(self, warehouse):
		keys = sorted(key for key, rooms in self.locations.items() if warehouse in rooms)
		value = {
			"openings": [self.openings[key] for key in keys if key in self.openings],
			"other_documents": [self.descriptor(key) for key in keys if key not in self.openings],
			"balances": self.balances[warehouse],
		}
		ledger_versions = sorted(
			(line.name, str(line.modified))
			for key in keys
			for line in self.ledger[key]
			if line.warehouse == warehouse
		)
		value["digest"] = _digest(
			[
				warehouse,
				value,
				[self.descriptor(key) for key in keys],
				ledger_versions,
				[
					(item, values, bin_row.name, str(bin_row.modified), latest.stock_queue)
					for item, (values, bin_row, latest) in self.native_values(warehouse).items()
				],
				sorted(self.issues[warehouse]),
			]
		)
		return value

	def needs_reset(self):
		for warehouse in self.active_rooms:
			room = self.room(warehouse)
			if (
				self.issues[warehouse]
				or room["other_documents"]
				or len(room["openings"]) != bool(room["balances"])
				or (room["openings"] and not _balances_match(room["openings"][0]["rows"], room["balances"]))
			):
				return True
		return False

	def authorize(self, warehouses):
		_readable("Warehouse", warehouses)
		items, batches = set(), set()
		for warehouse in warehouses:
			room = self.room(warehouse)
			for row in room["balances"] + [row for doc in room["openings"] for row in doc["rows"]]:
				items.add(row["item_code"])
				if row["batch_no"]:
					batches.add(row["batch_no"])
		for key, rooms in self.locations.items():
			if rooms & warehouses:
				_readable("Warehouse", rooms)
				for line in self.ledger[key]:
					items.add(line.item_code)
					if line.batch_no:
						batches.add(line.batch_no)
					batches.update(
						part.batch_no for part in self.entries[line.serial_and_batch_bundle] if part.batch_no
					)
				if key[0] in NATIVE_VOUCHERS and self.vouchers[key].modified:
					doc = frappe.get_doc(*key)
					doc.check_permission("read")
					check_document_scope(doc, visible_warehouses=self.warehouses | rooms)
				elif self.vouchers[key].modified:
					_readable(key[0], {key[1]})
		_readable("Item", items)
		_readable("Batch", batches)


def _balances_match(actual, expected, *, valuation=True):
	return len(actual) == len(expected) and all(
		_row_key(a) == _row_key(b)
		and _same_number(a["qty"], b["qty"])
		and (not valuation or isclose(a["valuation_rate"], b["valuation_rate"], rel_tol=1e-8, abs_tol=1e-6))
		for a, b in zip(actual, expected, strict=True)
	)


def _receipt_key(request_id):
	return _request_key("temple_inventory.initial_count.replace_openings", request_id)


def _receipt(key, *, lock=False):
	receipt = frappe.db.get_value(
		"DefaultValue",
		{"parent": RECEIPT_PARENT, "defkey": key},
		"defvalue",
		for_update=lock,
	)
	return loads(receipt) if receipt else None


def _receipt_for_state(receipt, company, scope):
	if not receipt:
		return None
	original = receipt["result"]["openings"]
	created_at = receipt.get("warehouse_creation", {}) if receipt.get("company") == company else {}
	openings = {}
	for original_name, opening in original.items():
		name = original_name
		if original_name in created_at:
			matches = {
				row.name
				for row in _values(
					"Warehouse",
					{"creation": created_at[original_name], "company": company},
					("name",),
				)
			} & scope
			if original_name not in matches and len(matches) == 1:
				name = next(iter(matches))
		openings[name] = opening
	_readable("Warehouse", openings.keys() & scope)
	return {"openings": openings}


@frappe.whitelist(methods=["GET", "POST"])
def state(warehouses=None, request_id=None):
	company = _require_administrator()
	scope = _scope_warehouses(company)
	snapshot = InventorySnapshot(company, scope)
	names = (
		{_name(name) for name in _json(warehouses, list, "warehouses")}
		if warehouses is not None
		else snapshot.active_rooms
	)
	if names - scope:
		frappe.throw("Select physical stock leaves in the configured company.")
	snapshot.authorize(names)
	result = {
		"rooms": {warehouse: snapshot.room(warehouse) for warehouse in sorted(names)},
		"summary": {"reset_needed": snapshot.needs_reset()},
	}
	if request_id is not None:
		receipt = _receipt(_receipt_key(request_id))
		result["replacement"] = _receipt_for_state(receipt, company, scope)
	return result


def _opening_values(rows, precision):
	if not rows:
		return (0, 0, 0, 0)
	qty = sum(row.qty for row in rows)
	if not rows[0].batch_no:
		rate = rows[0].valuation_rate
		value = flt(qty * rate, precision)
		return (qty, rate, value, value)

	# Native bundle valuation adds a row to the preceding SLE's rounded value.
	float_precision = cint(frappe.db.get_default("float_precision")) or 2
	value = quantity = rate = 0.0
	for row in rows:
		value = round_off_if_near_zero(value + row.qty * row.valuation_rate)
		quantity += flt(row.qty, float_precision)
		if flt(quantity, float_precision):
			rate = flt(value, float_precision) / flt(quantity, float_precision)
		value = flt(value, precision)
	return (qty, rate, value, value)


def _reset_value_blockers(snapshot, warehouse, draft):
	precision = _currency_precision()
	rows = defaultdict(list)
	for row in draft.items if draft else ():
		rows[row.item_code].append(row)
	for item, (values, _bin, latest) in snapshot.native_values(warehouse).items():
		try:
			layers = loads(latest.stock_queue or "[]")
			rates = [float(rate) for qty, rate in layers if not _same_number(qty, 0)]
		except (ValueError, TypeError):
			yield f"Unknown stock valuation layers for {item}."
			continue
		for rates_to_check in (rates, [row.valuation_rate for row in rows[item] if row.batch_no]):
			if rates_to_check and not _same_number(min(rates_to_check), max(rates_to_check)):
				yield f"Mixed stock valuation layers cannot be reproduced for {item}."
				break
		if not _same_native_values(values, _opening_values(rows[item], precision), precision):
			yield f"Opening stock would change native stock quantities or values for {item}."


def _reset_plan(snapshot, *, lock=False):
	blockers = []
	documents, rooms, drafts = [], {}, {}
	manifest = {"File": []}
	if snapshot.needs_reset():
		documents = [snapshot.descriptor(key) for key in sorted(snapshot.vouchers)]
		manifest, cleanup_errors = build_cleanup_manifest(snapshot, set(snapshot.vouchers), lock=lock)
		blockers.extend(cleanup_errors)
		documents.extend(
			{
				"doctype": REPOST,
				"name": row["name"],
				"purpose": None,
				"movement_kind": None,
				"docstatus": row["docstatus"],
				"modified": row["modified"],
			}
			for row in manifest.get(REPOST, [])
		)
		for warehouse in sorted(snapshot.active_rooms):
			room = snapshot.room(warehouse)
			balances = room["balances"]
			candidates = [
				doc
				for key, doc in snapshot.vouchers.items()
				if warehouse in snapshot.locations[key]
				and doc.doctype == RECONCILIATION
				and doc.purpose == OPENING
				and doc.docstatus == 1
			]
			earliest = min((post for doc in candidates if (post := _posting(doc))[0]), default=None) or min(
				(
					_posting(line)
					for lines in snapshot.ledger.values()
					for line in lines
					if line.warehouse == warehouse and line.posting_date and line.posting_time is not None
				),
				default=(None, None),
			)
			rooms[warehouse] = dict(
				before=balances, after=balances, posting_date=earliest[0], posting_time=earliest[1]
			)
			reasons = set(snapshot.issues[warehouse])
			if balances and not all(earliest):
				reasons.add("Stock has no native posting timestamp.")
			else:
				previous = frappe.flags.mute_messages
				frappe.flags.mute_messages = True
				try:
					drafts.update(
						_prepare_targets(snapshot.company, {warehouse: rooms[warehouse]}, lock=lock)
					)
					reasons.update(_reset_value_blockers(snapshot, warehouse, drafts.get(warehouse)))
				except frappe.ValidationError as error:
					reasons.add(str(error))
				finally:
					frappe.flags.mute_messages = previous
			blockers.extend(
				dict(doctype="Warehouse", name=warehouse, reason=reason) for reason in sorted(reasons)
			)
		if is_perpetual_inventory_enabled(snapshot.company) and any(
			row["valuation_rate"] for room in rooms.values() for row in room["after"]
		):
			blockers.append(
				dict(
					doctype="Company", name=snapshot.company, reason="Opening stock would create GL Entries."
				)
			)
	plan = {
		"dry_run": True,
		"documents": documents,
		"manifest": manifest,
		"blockers": blockers,
		"rooms": rooms,
		"confirm": None
		if blockers
		else _digest(
			[
				snapshot.company,
				sorted(snapshot.warehouses),
				documents,
				manifest,
				rooms,
				{
					warehouse: snapshot.room(warehouse)["digest"]
					for warehouse in sorted(snapshot.active_rooms)
				},
			]
		),
	}
	return plan, drafts


def _opening_doc(company, warehouse, rows, posting_date, posting_time):
	doc = frappe.new_doc(RECONCILIATION)
	doc.update(
		{
			"company": company,
			"purpose": OPENING,
			"posting_date": posting_date,
			"posting_time": posting_time,
			"set_posting_time": 1,
			"ti_time_mode": "Historical",
			"ti_notes": "期初（初始清点）",
		}
	)
	doc.flags.ti_initial_count = True
	for line in rows:
		rate = line.get("valuation_rate")
		row = doc.append(
			"items",
			{
				"item_code": line["item_code"],
				"warehouse": warehouse,
				"qty": line["qty"],
				"batch_no": line["batch_no"],
				"valuation_rate": rate,
				"use_serial_batch_fields": int(bool(line["batch_no"])),
				"allow_zero_valuation_rate": int(rate == 0),
			},
		)
		if rate is None:
			set_valuation_rate_or_allow_zero(doc, row)
	return doc


def _prepare_targets(company, rooms, *, lock=False):
	items, batches, openings = {}, {}, {}
	for warehouse, target in rooms.items():
		if not target["after"]:
			continue
		doc = _opening_doc(
			company, warehouse, target["after"], target["posting_date"], target["posting_time"]
		)
		reject_future_posting(doc, "Opening date and time cannot be in the future.")
		for row in doc.items:
			if row.item_code not in items:
				item = frappe.get_doc("Item", row.item_code, for_update=lock)
				item.check_permission("read")
				items[row.item_code] = item
			item = items[row.item_code]
			if item.disabled or not item.is_stock_item or item.has_serial_no:
				frappe.throw(f"{item.name} must be an enabled stock Item without serial numbers.")
			qty = number(row.qty, "Opening quantity")
			validate_precision(qty, row.precision("qty"), "Opening quantity")
			if (
				item.stock_uom == "Nos"
				or cint(frappe.get_cached_value("UOM", item.stock_uom, "must_be_whole_number"))
			) and qty % 1:
				frappe.throw(f"{item.name} requires a whole-number stock quantity.")
			if bool(row.batch_no) != bool(item.has_batch_no):
				frappe.throw(f"Invalid batch allocation for {item.name}.")
			if row.batch_no:
				if row.batch_no not in batches:
					batch = frappe.get_doc("Batch", row.batch_no, for_update=lock)
					batch.check_permission("read")
					batches[row.batch_no] = batch
				batch = batches[row.batch_no]
				if (
					batch.item != item.name
					or batch.disabled
					or (item.has_expiry_date and not batch.expiry_date)
				):
					frappe.throw(f"Invalid batch {batch.name} for {item.name}.")
			number(row.valuation_rate or 0, "Opening valuation rate", allow_zero=True)
		openings[warehouse] = doc
	return openings


def _rebuild_bins(snapshot, warehouses, pairs):
	for warehouse in sorted(warehouses):
		for old in snapshot.bins[warehouse]:
			if (warehouse, old.item_code) not in pairs:
				continue
			latest = get_last_sle_values(old.item_code, warehouse)
			bin_doc = frappe.get_doc("Bin", old.name)
			bin_doc.update(
				{
					"actual_qty": latest.qty_after_transaction,
					"valuation_rate": latest.valuation_rate,
					"stock_value": latest.stock_value,
				}
			)
			Bin.set_projected_qty(bin_doc)
			frappe.db.set_value(
				"Bin",
				old.name,
				{
					field: bin_doc.get(field)
					for field in ("actual_qty", "valuation_rate", "stock_value", "projected_qty")
				},
			)


def _affected_batches(snapshot, keys, targets):
	names = {row["batch_no"] for target in targets.values() for row in target["after"] if row["batch_no"]}
	for key in keys:
		for line in snapshot.ledger[key]:
			if line.batch_no:
				names.add(line.batch_no)
			names.update(
				part.batch_no for part in snapshot.entries[line.serial_and_batch_bundle] if part.batch_no
			)
	return (
		_values("Batch", {"name": ("in", sorted(names))}, ("name", "modified", "modified_by"), lock=True)
		if names
		else []
	)


def _rebuild_batches(records, *, restore_modified=False):
	"""Set native Batch totals across all warehouses, including those outside the fold."""
	names = tuple(row.name for row in records)
	params = {"batches": names}
	totals = defaultdict(float)
	for query in (
		"""select entry.batch_no, entry.qty
		from `tabSerial and Batch Entry` entry
		inner join `tabStock Ledger Entry` sle on sle.serial_and_batch_bundle = entry.parent
		where entry.batch_no in %(batches)s and entry.docstatus = 1 and entry.is_cancelled = 0
		and sle.docstatus = 1 and sle.is_cancelled = 0 for update""",
		"""select batch_no, actual_qty as qty from `tabStock Ledger Entry`
		where batch_no in %(batches)s and coalesce(serial_and_batch_bundle, '') = ''
		and docstatus = 1 and is_cancelled = 0 for update""",
	):
		for batch, qty in frappe.db.sql(query, params):
			totals[batch] += float(qty or 0)
	for row in records:
		values = {"batch_qty": totals[row.name]}
		if restore_modified:
			values.update(modified=row.modified, modified_by=row.modified_by)
		frappe.db.set_value("Batch", row.name, values, update_modified=False)


def _apply(snapshot, keys, manifest, targets, drafts, *, whole_site=False):
	frappe.has_permission(RECONCILIATION, "create", throw=True)
	frappe.has_permission(RECONCILIATION, "submit", throw=True)
	affected_pairs = {(line.warehouse, line.item_code) for key in keys for line in snapshot.ledger[key]}
	batch_records = _affected_batches(snapshot, keys, targets)
	delete_vouchers(manifest)
	if keys:
		_rebuild_bins(snapshot, targets, affected_pairs)
	if batch_records:
		_rebuild_batches(batch_records)
	result = {}
	previous = frappe.flags.ti_suppress_notifications
	frappe.flags.ti_suppress_notifications = True
	try:
		for warehouse in targets:
			doc = drafts.get(warehouse)
			if doc:
				doc.insert()
				doc.submit()
			result[warehouse] = doc.name if doc else None
	finally:
		frappe.flags.ti_suppress_notifications = previous
	if batch_records:
		_rebuild_batches(batch_records, restore_modified=True)
	verified = InventorySnapshot(snapshot.company, snapshot.warehouses, lock=True)
	precision = _currency_precision()
	for warehouse, target in targets.items():
		room = verified.room(warehouse)
		name = result[warehouse]
		expected = (
			sorted(
				[
					_row(row.item_code, row.batch_no, row.qty, row.valuation_rate)
					for row in drafts[warehouse].items
				],
				key=_row_key,
			)
			if name
			else []
		)
		if (
			verified.issues[warehouse]
			or not _balances_match(room["balances"], target["after"], valuation=False)
			or not _balances_match(room["balances"], expected)
			or room["other_documents"]
			or [doc["name"] for doc in room["openings"]] != ([name] if name else [])
		):
			frappe.throw(f"Initial count verification failed for {warehouse}.")
		for proposed, actual in zip(target["after"], room["balances"], strict=True):
			rate = proposed["valuation_rate"]
			if rate is not None and not isclose(rate, actual["valuation_rate"], rel_tol=1e-8, abs_tol=1e-6):
				frappe.throw(f"Initial count valuation verification failed for {warehouse}.")
		if whole_site:
			before = snapshot.native_values(warehouse)
			after = verified.native_values(warehouse)
			zero = ((0, 0, 0, 0), None, None)
			for item in before.keys() | after.keys():
				if not _same_native_values(before.get(item, zero)[0], after.get(item, zero)[0], precision):
					frappe.throw(f"Initial count native stock value changed for {item} in {warehouse}.")
	if whole_site and verified.needs_reset():
		frappe.throw("Initial count verification found remaining stock history.")
	if whole_site and _scope_warehouses(snapshot.company, lock=True) != snapshot.warehouses:
		frappe.throw("Inventory locations changed during the reset. Run a new dry run.")
	for warehouse in snapshot.warehouses - targets.keys():
		if verified.room(warehouse)["digest"] != snapshot.room(warehouse)["digest"]:
			frappe.throw(f"Initial count verification found a change to guarded room {warehouse}.")
	created = {(RECONCILIATION, name) for name in result.values() if name}
	if cleanup_blockers(verified, created, financial_only=True, lock=True):
		frappe.throw("Initial count would generate financial ledger entries.")
	if keys or drafts:
		invalidate_after_commit()
	return result


@frappe.whitelist(methods=["POST"])
@retry_native_request
def reset(dry_run=1, confirm=None):
	company = _require_administrator()
	if dry_run not in (0, 1, "0", "1"):
		frappe.throw("dry_run must be 0 or 1.")
	dry_run = bool(cint(dry_run))
	scope = _scope_warehouses(company, lock=not dry_run)
	snapshot = InventorySnapshot(company, scope, lock=not dry_run)
	snapshot.authorize(snapshot.active_rooms)
	plan, drafts = _reset_plan(snapshot, lock=not dry_run)
	if dry_run:
		return plan
	if plan["blockers"]:
		frappe.throw("Initial count reset is blocked. Run a dry run for details.")
	if not isinstance(confirm, str) or confirm != plan["confirm"]:
		frappe.throw("Initial count state changed since dry run. Run a new dry run.")
	openings = {}
	if plan["documents"] or plan["rooms"]:
		openings = _apply(
			snapshot, set(snapshot.vouchers), plan["manifest"], plan["rooms"], drafts, whole_site=True
		)
	return {
		**plan,
		"dry_run": False,
		"openings": {warehouse: name for warehouse, name in openings.items() if name},
	}


def _parse_rooms(rooms):
	result = {}
	for room in _json(rooms, list, "rooms"):
		if not isinstance(room, dict) or set(room) - {"warehouse", "rows", "posting_date", "posting_time"}:
			frappe.throw("Invalid opening room.")
		warehouse = _name(room.get("warehouse"))
		if warehouse in result:
			frappe.throw(f"Duplicate room {warehouse}.")
		rows = {}
		for row in _json(room.get("rows"), list, "stock rows"):
			if not isinstance(row, dict) or set(row) - {"item_code", "qty", "batch_no", "valuation_rate"}:
				frappe.throw("Invalid opening row.")
			item = _name(row.get("item_code"))
			batch = _name(row["batch_no"]) if row.get("batch_no") is not None else None
			qty = number(row.get("qty"), "Opening quantity")
			rate = row.get("valuation_rate")
			key = (item, batch or "")
			if key in rows:
				frappe.throw(f"Duplicate opening allocation for {item} in {warehouse}.")
			rows[key] = {
				"item_code": item,
				"batch_no": batch,
				"qty": float(qty),
				"valuation_rate": float(number(rate, "Opening valuation rate", allow_zero=True))
				if rate is not None
				else None,
			}
		result[warehouse] = {
			"after": [rows[key] for key in sorted(rows)],
			"posting_date": room.get("posting_date"),
			"posting_time": room.get("posting_time"),
		}
	return dict(sorted(result.items()))


def _new_posting(target):
	try:
		posting_date = date.fromisoformat(target["posting_date"]).isoformat()
		posting_time = time.fromisoformat(target["posting_time"])
		if posting_time.tzinfo is not None:
			raise ValueError
	except (ValueError, TypeError):
		frappe.throw("A new opening requires a valid posting date and local posting time.")
	return posting_date, posting_time.isoformat()


def _check_new_opening_period(company, targets):
	dates = [target["posting_date"] for target in targets.values() if target["after"]]
	if dates and frappe.db.get_value(
		"Stock Closing Entry",
		{"company": company, "docstatus": 1, "to_date": (">=", min(dates))},
		"name",
		for_update=True,
	):
		frappe.throw("An opening cannot be posted within a closed stock period.")


@frappe.whitelist(methods=["POST"])
@retry_native_request
def replace_openings(rooms, expected, request_id):
	company = _require_administrator()
	key = _receipt_key(request_id)
	targets = _parse_rooms(rooms)
	expected = _json(expected, dict, "expected digests")
	guarded = {_name(warehouse) for warehouse in expected}
	if targets.keys() - guarded or any(not isinstance(digest, str) for digest in expected.values()):
		frappe.throw("Supply one expected digest per requested Warehouse.")
	try:
		payload_digest = _digest([company, targets, expected])
	except (TypeError, ValueError):
		frappe.throw("Invalid opening request data.")
	frappe.get_doc("User", frappe.session.user, for_update=True)
	receipt = _receipt(key, lock=True)
	if receipt:
		if receipt["digest"] != payload_digest:
			frappe.throw("This request ID was already used with different opening data.")
		return receipt["result"]
	scope = _scope_warehouses(company)
	if guarded - scope:
		frappe.throw("Select physical stock leaves in the configured company.")
	snapshot = InventorySnapshot(company, guarded, lock=True)
	snapshot.authorize(guarded)
	guarded_rooms = {}
	for warehouse in sorted(guarded):
		room = snapshot.room(warehouse)
		if room["digest"] != expected[warehouse]:
			frappe.throw(f"Initial count state changed for {warehouse}. Refresh and retry.")
		if (
			room["other_documents"]
			or len(room["openings"]) != bool(room["balances"])
			or snapshot.issues[warehouse]
		):
			frappe.throw(f"Stock history conflicts in {warehouse}. Run initial count reset first.")
		guarded_rooms[warehouse] = room
	keys = set()
	for warehouse, target in targets.items():
		room = guarded_rooms[warehouse]
		if room["openings"]:
			opening = room["openings"][0]
			keys.add((RECONCILIATION, opening["name"]))
			target["posting_date"], target["posting_time"] = opening["posting_date"], opening["posting_time"]
		elif target["after"]:
			target["posting_date"], target["posting_time"] = _new_posting(target)
		existing = {_row_key(row): row["valuation_rate"] for row in room["balances"]}
		for row in target["after"]:
			if row["valuation_rate"] is None and _row_key(row) in existing:
				row["valuation_rate"] = existing[_row_key(row)]
	pairs = {
		(row["item_code"], warehouse) for warehouse, target in targets.items() for row in target["after"]
	}
	manifest, blockers = build_cleanup_manifest(snapshot, keys, target_pairs=pairs, lock=True)
	if blockers:
		frappe.throw(
			"Opening replacement is blocked. "
			+ " ".join(f"{row['name']}: {row['reason']}" for row in blockers)
		)
	_check_new_opening_period(company, targets)
	drafts = _prepare_targets(company, targets, lock=True)
	result = {"openings": _apply(snapshot, keys, manifest, targets, drafts)}
	warehouse_creation = (
		{
			row.name: str(row.creation)
			for row in _values("Warehouse", {"name": ("in", sorted(targets))}, ("name", "creation"))
		}
		if targets
		else {}
	)
	# Frappe stores this account-scoped receipt in the same transaction as the
	# openings. It survives deletion of every opening named in the response.
	receipt = {
		"digest": payload_digest,
		"result": result,
		"company": company,
		"warehouse_creation": warehouse_creation,
	}
	add_default(key, dumps(receipt, ensure_ascii=False), RECEIPT_PARENT)
	return result
