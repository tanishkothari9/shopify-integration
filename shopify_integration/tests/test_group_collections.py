"""An Item Group decides which website collections its products are in.

ERPNext decides, Shopify only shows. A product belongs in its own collections (Item's
table) plus its Item Group's Default Website Collections and those of every group above it.
That is worked out when the product is pushed and never written onto the Item, because the
website tool replaces the Item's table whole when it saves.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.exceptions import ShopifyUserError
from shopify_integration.outbound import content, website_collections
from shopify_integration.outbound.content import record_app_collections as REAL_RECORD
from shopify_integration.outbound.product import _collection_plan as REAL_COLLECTION_PLAN
from shopify_integration.tests.fake_shopify import FakeShop, ShopCase

TEAL = "gid://shopify/Collection/101"
SILK = "gid://shopify/Collection/102"
FESTIVE = "gid://shopify/Collection/103"
AUTOMATIC = "gid://shopify/Collection/104"
GST = "gid://shopify/Collection/105"


def _store_doc(reserved=()):
	return frappe._dict({"name": "Test Store A", "tax_collection_map": [], "_reserved": reserved})


class _CollectionShop(FakeShop):
	"""FakeShop, plus collections a product can join and leave."""

	def __init__(self):
		super().__init__()
		self.collections: dict[str, dict] = {
			TEAL: {"title": "Teal", "automatic": False, "products": set()},
			SILK: {"title": "Silk", "automatic": False, "products": set()},
			FESTIVE: {"title": "Festive", "automatic": False, "products": set()},
			AUTOMATIC: {"title": "Sarees", "automatic": True, "products": set()},
		}

	@staticmethod
	def _op(query):
		if "query productCollections" in query:
			return "productCollections"
		if "query CollectionsById" in query:
			return "collectionsById"
		return FakeShop._op(query)

	def _productCollections(self, v):
		nodes = [
			{"id": gid, "title": c["title"]}
			for gid, c in self.collections.items()
			if v["id"] in c["products"]
		]
		return {"product": {"id": v["id"], "collections": {"nodes": nodes}}}

	def _collectionsById(self, v):
		nodes = []
		for gid in v["ids"]:
			found = self.collections.get(gid)
			nodes.append(
				{
					"id": gid,
					"title": found["title"],
					"handle": gid,
					"ruleSet": {"appliedDisjunctively": False} if found["automatic"] else None,
				}
				if found
				else None
			)
		return {"nodes": nodes}

	def _productUpdate(self, v):
		spec = v["product"]
		for gid in (spec.get("collectionsToJoin") or []) + (spec.get("collectionsToLeave") or []):
			if gid not in self.collections:
				raise ShopifyUserError(f"productUpdate rejected the write: collection {gid} does not exist")
		for gid in spec.get("collectionsToJoin") or []:
			self.collections[gid]["products"].add(spec["id"])
		for gid in spec.get("collectionsToLeave") or []:
			self.collections[gid]["products"].discard(spec["id"])
		return super()._productUpdate(v)

	def members(self, product_gid):
		return sorted(gid for gid, c in self.collections.items() if product_gid in c["products"])


class GroupTree:
	"""ZZ parent (a group) > ZZ child (a leaf), with defaults set straight onto the rows."""

	def make_groups(self, case):
		from shopify_integration.catalogue.mapping import root_item_group

		def group(name, parent, is_group):
			if frappe.db.exists("Item Group", name):
				return name
			doc = frappe.new_doc("Item Group")
			doc.item_group_name = name
			doc.parent_item_group = parent
			doc.is_group = is_group
			doc.insert(ignore_permissions=True)
			case.addCleanup(frappe.db.commit)
			case.addCleanup(frappe.delete_doc, "Item Group", doc.name, force=True, ignore_permissions=True)
			return doc.name

		suffix = frappe.generate_hash(length=5)
		self.parent = group(f"ZZ Coll Parent {suffix}", root_item_group(), 1)
		self.child = group(f"ZZ Coll Child {suffix}", self.parent, 0)
		frappe.db.commit()

	def set_defaults(self, group, rows):
		doc = frappe.get_doc("Item Group", group)
		doc.set(
			"shopify_default_collections",
			[{"collection_gid": gid, "collection_title": title} for gid, title in rows],
		)
		with patch.object(frappe, "enqueue"):
			doc.save(ignore_permissions=True)
		frappe.db.commit()


def _ensure_field():
	from shopify_integration.install import ensure_custom_fields

	if not frappe.get_meta("Item Group").has_field("shopify_default_collections"):
		ensure_custom_fields()
		frappe.db.commit()
		frappe.clear_cache(doctype="Item Group")


class TestWhatAProductShouldBeIn(FrappeTestCase, GroupTree):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_field()

	def setUp(self):
		self.make_groups(self)
		self.known = {
			TEAL: {"title": "Teal", "automatic": False},
			SILK: {"title": "Silk", "automatic": False},
			FESTIVE: {"title": "Festive", "automatic": False},
			AUTOMATIC: {"title": "Sarees", "automatic": True},
		}

	def plan(self, item, previously=(), membership=None, reserved=()):
		with (
			patch.object(content, "app_collections", return_value=list(previously)),
			patch(
				"shopify_integration.outbound.collections.tax_collection_map",
				return_value={f"GST {n}": gid for n, gid in enumerate(reserved)},
			),
		):
			return content.collection_plan(
				_store_doc(),
				item,
				"LINK-ZZ",
				lambda gids: {gid: self.known[gid] for gid in gids if gid in self.known},
				membership=membership,
			)

	def item(self, own=(), group=None):
		return frappe._dict(
			{
				"name": "ZZ-ITEM",
				"item_group": group or self.child,
				"shopify_collections": [
					frappe._dict({"collection_gid": gid, "collection_title": ""}) for gid in own
				],
			}
		)

	def test_own_rows_plus_the_group_and_every_group_above_it(self):
		self.set_defaults(self.parent, [(FESTIVE, "Festive")])
		self.set_defaults(self.child, [(SILK, "Silk")])
		plan = self.plan(self.item(own=[TEAL]))
		self.assertEqual(plan["join"], [TEAL, FESTIVE, SILK])
		self.assertEqual(plan["problems"], [])

	def test_a_collection_named_twice_is_joined_once(self):
		self.set_defaults(self.child, [(TEAL, "Teal")])
		self.assertEqual(self.plan(self.item(own=[TEAL]))["join"], [TEAL])

	def test_a_gst_collection_in_a_group_is_refused_by_name(self):
		self.set_defaults(self.child, [(GST, "GST 5%")])
		plan = self.plan(self.item(), reserved=[GST])
		self.assertEqual(plan["join"], [])
		self.assertIn(f"Item Group {self.child}", plan["problems"][0])
		self.assertIn("GST", plan["problems"][0])

	def test_an_automatic_collection_is_refused_with_a_reason(self):
		self.set_defaults(self.child, [(AUTOMATIC, "Sarees")])
		plan = self.plan(self.item())
		self.assertEqual(plan["join"], [])
		self.assertIn("automatic", plan["problems"][0])

	def test_only_the_apps_own_additions_are_removed(self):
		"""SILK was added by hand in the Shopify admin; TEAL by this app, and is no longer wanted."""
		plan = self.plan(self.item(), previously=[TEAL], membership=lambda: {TEAL, SILK})
		self.assertEqual(plan["leave"], [TEAL])

	def test_a_deleted_collection_is_not_left_and_is_forgotten(self):
		"""Asking Shopify to leave a collection that no longer exists failed the whole update."""
		gone = "gid://shopify/Collection/999"
		plan = self.plan(self.item(), previously=[gone, TEAL], membership=lambda: {TEAL})
		self.assertEqual(plan["leave"], [TEAL])
		self.assertNotIn(gone, plan["owned"])

	def test_one_someone_took_it_out_of_is_joined_again(self):
		self.set_defaults(self.child, [(SILK, "Silk")])
		plan = self.plan(self.item(), previously=[SILK], membership=lambda: set())
		self.assertEqual(plan["join"], [SILK])

	def test_without_the_field_on_the_site_there_are_simply_no_defaults(self):
		"""New code can run for a few minutes before the migrate that adds the field."""
		self.assertEqual(content.group_default_collections("No Such Group ZZ"), [])


class TestClearingTags(FrappeTestCase):
	def test_an_empty_tag_list_goes_on_update_but_not_on_create(self):
		store_doc = frappe._dict({"sync_website_content": 1})
		item = frappe._dict({"name": "ZZ", "item_name": "ZZ", "shopify_tags": ""})
		with patch.object(content, "validate_content"):
			self.assertEqual(content.website_payload(store_doc, item, creating=False)["tags"], [])
			self.assertNotIn("tags", content.website_payload(store_doc, item, creating=True))


class GroupPushCase(ShopCase, GroupTree):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_field()

	def setUp(self):
		super().setUp()
		self.shop = _CollectionShop()
		from shopify_integration.api.client import ShopifyClient

		for patcher in (
			patch.object(ShopifyClient, "for_store", return_value=self.shop),
			patch.object(self.product_module, "_collection_plan", REAL_COLLECTION_PLAN),
			patch.object(self.product_module, "record_app_collections", REAL_RECORD),
		):
			patcher.start()
			self.addCleanup(patcher.stop)
		self.make_groups(self)

	def published(self, item_group=None):
		item = self.plain()
		if item_group:
			frappe.db.set_value("Item", item, "item_group", item_group)
			frappe.db.commit()
		self.drain(item)
		return item, self.shop.only_product()["id"]


class TestTheGroupDecides(GroupPushCase):
	def test_a_published_product_joins_its_groups_collections_without_touching_the_item(self):
		self.set_defaults(self.parent, [(FESTIVE, "Festive")])
		item, gid = self.published(self.child)

		self.assertEqual(self.shop.members(gid), [FESTIVE])
		self.assertEqual(
			frappe.get_doc("Item", item).get("shopify_collections"), [], "defaults were copied onto the Item"
		)

	def test_changing_a_groups_defaults_queues_its_published_products(self):
		item, gid = self.published(self.child)
		doc = frappe.get_doc("Item Group", self.parent)
		doc.set("shopify_default_collections", [{"collection_gid": SILK, "collection_title": "Silk"}])
		with patch.object(frappe, "enqueue") as enqueue:
			doc.save(ignore_permissions=True)
		job = next(c for c in enqueue.call_args_list if "website_collections" in str(c.args[0]))
		self.assertEqual(job.kwargs["item_group"], self.parent)

		website_collections.recheck_group(self.parent)
		rows = frappe.get_all(
			"Shopify Sync Queue",
			filters={
				"store": self.store,
				"dedupe_key": f"website-collections:{self.store}:{item}",
				"state": "Pending",
			},
			fields=["name", "ref_docname", "dedupe_key", "payload"],
		)
		self.assertEqual(len(rows), 1)

		before = len(self.shop.calls)
		frappe.db.delete("Shopify Sync Queue", {"name": rows[0].name})
		self.product_module.push_products(self.store, [dict(rows[0])])

		self.assertEqual(self.shop.members(gid), [SILK])
		updates = [v["product"] for op, v in self.shop.calls[before:] if op == "productUpdate"]
		self.assertEqual(len(updates), 1)
		self.assertEqual(
			set(updates[0]), {"id", "collectionsToJoin"}, "a collections check sent the whole product"
		)

	def test_saving_a_group_without_touching_its_defaults_queues_nothing(self):
		self.set_defaults(self.child, [(SILK, "Silk")])
		doc = frappe.get_doc("Item Group", self.child)
		doc.description = "edited"
		with patch.object(frappe, "enqueue") as enqueue:
			doc.save(ignore_permissions=True)
		self.assertFalse([c for c in enqueue.call_args_list if "website_collections" in str(c.args[0])])


class TestTheNightPutsItBack(GroupPushCase):
	def test_a_product_taken_out_by_hand_is_queued_and_put_back(self):
		self.set_defaults(self.child, [(SILK, "Silk")])
		item, gid = self.published(self.child)
		self.shop.collections[SILK]["products"].discard(gid)

		result = website_collections.reconcile_website_collections(
			frappe.get_cached_doc("Shopify Store", self.store)
		)
		self.assertGreaterEqual(result["queued"], 1)
		rows = frappe.get_all(
			"Shopify Sync Queue",
			filters={
				"store": self.store,
				"dedupe_key": f"website-collections:{self.store}:{item}",
				"state": "Pending",
			},
			fields=["name", "ref_docname", "dedupe_key", "payload"],
		)
		frappe.db.delete("Shopify Sync Queue", {"name": rows[0].name})
		self.product_module.push_products(self.store, [dict(rows[0])])
		self.assertEqual(self.shop.members(gid), [SILK])

	def test_a_product_with_no_collections_anywhere_is_not_queued(self):
		item, _ = self.published(self.child)
		website_collections.reconcile_website_collections(frappe.get_cached_doc("Shopify Store", self.store))
		self.assertFalse(
			frappe.db.exists("Shopify Sync Queue", {"dedupe_key": f"website-collections:{self.store}:{item}"})
		)


class TestTheReadMethod(FrappeTestCase, GroupTree):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_field()

	def setUp(self):
		self.make_groups(self)

	def test_effective_defaults_parents_included_gst_left_out(self):
		from shopify_integration.outbound.manual_collections import item_group_collections

		self.set_defaults(self.parent, [(FESTIVE, "Festive"), (GST, "GST 5%")])
		self.set_defaults(self.child, [(SILK, "Silk"), (FESTIVE, "Festive")])
		from shopify_integration.tests.test_integration import a_test_store

		with patch(
			"shopify_integration.outbound.manual_collections.tax_collection_map", return_value={"5%": GST}
		):
			groups = item_group_collections(store=a_test_store())["groups"]

		self.assertEqual(groups[self.parent], [{"gid": FESTIVE, "title": "Festive"}])
		self.assertEqual(
			groups[self.child], [{"gid": FESTIVE, "title": "Festive"}, {"gid": SILK, "title": "Silk"}]
		)

	def test_nothing_set_up_is_an_empty_answer(self):
		from shopify_integration.outbound import manual_collections

		real_get_all = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			return [] if doctype == "Shopify Item Collection" else real_get_all(doctype, *args, **kwargs)

		with patch.object(manual_collections.frappe, "get_all", side_effect=get_all):
			self.assertEqual(manual_collections.item_group_collections(), {"groups": {}})

	def test_a_user_who_cannot_read_item_groups_is_refused(self):
		from shopify_integration.outbound.manual_collections import item_group_collections

		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			item_group_collections()
