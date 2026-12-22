"""Keeping products in the collections their Item Group says they belong to.

A group's Default Website Collections apply to every product in it and in the groups under
it (see `content.group_default_collections`). The product push works them out each time, so
an Item moved to another group is right on its next save. What needs this module is the
other direction: the group itself changing -- its defaults edited, or the group moved under
another parent -- which touches products nobody saved, and the night, when anything taken
out of a collection by hand is put back.

Both queue a light "collections only" product row per published product, at sweep priority,
so a group of a few hundred designs is worked through in the queue's own batches and never
stands in front of a stock update.
"""

from __future__ import annotations

import frappe
from frappe.utils import cstr

from shopify_integration.sync.engine import SWEEP_PRIORITY, enqueue_sync


def enqueue_collections_check(store: str, item_code: str) -> str | None:
	return enqueue_sync(
		store,
		"product",
		dedupe_key=f"website-collections:{store}:{item_code}",
		ref_doctype="Item",
		ref_docname=item_code,
		payload={"collections_only": 1},
		priority=SWEEP_PRIORITY,
	)


def on_item_group_change(doc, method=None) -> None:
	"""doc_event on Item Group. Cheap: decides whether to hand the group to a worker."""
	if not _defaults_changed(doc) and not (
		doc.get_doc_before_save() is not None
		and doc.has_value_changed("parent_item_group")
		and _any_defaults()
	):
		return

	frappe.enqueue(
		"shopify_integration.outbound.website_collections.recheck_group",
		queue="long",
		job_id=f"shopify_website_collections::{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		item_group=doc.name,
	)


def _defaults_changed(doc) -> bool:
	def gids(source) -> list[str]:
		return sorted(
			cstr(row.collection_gid).strip()
			for row in (source.get("shopify_default_collections") or [])
			if cstr(row.collection_gid).strip()
		)

	before = doc.get_doc_before_save()
	return gids(doc) != (gids(before) if before is not None else [])


def _any_defaults() -> bool:
	return bool(
		frappe.db.exists(
			"Shopify Item Collection",
			{"parenttype": "Item Group", "parentfield": "shopify_default_collections"},
		)
	)


def recheck_group(item_group: str) -> dict:
	"""Queue a collections check for every published product in a group and those under it.

	Found by joining to the links, so the thousands of unpublished items under a group cost
	nothing. The product's own group is the template's, which is what the push reads.
	"""
	from shopify_integration.outbound.collections import _descendant_groups

	groups = [item_group, *_descendant_groups(item_group)]
	published = frappe.db.sql(
		"""
		SELECT DISTINCT link.store, COALESCE(NULLIF(link.template_item, ''), link.item_code) AS item_code
		FROM `tabShopify Item Link` link
		JOIN `tabItem` item ON item.name = COALESCE(NULLIF(link.template_item, ''), link.item_code)
		WHERE item.item_group IN %(groups)s
		  AND IFNULL(link.product_gid, '') != ''
		""",
		{"groups": tuple(groups)},
		as_dict=True,
	)

	queued = 0
	for row in published:
		if frappe.get_cached_value(
			"Shopify Store", row.store, "sync_website_content"
		) and enqueue_collections_check(row.store, row.item_code):
			queued += 1
	frappe.db.commit()
	return {"checked": len(published), "queued": queued}


def reconcile_website_collections(store_doc) -> dict:
	"""Nightly: every published product that should be in a manual collection, or that this
	app once put in one, is checked against what Shopify actually holds."""
	from shopify_integration.outbound.content import group_default_collections

	if not store_doc.get("sync_website_content"):
		return {"checked": 0, "queued": 0, "skipped": "sync_website_content is off"}

	subjects = frappe.db.sql(
		"""
		SELECT COALESCE(NULLIF(link.template_item, ''), link.item_code) AS item_code,
		       MAX(IFNULL(link.app_collections, '')) AS owned
		FROM `tabShopify Item Link` link
		WHERE link.store = %(store)s AND IFNULL(link.product_gid, '') != ''
		GROUP BY COALESCE(NULLIF(link.template_item, ''), link.item_code)
		""",
		{"store": store_doc.name},
		as_dict=True,
	)
	if not subjects:
		return {"checked": 0, "queued": 0}

	codes = [row.item_code for row in subjects]
	own_rows = set(
		frappe.get_all(
			"Shopify Item Collection",
			filters={"parenttype": "Item", "parentfield": "shopify_collections", "parent": ["in", codes]},
			pluck="parent",
		)
	)
	groups = dict(
		frappe.get_all("Item", filters={"name": ["in", codes]}, fields=["name", "item_group"], as_list=True)
	)
	group_has_defaults: dict[str, bool] = {}

	checked = queued = 0
	for row in subjects:
		group = cstr(groups.get(row.item_code))
		if group not in group_has_defaults:
			group_has_defaults[group] = bool(group_default_collections(group))
		if not (row.item_code in own_rows or group_has_defaults[group] or row.owned not in ("", "[]")):
			continue
		checked += 1
		if enqueue_collections_check(store_doc.name, row.item_code):
			queued += 1
	return {"checked": checked, "queued": queued}
