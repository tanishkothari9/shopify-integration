"""Outbound product sync: what ERPNext is allowed to overwrite in Shopify.

The point of this file is one bug. `push_products` sent the ERPNext item_name and
description on every save, so editing an item's *weight* in ERPNext replaced the storefront
title a customer reads and wiped the marketing HTML under it:

    "Banarasi Silk Saree, Festive Edition"  ->  "The Inventory Not Tracked Snowboard"

Nothing failed and nothing was logged. The merchant would find out from the shop.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.outbound import media as media_module
from shopify_integration.outbound import product as product_module
from shopify_integration.tests.test_handlers import FakeClient
from shopify_integration.tests.test_integration import SECRET_A, fixture_item, make_store

PRODUCT_GID = "gid://shopify/Product/9001"


class ProductPushTestCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.store = make_store("Test Store A", "test-a.myshopify.com", SECRET_A)

		cls.item_code = fixture_item(
			"_Test Shopify Copy Item",
			cls.addClassCleanup,
			item_name="Plain ERPNext Name",
			description="Plain ERPNext description",
			is_stock_item=1,
		)

		if not frappe.db.exists("Shopify Item Link", {"store": cls.store, "item_code": cls.item_code}):
			link = frappe.new_doc("Shopify Item Link")
			link.store = cls.store
			link.item_code = cls.item_code
			link.product_gid = PRODUCT_GID
			link.variant_gid = "gid://shopify/ProductVariant/9001"
			link.insert(ignore_permissions=True)
			cls.addClassCleanup(frappe.db.commit)
			cls.addClassCleanup(
				frappe.delete_doc, "Shopify Item Link", link.name, force=True, ignore_permissions=True
			)
		frappe.db.commit()

	def _push(self) -> dict:
		"""Run one product row and return the `product` payload that reached Shopify.

		The update call is picked out by name rather than assumed to be the only one: a first
		push also puts the product on the Online Store, and this is about what the *update*
		sends, not how many calls surround it.
		"""
		client = FakeClient(
			{
				"productUpdate": {"productUpdate": {"product": {"id": PRODUCT_GID}}},
				"publications": {"publications": {"nodes": []}},
				"publishablePublish": {"publishablePublish": {"userErrors": []}},
			}
		)
		with patch.object(product_module.ShopifyClient, "for_store", return_value=client):
			product_module.push_products(self.store, [{"ref_docname": self.item_code}])

		updates = [c for c in client.calls if "productUpdate" in c["query"]]
		self.assertEqual(len(updates), 1, "exactly one product update per push")
		return updates[0]["variables"]["product"]

	def _set_titles(self, on: int):
		frappe.db.set_value("Shopify Store", self.store, "sync_website_content", on)
		frappe.db.commit()
		frappe.clear_document_cache("Shopify Store", self.store)


class TestStorefrontCopyIsLeftAlone(ProductPushTestCase):
	"""ERPNext is the master now, and a store can still hand the copy back to Shopify."""

	def tearDown(self):
		self._set_titles(1)

	def test_a_store_that_switches_it_off_keeps_its_shopify_copy(self):
		"""Not the default any more, but still a choice a merchant can make."""
		self._set_titles(0)
		payload = self._push()

		self.assertNotIn("title", payload)
		self.assertNotIn("descriptionHtml", payload)

	def test_it_still_tells_shopify_whether_the_item_is_sellable(self):
		"""Leaving the copy alone must not cost us the one field ERPNext does own."""
		self._set_titles(0)
		# Priced, because ACTIVE is only ever sent for a product with a price: one without
		# went live at 0.00 (see test_unpriced_stays_draft).
		with patch.object(product_module, "_selling_price", return_value=550):
			self.assertEqual(self._push()["status"], "ACTIVE")

		frappe.db.set_value("Item", self.item_code, "disabled", 1)
		frappe.db.commit()
		try:
			self.assertEqual(self._push()["status"], "ARCHIVED")
		finally:
			frappe.db.set_value("Item", self.item_code, "disabled", 0)
			frappe.db.commit()

	def test_erpnext_owns_the_copy(self):
		"""With nothing written in the Website section, the Item's own name and text go."""
		self._set_titles(1)
		payload = self._push()

		self.assertEqual(payload["title"], "Plain ERPNext Name")
		self.assertEqual(payload["descriptionHtml"], "Plain ERPNext description")

	def test_it_is_on_by_default(self):
		"""ERPNext is the master for website content, as it is for price, stock and images."""
		field = frappe.get_meta("Shopify Store").get_field("sync_website_content")
		self.assertEqual(field.default, "1")


class TestItemImageReachesShopify(FrappeTestCase):
	"""Shopify fetches the image itself, so the URL has to be one it can actually reach.

	Three ways that fails quietly, and each would store something wrong as the product photo:
	a private file (Frappe serves those only to a session, so Shopify would save the login
	page), a localhost site (nothing to fetch), and no image at all.
	"""

	def _item(self, image):
		return frappe._dict(
			{"name": "_Test Img", "image": image, "get": lambda k, d=None: image if k == "image" else d}
		)

	def test_an_absolute_url_is_passed_through(self):
		url = "https://cdn.example.com/saree.png"
		self.assertEqual(product_module.item_image_url(self._item(url)), url)

	def test_no_image_is_none(self):
		self.assertIsNone(product_module.item_image_url(self._item("")))
		self.assertIsNone(product_module.item_image_url(self._item(None)))

	def test_a_site_path_becomes_absolute(self):
		with patch.object(media_module, "get_url", return_value="https://shop.example.com"):
			self.assertEqual(
				product_module.item_image_url(self._item("/files/saree.png")),
				"https://shop.example.com/files/saree.png",
			)

	def test_spaces_and_commas_in_the_filename_are_encoded(self):
		"""Real uploads are called things like 'ChatGPT Image Aug 24, 2026, 07_38_56 PM.png'."""
		with patch.object(media_module, "get_url", return_value="https://shop.example.com"):
			url = product_module.item_image_url(self._item("/files/A B, C.png"))
		self.assertNotIn(" ", url)
		self.assertTrue(url.startswith("https://shop.example.com/files/"))

	def test_a_localhost_site_sends_nothing(self):
		"""Shopify cannot fetch from a developer's laptop, and a broken image is worse than none."""
		for base in ("http://localhost:8000", "http://127.0.0.1:8080", "http://mysite.localhost"):
			with patch.object(media_module, "get_url", return_value=base):
				self.assertIsNone(
					product_module.item_image_url(self._item("/files/saree.png")),
					f"{base} was treated as publicly reachable",
				)

	def test_a_private_file_sends_nothing(self):
		"""Frappe serves private files only to a logged-in session; Shopify has none."""
		with (
			patch.object(media_module, "get_url", return_value="https://shop.example.com"),
			patch.object(frappe.db, "exists", return_value=True),
		):
			self.assertIsNone(product_module.item_image_url(self._item("/private/files/x.png")))
