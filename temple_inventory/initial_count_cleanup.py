"""The bounded exception to native cancel/delete for initial-count stock vouchers."""

from collections import defaultdict
from functools import partial
from hashlib import sha256
from json import dumps, loads

import erpnext
import frappe
from frappe.model.rename_doc import get_link_fields

NATIVE_VOUCHERS = ("Stock Entry", "Stock Reconciliation")
ACCOUNTING_REFERENCES = (
	("GL Entry", "voucher_type", "voucher_no"),
	("GL Entry", "against_voucher_type", "against_voucher"),
	("Payment Ledger Entry", "voucher_type", "voucher_no"),
	("Payment Ledger Entry", "against_voucher_type", "against_voucher_no"),
)
REPOST = "Repost Item Valuation"
REPOST_MODULE = "erpnext.stock.doctype.repost_item_valuation.repost_item_valuation"


def _by_type(keys):
	vouchers = defaultdict(set)
	for doctype, name in keys:
		vouchers[doctype].add(name)
	return sorted(vouchers.items())


def _related(doctype, type_field, name_field, keys, fields=("name",), *, lock=False):
	for voucher_type, names in _by_type(keys):
		yield from frappe.db.get_values(
			doctype,
			{type_field: voucher_type, name_field: ("in", sorted(names))},
			list(fields),
			as_dict=True,
			order_by="name",
			for_update=lock,
		)


def _opening_imports(snapshot, keys, *, lock=False):
	openings = {name for doctype, name in keys if doctype == "Stock Reconciliation"}
	if not openings:
		return [], []
	request_keys = {snapshot.vouchers["Stock Reconciliation", name].ti_request_key for name in openings}
	delete, blockers = [], []
	for job in frappe.db.get_values(
		"Inventory Import",
		{"import_type": "Opening Stock"},
		["name", "status", "created_documents"],
		as_dict=True,
		order_by="name",
		for_update=lock,
	):
		try:
			documents = loads(job.created_documents or "[]")
		except (TypeError, ValueError):
			documents = []
		references = (
			{name for name in documents if isinstance(name, str)} if isinstance(documents, list) else set()
		)
		if not (references & openings or sha256(job.name.encode()).hexdigest() in request_keys):
			continue
		if references - openings or job.status in ("Queued", "Running"):
			blockers.append(job.name)
		else:
			delete.append(job.name)
	return delete, blockers


def _retained_voucher_links(keys, erased, *, lock=False):
	"""Check native and custom static links without deleting unrelated documents."""
	for doctype, names in _by_type(keys):
		if doctype not in NATIVE_VOUCHERS:
			continue
		for field in get_link_fields(doctype):
			ref_type = field["parent"]
			fieldname = field["fieldname"]
			meta = frappe.get_meta(ref_type)
			if not meta.has_field(fieldname):
				continue
			if meta.issingle:
				if frappe.db.get_single_value(ref_type, fieldname) in names:
					yield ref_type, ref_type
				continue
			fields = ["name", "parent", "parenttype"] if meta.istable else ["name"]
			for row in frappe.db.get_values(
				ref_type,
				{fieldname: ("in", sorted(names))},
				fields,
				as_dict=True,
				for_update=lock,
			):
				identity = (row.parenttype, row.parent) if meta.istable else (ref_type, row.name)
				if (ref_type, row.name) not in erased:
					yield identity


def _delete_attachment_blobs(urls):
	from frappe.core.doctype.file.utils import delete_file

	for url in sorted(urls):
		try:
			if not any(
				frappe.db.exists(doctype, {field: url})
				for doctype, field in (("File", "file_url"), ("File", "thumbnail_url"), ("Item", "image"))
			):
				delete_file(url)
		except Exception:
			frappe.logger("temple_inventory.initial_count").exception(
				"Could not remove an unreferenced attachment"
			)


