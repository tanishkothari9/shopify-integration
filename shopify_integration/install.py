"""Install and migrate hooks.

Composite indexes live here rather than in the doctype JSON because Frappe's schema
definition only expresses single-column indexes, and the queue's performance depends on
multi-column ones.
"""

from __future__ import annotations

import frappe

#: (doctype, columns, index name). Spec §5.5, §5.4.
COMPOSITE_INDEXES = [
	# The drain query: every claim pass filters on exactly these three columns, in this order.
	# The claim query, in its exact order: store, state, then priority before creation.
	("Shopify Sync Queue", ["store", "state", "priority", "next_attempt_at"], "sync_queue_claim"),
	("Shopify Sync Queue", ["store", "state", "next_attempt_at"], "sync_queue_drain"),
	# Supports the dashboard's per-store failure counts without scanning the table.
	("Shopify Sync Queue", ["store", "operation", "state"], "sync_queue_store_op"),
	# Event log lookups when replaying a store's history for support.
	("Shopify Event Log", ["store", "topic", "status"], "event_log_store_topic"),
	# The inbound retry sweep: failed events that are due another attempt.
	("Shopify Event Log", ["status", "next_attempt_at"], "event_log_retry_due"),
	# Resolving an order line's SKU to a mapping, per store.
	("Shopify Item Link", ["store", "sku"], "item_link_store_sku"),
	# The inventory delta query: "links whose watermark predates the bin's last change".
	("Shopify Item Link", ["store", "inventory_synced_on"], "item_link_store_synced"),
	# Finding every link for a product, which product webhooks and unlinking both need.
	("Shopify Item Link", ["store", "product_gid"], "item_link_store_product"),
	# Watching a store's in-flight bulk operations.
	("Shopify Bulk Operation", ["store", "type", "status"], "bulk_op_store_type_status"),
]

#: (doctype, columns, constraint name). These are correctness constraints, not performance
#: ones: without them a re-run of the catalogue import could create a second mapping for the
#: same variant, and inventory would then be pushed twice with different answers.
UNIQUE_CONSTRAINTS = [
	("Shopify Item Link", ["store", "item_code"], "item_link_store_item"),
	("Shopify Item Link", ["store", "variant_gid"], "item_link_store_variant"),
	# One Sales Order per Shopify order, per store (spec §8.3). This constraint is what makes
	# duplicate webhook delivery a no-op rather than a second order for the same sale.
	("Sales Order", ["shopify_store", "shopify_order_gid"], "so_shopify_order"),
	# One credit note per Shopify refund, per store (spec §8.6). Without this a redelivered
	# refunds/create webhook would credit the customer twice.
	("Sales Invoice", ["shopify_store", "shopify_refund_gid"], "si_shopify_refund"),
]


#: Custom fields that link ERPNext documents back to Shopify (spec §8.3, §17).
#:
#: Custom fields rather than a separate link doctype: a user looking at a Sales Order needs to
#: see which Shopify order it came from.
#: Stands in for "work it out from the doctype at install time".
#:
#: A Section Break does not merely add a section: Frappe moves every field after it, up to
#: the next section, inside the new one. Anchoring ours mid-section therefore hid a good part
#: of three forms -- Sales Order's transaction_date, delivery_date, company and pos_profile,
#: Sales Invoice's return_against, is_debit_note and update flags, Delivery Note's
#: return_against and issue_credit_note -- inside a collapsed "Shopify" section nobody would
#: think to open.
END_OF_FORM = "__end_of_form__"

#: Fieldtypes that close a section. A field followed by one of these already ends its
#: section, so a Section Break placed after it absorbs nothing.
SECTION_ENDERS = ("Section Break", "Tab Break")


