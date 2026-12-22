"""Manual Shopify collections, made from ERPNext.

Each live show gets a collection of its own, holding every design shown in it. The internal
tool that runs the shows never talks to Shopify, so it asks this app to make the collection,
then lists it on each design's Item -- and the product sync puts the products in.

One call, keyed by handle, and safe to repeat: asking for a handle that already exists hands
back that collection rather than making a second one. A retry after a timeout therefore
cannot leave the shop with two "Live 21 Nov" collections and the products split between them.
"""

from __future__ import annotations

import re

import frappe
from frappe import _
from frappe.utils import cstr, escape_html
from frappe.utils.synchronization import filelock

from shopify_integration.api.client import ShopifyClient, load_query
from shopify_integration.exceptions import ShopifyError
from shopify_integration.outbound.collections import tax_collection_map
from shopify_integration.outbound.content import HANDLE_PATTERN, MAX_TITLE

#: Who may make one. Collections are part of the catalogue, so the people who keep it.
ALLOWED_ROLES = ("Item Manager", "System Manager")

#: "GST 5%", "gst-3", "GST3". The tax collections carry Shopify's price overrides, and which
#: products are in them follows each item's tax template; a look-alike made by hand is how a
#: product ends up charged the wrong tax at checkout.
GST_PATTERN = re.compile(r"(?:^|[^a-z])gst", re.IGNORECASE)


@frappe.whitelist(methods=["POST"])
def create_manual_collection(
	title: str,
	handle: str | None = None,
	description: str | None = None,
	store: str | None = None,
) -> dict:
	"""Make a manual collection on Shopify and put it on the Online Store, or return the one
	that already has this handle.

	Returns ``{gid, handle, title, created, published}``. `handle` and `title` are Shopify's
	own, which for an existing collection may differ from the ones asked for. `published`
	is False when the shop refused the publish; the collection still exists, and calling
	again retries it.
	"""
	if set(ALLOWED_ROLES).isdisjoint(frappe.get_roles()):
		frappe.throw(
			_("Only an Item Manager or System Manager can create Shopify collections."),
			frappe.PermissionError,
		)

	title = cstr(title).strip()
	if not title:
		frappe.throw(_("Title is required."))
	if len(title) > MAX_TITLE:
		frappe.throw(_("A collection title can be at most {0} characters.").format(MAX_TITLE))

	handle = cstr(handle).strip() or handle_from(title)
	if not handle:
		frappe.throw(_("Give a handle: {0} has no letters or numbers to make one from.").format(title))
	if len(handle) > MAX_TITLE or not HANDLE_PATTERN.match(handle):
		frappe.throw(_("Handle may only contain lowercase letters, numbers and hyphens: {0}").format(handle))

	for text in (title, handle):
		if GST_PATTERN.search(text):
			_refuse_tax_collection(text)

	store = _store_for(store)
	store_doc = frappe.get_cached_doc("Shopify Store", store)

	# Held across the lookup and the create. Two calls for the same show arriving together
	# would otherwise both find nothing, and Shopify would make the second one with "-1"
	# on the end of its handle.
	with filelock(f"shopify-collection-{store}-{handle}"[:120], timeout=60):
		client = ShopifyClient.for_store(store)
		existing = _by_handle(client, handle)
		if existing:
			_refuse_unusable(store_doc, existing)
			collection, created = existing, False
		else:
			collection, created = _create(client, title, handle, description), True

		published = _publish(client, store, cstr(collection["id"]))

	return {
		"gid": cstr(collection["id"]),
		"handle": cstr(collection.get("handle")),
		"title": cstr(collection.get("title")),
		"created": created,
		"published": published,
	}


def handle_from(title: str) -> str:
	"""Shopify's handle shape from a title: "Live 21 Nov 2026: Gold" -> "live-21-nov-2026-gold".

	Every run of anything else, the en dash in a show's name included, becomes one hyphen.
	"""
	return re.sub(r"[^a-z0-9]+", "-", cstr(title).lower()).strip("-")[:MAX_TITLE].strip("-")


def _refuse_tax_collection(name: str) -> None:
	frappe.throw(
		_(
			"{0} looks like a GST tax collection. Those follow each item's tax template and "
			"cannot be made here."
		).format(name)
	)


def _store_for(store: str | None) -> str:
	"""The store named, or the only enabled one. Never a guess between several."""
	if store:
		enabled = frappe.db.get_value("Shopify Store", store, "enabled")
		if enabled is None:
			frappe.throw(_("Shopify Store {0} does not exist.").format(store))
		if not enabled:
			frappe.throw(_("Shopify Store {0} is not enabled.").format(store))
		return store

	stores = frappe.get_all("Shopify Store", filters={"enabled": 1}, pluck="name", order_by="name")
	if not stores:
		frappe.throw(_("No Shopify store is enabled."))
	if len(stores) > 1:
		frappe.throw(_("More than one Shopify store is enabled ({0}); pass store.").format(", ".join(stores)))
	return stores[0]