# These are the dynamic references and tags that Frappe removes or clears in delete_doc.
DELETE_REFERENCES = (
	("Submission Queue", "ref_doctype", "ref_docname"),
	("ToDo", "reference_type", "reference_name"),
	("Email Unsubscribe", "reference_doctype", "reference_name"),
	("DocShare", "share_doctype", "share_name"),
	("Version", "ref_doctype", "docname"),
	("Comment", "reference_doctype", "reference_name"),
	("View Log", "reference_doctype", "reference_name"),
	("Document Follow", "ref_doctype", "ref_docname"),
	("Notification Log", "document_type", "document_name"),
	("Communication Link", "link_doctype", "link_name"),
	("Tag Link", "document_type", "document_name"),
	("File", "attached_to_doctype", "attached_to_name"),
)
CLEAR_REFERENCES = (
	("Communication", "reference_doctype", "reference_name"),
	("Activity Log", "reference_doctype", "reference_name"),
	("Activity Log", "timeline_doctype", "timeline_name"),
	("Batch", "reference_doctype", "reference_name"),
)
PENDING = ("Queued", "In Progress")
FILE_FIELDS = (
	"file_name",
	"file_url",
	"is_private",
	"attached_to_doctype",
	"attached_to_name",
	"content_hash",
	"thumbnail_url",
	"is_folder",
)
ENTRY_LINKS = (
	"work_order",
	"job_card",
	"purchase_order",
	"project",
	"subcontracting_order",
	"subcontracting_inward_order",
	"pick_list",
	"asset_repair",
	"outgoing_stock_entry",
)
DETAIL_LINKS = (
	"material_request",
	"project",
	"pick_list_item",
	"quality_inspection",
	"against_stock_entry",
	"ste_detail",
)


def _rows(doctype, filters, fields=(), *, lock):
	return frappe.db.get_values(
		doctype, filters, ["name", "modified", *fields], as_dict=True, order_by="name", for_update=lock
	)


def _repost_stock_scope(row, ledger_for, *, lock):
	"""Find scheduled and resumed work, including later vouchers feeding dependent SLEs."""
	from erpnext.stock.stock_ledger import get_reposting_data
	from erpnext.stock.utils import get_combine_datetime

	vouchers = set()
	work = {}
	if row.voucher_no:
		vouchers.add((row.voucher_type, row.voucher_no))
	posting = get_combine_datetime(row.posting_date, row.posting_time or "00:00:00")

	def add_work(item, warehouse, start):
		if item and warehouse:
			pair = (item, warehouse)
			if pair not in work or start < work[pair]:
				work[pair] = start

	for key in vouchers:
		for line in ledger_for(key):
			add_work(line.item_code, line.warehouse, min(line.posting_datetime or posting, posting))
	add_work(row.item_code, row.warehouse, posting)
	for item in loads(row.items_to_be_repost or "[]"):
		add_work(item["item_code"], item["warehouse"], posting)
	if row.reposting_data_file:
		data = get_reposting_data(row.reposting_data_file)
		if not data:
			raise ValueError("Missing repost progress")
		vouchers.update(tuple(key) for key in data.get("repost_affected_transaction", []))
		for line in data.get("item_wh_wise_last_posted_sle", {}).values():
			add_work(line["item_code"], line["warehouse"], posting)

	# GL reposting for a transaction looks up future vouchers using the Cartesian
	# product of the source items and warehouses. It can affect a retained voucher.
	gl_items = {item for item, _ in work}
	gl_warehouses = {warehouse for _, warehouse in work}
	if gl_items and gl_warehouses and erpnext.is_perpetual_inventory_enabled(row.company):
		for line in frappe.db.get_values(
			"Stock Ledger Entry",
			{
				"company": row.company,
				"item_code": ("in", sorted(gl_items)),
				"warehouse": ("in", sorted(gl_warehouses)),
				"posting_datetime": (">=", posting),
				"is_cancelled": 0,
			},
			["voucher_type", "voucher_no"],
			as_dict=True,
			for_update=lock,
		):
			vouchers.add((line.voucher_type, line.voucher_no))

	visited = {}
	expanded_vouchers = set()
	while pending := sorted(pair for pair in work if visited.get(pair) != work[pair]):
		for item, warehouse in pending:
			start = visited[item, warehouse] = work[item, warehouse]
			for line in frappe.db.get_values(
				"Stock Ledger Entry",
				{
					"item_code": item,
					"warehouse": warehouse,
					"posting_datetime": (">=", start),
					"is_cancelled": 0,
				},
				["voucher_type", "voucher_no"],
				as_dict=True,
				for_update=lock,
			):
				key = (line.voucher_type, line.voucher_no)
				vouchers.add(key)
				if key in expanded_vouchers:
					continue
				expanded_vouchers.add(key)
				# The other ledger legs of a transfer, manufacture or repack can
				# carry this valuation into further item and warehouse pairs.
				if key[0] == "Stock Entry":
					for leg in ledger_for(key):
						add_work(leg.item_code, leg.warehouse, leg.posting_datetime or start)
	pairs = set(work)
	for key in vouchers:
		pairs.update((line.item_code, line.warehouse) for line in ledger_for(key))
	return pairs, vouchers