CUSTOM_FIELDS = {
	"Sales Order": [
		{
			"fieldname": "shopify_section",
			"fieldtype": "Section Break",
			"label": "Shopify",
			"insert_after": END_OF_FORM,
			"collapsible": 1,
		},
		{
			"fieldname": "shopify_store",
			"fieldtype": "Link",
			"options": "Shopify Store",
			"label": "Shopify Store",
			"insert_after": "shopify_section",
			"read_only": 1,
		},
		{
			"fieldname": "shopify_order_gid",
			"fieldtype": "Data",
			"label": "Shopify Order GID",
			"insert_after": "shopify_store",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "shopify_order_number",
			"fieldtype": "Data",
			"label": "Shopify Order Number",
			"insert_after": "shopify_order_gid",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "shopify_test_order",
			"fieldtype": "Check",
			"label": "Shopify Test Order",
			"insert_after": "shopify_order_number",
			"read_only": 1,
			"default": "0",
			"description": "Made from an order Shopify marks as a test -- the Bogus Gateway or a payment provider in test mode. No real money moved. Filter on this to find and reverse every document a test order produced.",
		},
	],
	"Sales Invoice": [
		{
			"fieldname": "shopify_section",
			"fieldtype": "Section Break",
			"label": "Shopify",
			"insert_after": END_OF_FORM,
			"collapsible": 1,
		},
		{
			"fieldname": "shopify_store",
			"fieldtype": "Link",
			"options": "Shopify Store",
			"label": "Shopify Store",
			"insert_after": "shopify_section",
			"read_only": 1,
		},
		{
			"fieldname": "shopify_order_gid",
			"fieldtype": "Data",
			"label": "Shopify Order GID",
			"insert_after": "shopify_store",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "shopify_refund_gid",
			"fieldtype": "Data",
			"label": "Shopify Refund GID",
			"insert_after": "shopify_order_gid",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "shopify_test_order",
			"fieldtype": "Check",
			"label": "Shopify Test Order",
			"insert_after": "shopify_refund_gid",
			"read_only": 1,
			"default": "0",
			"description": "Made from an order Shopify marks as a test -- the Bogus Gateway or a payment provider in test mode. No real money moved. Filter on this to find and reverse every document a test order produced.",
		},
	],
	"Payment Entry": [
		{
			"fieldname": "shopify_test_order",
			"fieldtype": "Check",
			"label": "Shopify Test Order",
			"insert_after": END_OF_FORM,
			"read_only": 1,
			"default": "0",
			"description": "Made from an order Shopify marks as a test -- the Bogus Gateway or a payment provider in test mode. No real money moved.",
		},
	],
	"Delivery Note": [
		{
			"fieldname": "shopify_section",
			"fieldtype": "Section Break",
			"label": "Shopify",
			"insert_after": END_OF_FORM,
			"collapsible": 1,
		},
		{
			"fieldname": "shopify_store",
			"fieldtype": "Link",
			"options": "Shopify Store",
			"label": "Shopify Store",
			"insert_after": "shopify_section",
			"read_only": 1,
		},
		{
			"fieldname": "shopify_order_gid",
			"fieldtype": "Data",
			"label": "Shopify Order GID",
			"insert_after": "shopify_store",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "shopify_fulfillment_gid",
			"fieldtype": "Data",
			"label": "Shopify Fulfillment GID",
			"insert_after": "shopify_order_gid",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "shopify_test_order",
			"fieldtype": "Check",
			"label": "Shopify Test Order",
			"insert_after": "shopify_fulfillment_gid",
			"read_only": 1,
			"default": "0",
			"description": "Made from an order Shopify marks as a test -- the Bogus Gateway or a payment provider in test mode. No real money moved. Filter on this to find and reverse every document a test order produced.",
		},
	],
	"Item": [
		{
			"fieldname": "publish_to_shopify",
			"fieldtype": "Check",
			"label": "Publish to Shopify",
			"insert_after": "item_group",
			"default": "0",
			"description": (
				"Create this item as a product on every Shopify store set to publish new items. "
				"Off by default and per item on purpose: most of an ERPNext catalogue is raw "
				"materials, packaging and internal parts that must never appear in a shop."
			),
		},
		{
			"fieldname": "shopify_website_section",
			"fieldtype": "Section Break",
			"label": "Website (Shopify)",
			"insert_after": END_OF_FORM,
			"collapsible": 1,
			"description": "What the storefront shows. ERPNext is the master for all of it; leave a field empty and the Item's own name or description is sent instead. On a product with sizes, fill these in on the template -- the variants inherit them.",
		},
		{
			"fieldname": "shopify_title",
			"fieldtype": "Data",
			"label": "Website Title",
			"length": 255,
			"insert_after": "shopify_website_section",
		},
		{
			"fieldname": "shopify_handle",
			"fieldtype": "Data",
			"label": "URL Handle",
			"insert_after": "shopify_title",
			"description": "Letters, numbers and hyphens. Changing it after the product is live leaves a redirect behind, so existing links keep working.",
		},
		{
			"fieldname": "shopify_description",
			"fieldtype": "Text Editor",
			"label": "Website Description",
			"insert_after": "shopify_handle",
		},
		{
			"fieldname": "shopify_seo_title",
			"fieldtype": "Data",
			"label": "SEO Title",
			"length": 70,
			"insert_after": "shopify_description",
			"description": "What Google shows as the headline. 70 characters.",
		},
		{
			"fieldname": "shopify_seo_description",
			"fieldtype": "Small Text",
			"label": "SEO Description",
			"length": 320,
			"insert_after": "shopify_seo_title",
			"description": "What Google shows underneath. 320 characters.",
		},
		{
			"fieldname": "shopify_tags",
			"fieldtype": "Small Text",
			"label": "Tags",
			"insert_after": "shopify_seo_description",
			"description": "Comma separated.",
		},
		{
			"fieldname": "shopify_product_category",
			"fieldtype": "Data",
			"label": "Product Category",
			"insert_after": "shopify_tags",
			"description": "Shopify's taxonomy category, as a GID -- gid://shopify/TaxonomyCategory/aa-1-23-2-1 is Saris. Setting it is what makes the category's own attributes available as metafields.",
		},
		{
			"fieldname": "shopify_metafields",
			"fieldtype": "Table",
			"options": "Shopify Item Metafield",
			"label": "Metafields",
			"insert_after": "shopify_product_category",
		},
		{
			"fieldname": "shopify_collections",
			"fieldtype": "Table",
			"options": "Shopify Item Collection",
			"label": "Collections",
			"insert_after": "shopify_metafields",
			"description": "Manual collections only. Automatic collections decide their own membership, and the GST tax collections are never touched from here.",
		},
		{
			"fieldname": "shopify_image_alts",
			"fieldtype": "Table",
			"options": "Shopify Image Alt",
			"label": "Image Alt Text",
			"insert_after": "shopify_collections",
		},
	],
	# Collections every product in the group -- or in a group under it -- belongs to on the
	# website. Worked out when a product is pushed, never copied onto the Item: the website
	# tool replaces the Item's own table whole whenever it saves.
	"Item Group": [
		{
			"fieldname": "shopify_website_section",
			"fieldtype": "Section Break",
			"label": "Shopify Website",
			"insert_after": END_OF_FORM,
			"collapsible": 1,
		},
		{
			"fieldname": "shopify_default_collections",
			"fieldtype": "Table",
			"options": "Shopify Item Collection",
			"label": "Default Website Collections",
			"insert_after": "shopify_website_section",
			"description": "Manual Shopify collections for every published product in this group and the groups under it, on top of the collections set on each Item. Automatic collections and the GST tax collections cannot be used here.",
		},
	],
	"Customer": [
		{
			"fieldname": "shopify_customer_gid",
			"fieldtype": "Data",
			"label": "Shopify Customer GID",
			"insert_after": "customer_group",
			"read_only": 1,
			"no_copy": 1,
		},
	],
}


