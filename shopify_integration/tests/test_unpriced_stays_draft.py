"""A product with no price must never go live, however it reaches Shopify.

Creating one makes it DRAFT, which is right. But publishing also queues a follow-up pass for
the collections, metafields and image alt text, and that pass sent ACTIVE and published the
product to the Online Store. So an unpriced design was on the storefront at 0.00 a few
seconds after it was ticked.
"""

from __future__ import annotations

import random
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.outbound import product as product_module
from shopify_integration.sync import engine
from shopify_integration.tests.test_integration import a_test_store, fixture_item, publish_only_to


class _Shopify:
	"""Answers the calls one publish makes, and records the ones that decide visibility."""

	def __init__(self, sku: str):
		number = random.randint(10**8, 10**9)
		self.product = f"gid://shopify/Product/{number}"
		self.variant = f"gid://shopify/ProductVariant/{number}"
		self.inventory_item = f"gid://shopify/InventoryItem/{number}"
		self.sku = sku
		self.status = None
		self.sent: list[tuple] = []

	def execute(self, query, variables, cost_hint=0):
		if "productCreate(" in query:
			self.status = variables["product"]["status"]
			self.sent.append(("create", self.status))
			return {
				"productCreate": {
					"product": {"id": self.product, "variants": {"nodes": [{"id": self.variant}]}}
				}
			}
		if "productUpdate(" in query:
			status = variables["product"].get("status")
			self.sent.append(("update", status))
			self.status = status or self.status
			return {"productUpdate": {"product": {"id": self.product}, "userErrors": []}}
		if "publishablePublish(" in query:
			self.sent.append(("publish", variables["id"]))
			return {"publishablePublish": {"publishable": {"id": variables["id"]}, "userErrors": []}}
		if "query publications" in query:
			return {
				"publications": {
					"nodes": [
						{
							"id": "gid://shopify/Publication/1",
							"catalog": {
								"title": "Online Store",
								"apps": {"nodes": [{"handle": "online_store"}]},
							},
						}
					]
				}
			}
		if "query productStatus" in query:
			return {"product": {"id": self.product, "status": self.status}}
		if "query product(" in query:
			variant = {"id": self.variant, "sku": self.sku, "inventoryItem": {"id": self.inventory_item}}
			return {
				"product": {
					"id": self.product,
					"status": self.status,
					"variants": {"edges": [{"node": variant}]},
				}
			}
		return {}


class TestAProductWithNoPriceStaysOffTheShop(FrappeTestCase):
	def setUp(self):
		self.store = a_test_store()
		before = frappe.db.get_value(
			"Shopify Store",
			self.store,
			["publish_new_items", "sync_items", "sync_website_content"],
			as_dict=True,
		)
		frappe.db.set_value(
			"Shopify Store",
			self.store,
			{"publish_new_items": 1, "sync_items": 1, "sync_website_content": 1},
		)
		frappe.db.commit()
		frappe.clear_document_cache("Shopify Store", self.store)
		# Cleanups run last-registered-first: put the settings back, commit, then forget the cache.
		self.addCleanup(frappe.clear_document_cache, "Shopify Store", self.store)
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.set_value, "Shopify Store", self.store, dict(before))

		publish_only_to(self, self.store)
		self._forget_publication()
		self.addCleanup(self._forget_publication)

		self.price = None
		no_collections = {"join": [], "leave": [], "owned": [], "problems": []}
		for patcher in (
			patch.object(engine, "schedule_drain"),
			patch.object(product_module, "enqueue_media"),
			patch("shopify_integration.outbound.collections.enqueue_for_item"),
			patch.object(product_module, "_selling_price", side_effect=lambda code, store_doc: self.price),
			patch.object(product_module, "_push_metafields", return_value=[]),
			patch.object(product_module, "_collection_plan", return_value=no_collections),
			patch.object(product_module, "record_app_collections"),
		):
			patcher.start()
			self.addCleanup(patcher.stop)

	@staticmethod
	def _forget_publication():
		if hasattr(frappe.local, "shopify_online_store_publication"):
			delattr(frappe.local, "shopify_online_store_publication")

	def _item(self) -> str:
		code = f"ZZ-UNPRICED-{frappe.generate_hash(length=6)}"
		name = fixture_item(code, self.addCleanup, is_stock_item=1, publish_to_shopify=1)
		self.addCleanup(self._forget, name)
		return name

	def _forget(self, item: str) -> None:
		frappe.db.delete("Shopify Item Link", {"store": self.store, "item_code": item})
		frappe.db.delete("Shopify Sync Queue", {"store": self.store, "ref_docname": item})

	def _drain(self, shop: _Shopify, item: str) -> None:
		"""Run the item's product rows the way the queue would, follow-up passes included."""
		for _ in range(4):
			rows = frappe.get_all(
				"Shopify Sync Queue",
				filters={
					"store": self.store,
					"operation": "product",
					"ref_docname": item,
					"state": "Pending",
				},
				fields=["name", "ref_docname", "dedupe_key"],
			)
			if not rows:
				return
			frappe.db.delete("Shopify Sync Queue", {"name": ("in", [row.name for row in rows])})
			with patch.object(product_module.ShopifyClient, "for_store", return_value=shop):
				product_module.push_products(self.store, [dict(row) for row in rows])
		self.fail("the item kept queueing product passes")

	def _published(self, shop: _Shopify) -> list:
		return [entry for entry in shop.sent if entry[0] == "publish"]

	def test_an_unpriced_item_is_created_as_a_draft_and_stays_one(self):
		item = self._item()
		shop = _Shopify(item)
		self._drain(shop, item)

		self.assertEqual(shop.sent[0], ("create", "DRAFT"))
		self.assertIn(("update", None), shop.sent, "the follow-up pass ran, and left the status alone")
		self.assertNotIn(("update", "ACTIVE"), shop.sent, "an unpriced product was sent ACTIVE")
		self.assertEqual(self._published(shop), [], "an unpriced product was put on the Online Store")
		self.assertEqual(shop.status, "DRAFT")

	def test_a_priced_item_still_goes_live_once(self):
		self.price = 550
		item = self._item()
		shop = _Shopify(item)
		self._drain(shop, item)

		self.assertEqual(shop.sent[0], ("create", "ACTIVE"))
		self.assertIn(("update", "ACTIVE"), shop.sent)
		self.assertEqual(len(self._published(shop)), 1, "published once, at creation")

	def test_pricing_it_later_takes_it_live_on_the_next_save(self):
		item = self._item()
		shop = _Shopify(item)
		self._drain(shop, item)
		self.assertEqual(self._published(shop), [])

		self.price = 550
		frappe.get_doc("Item", item).save(ignore_permissions=True)
		self._drain(shop, item)

		self.assertEqual(shop.sent[-2:], [("update", "ACTIVE"), ("publish", shop.product)])
		self.assertEqual(shop.status, "ACTIVE")

	def test_a_disabled_item_is_archived_priced_or_not(self):
		item = self._item()
		shop = _Shopify(item)
		self._drain(shop, item)

		doc = frappe.get_doc("Item", item)
		doc.disabled = 1
		doc.save(ignore_permissions=True)
		self._drain(shop, item)

		self.assertEqual(shop.sent[-1], ("update", "ARCHIVED"))