def _reposts(snapshot, keys, affected_pairs, *, lock):
	related = {row.name for row in _related(REPOST, "voucher_type", "voucher_no", keys, lock=lock)}
	fields = (
		"company",
		"docstatus",
		"status",
		"based_on",
		"item_code",
		"warehouse",
		"voucher_type",
		"voucher_no",
		"posting_date",
		"posting_time",
		"items_to_be_repost",
		"reposting_data_file",
		"reposting_reference",
		"amended_from",
	)
	rows = {
		row.name: row
		for row in _rows(
			REPOST,
			{"company": snapshot.company, "docstatus": 1, "status": ("in", PENDING)},
			fields,
			lock=lock,
		)
	}
	if related:
		rows.update(
			{row.name: row for row in _rows(REPOST, {"name": ("in", sorted(related))}, fields, lock=lock)}
		)
	ledger = {}

	def ledger_for(key):
		if key not in ledger:
			ledger[key] = frappe.db.get_values(
				"Stock Ledger Entry",
				{"voucher_type": key[0], "voucher_no": key[1]},
				["item_code", "warehouse", "posting_datetime"],
				as_dict=True,
				for_update=lock,
			)
		return ledger[key]

	delete, blockers = {}, []
	for name, row in sorted(rows.items()):
		if row.docstatus != 1 or row.status not in PENDING:
			delete[name] = row
			continue
		try:
			pairs, vouchers = _repost_stock_scope(row, ledger_for, lock=lock)
		except (ValueError, KeyError, TypeError, AttributeError, OSError, frappe.DoesNotExistError):
			blockers.append(
				dict(doctype=REPOST, name=name, reason="Cannot determine the valuation repost scope.")
			)
			continue
		if name not in related and not (pairs & affected_pairs or vouchers & keys):
			continue
		if pairs - affected_pairs or vouchers - keys or row.company != snapshot.company:
			blockers.append(
				dict(doctype=REPOST, name=name, reason="The valuation repost affects stock outside the fold.")
			)
		else:
			delete[name] = row

	if pending := {name for name, row in delete.items() if row.docstatus == 1 and row.status in PENDING}:
		blockers.extend(
			dict(doctype=REPOST, name=name, reason="A worker is actively executing the valuation repost.")
			for name in _running_reposts(pending)
		)
	if delete:
		for field in ("reposting_reference", "amended_from"):
			for row in _rows(REPOST, {field: ("in", sorted(delete))}, lock=lock):
				if row.name not in delete:
					blockers.append(
						dict(
							doctype=REPOST, name=row.name, reason="References a valuation repost in the fold."
						)
					)
	return delete, blockers


def _running_reposts(names):
	"""An abandoned In Progress row is safe to supersede after its worker has exited."""
	from frappe.utils.background_jobs import get_workers

	for worker in get_workers():
		job = worker.get_current_job()
		if not job or job.kwargs.get("site") != frappe.local.site:
			continue
		args = job.kwargs.get("kwargs", {})
		method = job.kwargs.get("method")
		if not isinstance(method, str):
			method = f"{getattr(method, '__module__', '')}.{getattr(method, '__name__', '')}"
		if method == f"{REPOST_MODULE}.execute_reposting_entry":
			if args.get("name") in names:
				yield args["name"]
		elif args.get("job_type") == f"{REPOST_MODULE}.repost_entries":
			yield from names


def cleanup_blockers(snapshot, keys, *, financial_only=False, lock=False):
	if not financial_only:
		return build_cleanup_manifest(snapshot, keys, lock=lock)[1]
	return [
		dict(snapshot.descriptor((row[type_field], row[name_field])), reason=f"Referenced by {doctype}.")
		for doctype, type_field, name_field in ACCOUNTING_REFERENCES
		for row in _related(doctype, type_field, name_field, keys, (type_field, name_field), lock=lock)
	]