def _by_handle(client: ShopifyClient, handle: str) -> dict | None:
	data = client.execute(load_query("collection_by_handle"), {"handle": handle}, cost_hint=2)
	return data.get("collectionByIdentifier") or None


def _refuse_unusable(store_doc, collection: dict) -> None:
	"""An existing collection the show's products could not be put in, refused by name."""
	if cstr(collection.get("id")) in set(tax_collection_map(store_doc).values()):
		_refuse_tax_collection(cstr(collection.get("title")) or cstr(collection.get("handle")))
	if collection.get("ruleSet"):
		frappe.throw(
			_(
				"{0} already exists on Shopify as an automatic collection, so products cannot be "
				"added to it by hand. Use another handle."
			).format(cstr(collection.get("handle")))
		)


def _create(client: ShopifyClient, title: str, handle: str, description: str | None) -> dict:
	collection_input = {"title": title, "handle": handle}
	paragraphs = [line.strip() for line in cstr(description).splitlines() if line.strip()]
	if paragraphs:
		collection_input["descriptionHtml"] = "".join(f"<p>{escape_html(p)}</p>" for p in paragraphs)

	# Shopify's userErrors raise inside execute, with Shopify's own message.
	data = client.execute(load_query("collection_create"), {"input": collection_input}, cost_hint=10)
	collection = (data.get("collectionCreate") or {}).get("collection") or {}
	if not collection.get("id"):
		frappe.throw(_("Shopify did not create the collection {0}, and gave no reason.").format(handle))
	return collection


def _publish(client: ShopifyClient, store: str, gid: str) -> bool:
	"""Put the collection on the Online Store. Asked again on every call, which Shopify takes
	as a no-op for one already there -- so a retry repairs a publish that failed before."""
	from shopify_integration.outbound.product import online_store_publication

	try:
		publication = online_store_publication(client, store)
		if not publication:
			frappe.logger("shopify_integration").warning(
				f"{store} has no Online Store publication; collection {gid} is left unpublished."
			)
			return False
		client.execute(
			load_query("publishable_publish"),
			{"id": gid, "input": [{"publicationId": publication}]},
			cost_hint=10,
		)
		return True
	except ShopifyError as exc:
		frappe.logger("shopify_integration").warning(
			f"Could not publish collection {gid} to the Online Store for {store}: {exc}. It exists, "
			"but customers cannot see it; calling create_manual_collection again retries."
		)
		return False


@frappe.whitelist()
def item_group_collections(store: str | None = None) -> dict:
	"""Every Item Group's effective Default Website Collections, for the website tool.

	Returns ``{"groups": {"<Item Group>": [{"gid", "title"}]}}``: a group's own rows after
	those of the groups above it, each collection once. Groups with none are left out, and
	nothing set up at all is ``{"groups": {}}``. The GST tax collections are never listed;
	without a store named, those of every enabled store are left out.

	Read only, so GET is allowed, for anyone who may read Item Groups.
	"""
	frappe.has_permission("Item Group", "read", throw=True)

	rows = frappe.get_all(
		"Shopify Item Collection",
		filters={"parenttype": "Item Group", "parentfield": "shopify_default_collections"},
		fields=["parent", "collection_gid", "collection_title", "idx"],
		order_by="idx asc",
	)
	if not rows:
		return {"groups": {}}

	stores = [store] if store else frappe.get_all("Shopify Store", filters={"enabled": 1}, pluck="name")
	reserved = {
		gid
		for name in stores
		if frappe.db.exists("Shopify Store", name)
		for gid in tax_collection_map(frappe.get_cached_doc("Shopify Store", name)).values()
		if gid
	}

	own: dict[str, list] = {}
	for row in rows:
		own.setdefault(row.parent, []).append(row)
	parents = {
		group.name: cstr(group.parent_item_group)
		for group in frappe.get_all("Item Group", fields=["name", "parent_item_group"])
	}

	groups: dict[str, list[dict]] = {}
	for group in parents:
		chain: list[str] = []
		current = group
		while current and current not in chain:
			chain.append(current)
			current = parents.get(current, "")
		effective, seen = [], set()
		for ancestor in reversed(chain):
			for row in own.get(ancestor, []):
				gid = cstr(row.collection_gid).strip()
				if not gid or gid in seen or gid in reserved:
					continue
				seen.add(gid)
				effective.append({"gid": gid, "title": cstr(row.collection_title)})
		if effective:
			groups[group] = effective
	return {"groups": groups}