def end_of_form_anchor(doctype: str) -> str | None:
	"""A field the Shopify section can follow without swallowing the rest of the form.

	The only safe anchor is a field that already ends its section -- one whose next field is
	a Section Break or a Tab Break, or which is last. The *last* such field puts the section
	at the end of the form, which is where a read-only integration panel belongs.

	Worked out from the live meta rather than hard-coded, because which field that is differs
	by ERPNext version and by whatever else is installed. Our own fields are ignored, so the
	answer does not drift every time this runs.
	"""
	ours = {field["fieldname"] for field in CUSTOM_FIELDS.get(doctype, [])}
	fields = [field for field in frappe.get_meta(doctype).fields if field.fieldname not in ours]

	anchor = None
	for index, field in enumerate(fields):
		if field.fieldtype in (*SECTION_ENDERS, "Column Break"):
			continue
		following = fields[index + 1] if index + 1 < len(fields) else None
		if following is None or following.fieldtype in SECTION_ENDERS:
			anchor = field.fieldname
	return anchor


def _resolved(doctype: str, field: dict) -> dict:
	"""One field definition with its placeholder anchor filled in."""
	# Stamped with the module so they are identifiable as ours in the Custom Field list.
	field = dict(field, module="Shopify Integration")
	if field.get("insert_after") != END_OF_FORM:
		return field

	anchor = end_of_form_anchor(doctype)
	if anchor:
		field["insert_after"] = anchor
	else:
		# Nothing to anchor on. Frappe appends, which is the same place we were aiming for.
		field.pop("insert_after", None)
	return field


def ensure_custom_fields():
	"""Create the app's custom fields, and move them if they are in the wrong place.

	Runs after every migrate, and `create_custom_fields` updates what it finds, so a site
	installed while the Shopify section sat mid-form has it moved to the end on the next
	migrate without anyone doing anything.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	resolved = {
		doctype: [_resolved(doctype, field) for field in fields] for doctype, fields in CUSTOM_FIELDS.items()
	}
	create_custom_fields(resolved, ignore_validate=True)


def after_install():
	"""Runs once, on a fresh `install-app`.

	Needed as well as after_migrate because Frappe marks every entry in patches.txt as
	already-applied when an app is first installed. Without this hook a brand new site would
	silently never get the composite indexes, and the drain query would table-scan.
	"""
	ensure_custom_fields()
	ensure_composite_indexes()


def after_migrate():
	ensure_custom_fields()
	ensure_composite_indexes()


def ensure_composite_indexes():
	"""Create the composite indexes and unique constraints. Idempotent."""
	for doctype, columns, index_name in COMPOSITE_INDEXES:
		if not frappe.db.table_exists(doctype):
			continue
		try:
			frappe.db.add_index(doctype, columns, index_name)
		except Exception:
			# add_index is create-if-missing on MariaDB, but a concurrent migrate on another
			# bench worker can still race us. An index that already exists is success.
			frappe.log_error(
				title=f"Could not create index {index_name} on {doctype}",
				message=frappe.get_traceback(),
			)

	for doctype, columns, constraint_name in UNIQUE_CONSTRAINTS:
		if not frappe.db.table_exists(doctype):
			continue
		try:
			frappe.db.add_unique(doctype, columns, constraint_name)
		except Exception:
			# Unlike an index, this one can fail for a reason worth seeing: duplicate rows
			# already in the table. Log loudly rather than leaving the constraint silently
			# absent, because its absence is a correctness problem, not a slow query.
			frappe.log_error(
				title=f"Could not create unique constraint {constraint_name} on {doctype}",
				message=frappe.get_traceback(),
			)