def _stock_graph(snapshot, keys, target_pairs, *, lock):
	roots = defaultdict(dict)
	blockers = cleanup_blockers(snapshot, keys, financial_only=True, lock=lock)
	locations = set(snapshot.warehouses)
	bundles, affected_pairs = set(), set(target_pairs)
	for doctype, names in _by_type(keys):
		voucher_filter = {"voucher_type": doctype, "voucher_no": ("in", sorted(names))}
		if doctype in NATIVE_VOUCHERS:
			fields = ["company", "purpose", "docstatus", "amended_from"]
			if doctype == "Stock Entry":
				fields.extend(("ti_movement_kind", *ENTRY_LINKS))
			for row in _rows(doctype, {"name": ("in", sorted(names))}, fields, lock=lock):
				key = (doctype, row.name)
				roots[doctype][row.name] = row
				if row.company != snapshot.company or set(snapshot.locations[key]) - locations:
					blockers.append(
						dict(snapshot.descriptor(key), reason="The voucher affects stock outside the fold.")
					)
				if row.amended_from and (doctype, row.amended_from) not in keys:
					blockers.append(
						dict(snapshot.descriptor(key), reason="An earlier amendment lies outside the fold.")
					)
				if frappe.get_doc(*key).is_locked:
					blockers.append(dict(snapshot.descriptor(key), reason="A native stock action is queued."))
				if doctype == "Stock Entry" and (links := [field for field in ENTRY_LINKS if row[field]]):
					blockers.append(
						dict(
							snapshot.descriptor(key),
							reason="Native Stock Entry posting links: " + ", ".join(links) + ".",
						)
					)
			detail = "Stock Entry Detail" if doctype == "Stock Entry" else "Stock Reconciliation Item"
			bundle_fields = ["serial_and_batch_bundle"]
			if doctype == "Stock Reconciliation":
				bundle_fields.append("current_serial_and_batch_bundle")
			links = DETAIL_LINKS if doctype == "Stock Entry" else ()
			for row in _rows(
				detail,
				{"parenttype": doctype, "parent": ("in", sorted(names))},
				("parent", "parenttype", "parentfield", *bundle_fields, *links),
				lock=lock,
			):
				roots[detail][row.name] = row
				bundles.update(row[field] for field in bundle_fields if row[field])
				if labels := [field.replace("_", " ").title() for field in links if row[field]]:
					blockers.append(
						dict(
							snapshot.descriptor((doctype, row.parent)),
							reason="Native Stock Entry line posting links: " + ", ".join(labels) + ".",
						)
					)
		for name in names - roots[doctype].keys():
			blockers.append(
				dict(snapshot.descriptor((doctype, name)), reason="Unsupported or missing stock voucher.")
			)
		for row in _rows(
			"Stock Ledger Entry",
			voucher_filter,
			("warehouse", "item_code", "voucher_type", "voucher_no", "serial_no", "serial_and_batch_bundle"),
			lock=lock,
		):
			roots["Stock Ledger Entry"][row.name] = row
			affected_pairs.add((row.item_code, row.warehouse))
			key = (doctype, row.voucher_no)
			if row.warehouse not in locations:
				blockers.append(
					dict(snapshot.descriptor(key), reason="The ledger extends outside the fold scope.")
				)
			if row.serial_no:
				blockers.append(
					dict(snapshot.descriptor(key), reason="The voucher has serial-number history.")
				)
			if row.serial_and_batch_bundle:
				bundles.add(row.serial_and_batch_bundle)
		bundles.update(row.name for row in _rows("Serial and Batch Bundle", voucher_filter, lock=lock))

	if bundles:
		_collect_bundles(bundles, keys, locations, roots, blockers, lock=lock)
	roots[REPOST], repost_blockers = _reposts(snapshot, keys, affected_pairs, lock=lock)
	blockers.extend(repost_blockers)
	imports, import_blockers = _opening_imports(snapshot, keys, lock=lock)
	if imports:
		for row in _rows(
			"Inventory Import", {"name": ("in", imports)}, ("status", "created_documents"), lock=lock
		):
			roots["Inventory Import"][row.name] = row
	blockers.extend(
		dict(
			doctype="Inventory Import",
			name=name,
			reason="The import is active or references stock outside the fold.",
		)
		for name in import_blockers
	)
	return roots, blockers


def _collect_bundles(bundles, keys, locations, roots, blockers, *, lock):
	filters = {"name": ("in", sorted(bundles))}
	for row in _rows(
		"Serial and Batch Bundle", filters, ("voucher_type", "voucher_no", "warehouse"), lock=lock
	):
		roots["Serial and Batch Bundle"][row.name] = row
		if (row.voucher_no and (row.voucher_type, row.voucher_no) not in keys) or (
			row.warehouse and row.warehouse not in locations
		):
			blockers.append(
				dict(
					doctype="Serial and Batch Bundle",
					name=row.name,
					reason="The bundle belongs to another voucher.",
				)
			)
	for row in _rows(
		"Stock Ledger Entry",
		{"serial_and_batch_bundle": filters["name"]},
		("serial_and_batch_bundle",),
		lock=lock,
	):
		if row.name not in roots["Stock Ledger Entry"]:
			blockers.append(
				dict(
					doctype="Serial and Batch Bundle",
					name=row.serial_and_batch_bundle,
					reason="The bundle is used by another stock voucher.",
				)
			)
	for detail in ("Stock Entry Detail", "Stock Reconciliation Item"):
		fields = ["serial_and_batch_bundle"]
		if detail == "Stock Reconciliation Item":
			fields.append("current_serial_and_batch_bundle")
		for field in fields:
			for row in _rows(detail, {field: filters["name"]}, (field,), lock=lock):
				if row.name not in roots[detail]:
					blockers.append(
						dict(
							doctype="Serial and Batch Bundle",
							name=row[field],
							reason="The bundle is used by another stock voucher.",
						)
					)
	for row in _rows(
		"Serial and Batch Entry",
		{"parenttype": "Serial and Batch Bundle", "parent": filters["name"]},
		("parenttype", "parent", "parentfield", "serial_no"),
		lock=lock,
	):
		roots["Serial and Batch Entry"][row.name] = row
		if row.serial_no:
			blockers.append(
				dict(
					doctype="Serial and Batch Bundle",
					name=row.parent,
					reason="The bundle has serial-number history.",
				)
			)


def _collect_document_rows(roots, blockers, *, lock):
	"""Expand the native deletion graph, retaining exact row identities at every edge."""
	visited = set()
	while pending := {(doctype, name) for doctype, rows in roots.items() for name in rows} - visited:
		visited.update(pending)
		for doctype, names in _by_type(pending):
			for child in sorted({field.options for field in frappe.get_meta(doctype).get_table_fields()}):
				if not frappe.get_meta(child).is_virtual:
					for row in _rows(
						child,
						{"parenttype": doctype, "parent": ("in", sorted(names))},
						("parenttype", "parent", "parentfield"),
						lock=lock,
					):
						roots[child].setdefault(row.name, row)
		for doctype, type_field, name_field in DELETE_REFERENCES:
			if doctype == "Tag Link" and not frappe.db.table_exists(doctype):
				continue
			fields = FILE_FIELDS if doctype == "File" else (type_field, name_field)
			if doctype == "Submission Queue":
				fields = (*fields, "status")
			for row in _related(
				doctype, type_field, name_field, pending, ("name", "modified", *fields), lock=lock
			):
				roots[doctype].setdefault(row.name, row)
				if (doctype == "File" and row.is_folder) or (
					doctype == "Submission Queue" and row.status in PENDING
				):
					blockers.append(
						dict(
							doctype=doctype,
							name=row.name,
							reason="An attached folder or queued native action prevents folding.",
						)
					)
	return visited


def _collect_clears(manifest, erased, *, lock):
	for doctype, type_field, name_field in CLEAR_REFERENCES:
		for row in _related(
			doctype,
			type_field,
			name_field,
			erased,
			("name", "modified", type_field, name_field),
			lock=lock,
		):
			if (doctype, row.name) in erased:
				continue
			rows = manifest.setdefault(doctype, {})
			record = rows.setdefault(
				row.name, {"name": row.name, "modified": row.modified, "clear_fields": []}
			)
			record.update(row)
			record["clear_fields"].extend((type_field, name_field))


def _search_index_rows(erased):
	# MariaDB's global search table is MyISAM. Read its current entries for the
	# manifest and defer the derived-index deletion until the transaction commits.
	index = frappe.qb.Table("__global_search")
	for doctype, names in _by_type(erased):
		for row in (
			frappe.qb.from_(index)
			.select(index.name, index.doctype, index.title, index.content, index.route, index.published)
			.where((index.doctype == doctype) & index.name.isin(sorted(names)))
		).run(as_dict=True):
			row.modified = None
			row.content_hash = sha256((row.pop("content") or "").encode()).hexdigest()
			yield row


def build_cleanup_manifest(snapshot, keys, *, target_pairs=(), lock=False):
	"""Collect every deletion and reference clear for preview and locked execution."""
	keys = set(keys)
	if not keys and not target_pairs:
		return {"File": []}, []
	manifest, blockers = _stock_graph(snapshot, keys, target_pairs, lock=lock)
	erased = _collect_document_rows(manifest, blockers, lock=lock)
	_collect_clears(manifest, erased, lock=lock)
	for doctype, name in set(_retained_voucher_links(keys, erased, lock=lock)):
		blockers.append(dict(doctype=doctype, name=name, reason="References a stock voucher in the fold."))
	for doctype, type_field, name_field, name in (
		("Quality Inspection", "reference_type", "reference_name", "name"),
		("Landed Cost Purchase Receipt", "receipt_document_type", "receipt_document", "parent"),
		("Stock Reservation Entry", "voucher_type", "voucher_no", "name"),
		("Stock Reservation Entry", "from_voucher_type", "from_voucher_no", "name"),
	):
		for row in _related(doctype, type_field, name_field, keys, (name,), lock=lock):
			label = "Landed Cost Voucher" if name == "parent" else doctype
			blockers.append(
				dict(doctype=label, name=row[name], reason="References a stock voucher in the fold.")
			)
	locations = {location for _, location in target_pairs}
	for key in keys:
		locations.update(snapshot.locations[key] & snapshot.warehouses)
	if locations:
		for row in _rows(
			"Stock Reservation Entry",
			{"warehouse": ("in", sorted(locations)), "docstatus": 1},
			lock=lock,
		):
			blockers.append(
				dict(
					doctype="Stock Reservation Entry",
					name=row.name,
					reason="An active stock reservation touches the fold.",
				)
			)
	closing = (
		_rows("Stock Closing Entry", {"company": snapshot.company, "docstatus": 1}, lock=lock) if keys else ()
	)
	for row in closing:
		blockers.append(
			dict(
				doctype="Stock Closing Entry",
				name=row.name,
				reason="A submitted stock closing snapshot covers this company.",
			)
		)
	rows = {
		doctype: [entries[name] for name in sorted(entries)]
		for doctype, entries in sorted(manifest.items())
		if entries
	}
	rows.setdefault("File", [])
	if index := sorted(_search_index_rows(erased), key=lambda row: (row.name, row.doctype)):
		rows["__global_search"] = index
	blockers = {(row["doctype"], row["name"], row["reason"]): row for row in blockers}
	return loads(dumps(rows, default=str)), [blockers[key] for key in sorted(blockers)]


def _delete_search_index(rows):
	for row in rows:
		frappe.db.delete("__global_search", {"doctype": row["doctype"], "name": row["name"]})


def delete_vouchers(manifest):
	"""Execute the caller's locked, validated manifest inside the fold transaction."""
	for doctype in NATIVE_VOUCHERS:
		for row in manifest.get(doctype, ()):
			frappe.get_doc(doctype, row["name"], for_update=True).check_permission("delete")
	for doctype, rows in manifest.items():
		if doctype == "__global_search":
			frappe.db.after_commit.add(partial(_delete_search_index, rows))
			continue
		names = []
		for row in rows:
			if fields := row.get("clear_fields"):
				frappe.db.set_value(doctype, row["name"], dict.fromkeys(fields), update_modified=False)
			else:
				names.append(row["name"])
		if names:
			frappe.db.delete(doctype, {"name": ("in", names)})
			if not frappe.get_meta(doctype).istable:
				for name in names:
					frappe.clear_document_cache(doctype, name)
	urls = {
		url
		for row in manifest["File"]
		for url in (row["file_url"], row["thumbnail_url"])
		if url and url.startswith(("/files/", "/private/files/"))
	}
	if urls:
		frappe.db.after_commit.add(partial(_delete_attachment_blobs, urls))
