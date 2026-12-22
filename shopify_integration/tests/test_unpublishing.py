"""Un-ticking Publish to Shopify takes a product off the website.

It used to do nothing: a template returned before reaching the queue, and a plain item was
sent ACTIVE again. Off the website means DRAFT -- hidden from customers, never deleted -- so
ticking the box again brings back the same product with its links, and nothing that syncs
afterwards (a variant save, a price) may make it visible behind the merchant's back.
"""

from __future__ import annotations

import frappe

from shopify_integration.tests.fake_shopify import ShopCase


class TestUntickingHidesTheProduct(ShopCase):
	def test_a_plain_item_goes_to_draft_and_keeps_its_link(self):
		item = self.plain()
		self.drain(item)
		product = self.shop.only_product()
		self.assertEqual(product["status"], "ACTIVE")
		gid = product["id"]

		self.save(item, publish_to_shopify=0)
		self.drain(item)

		self.assertEqual(self.shop.products[gid]["status"], "DRAFT")
		self.assertEqual(
			self.link(item).product_gid, gid, "the link has to survive, or re-ticking duplicates"
		)

	def test_a_template_reaches_the_queue_and_goes_to_draft(self):
		template, _ = self.template([{"Colour": "ZZ Teal"}, {"Colour": "ZZ Plum"}])
		self.drain(template)
		product = self.shop.only_product()
		self.assertEqual(product["status"], "ACTIVE")

		self.save(template, publish_to_shopify=0)
		self.assertTrue(self.pending(template), "un-ticking a template used to queue nothing at all")
		self.drain(template)

		self.assertEqual(product["status"], "DRAFT")

	def test_ticking_it_again_brings_back_the_same_product(self):
		item = self.plain()
		self.drain(item)
		gid = self.shop.only_product()["id"]

		self.save(item, publish_to_shopify=0)
		self.drain(item)
		self.save(item, publish_to_shopify=1)
		self.drain(item)

		self.assertEqual(self.shop.only_product()["status"], "ACTIVE")
		self.assertEqual(self.shop.count("productCreate"), 1, "re-ticking made a second product")
		self.assertEqual(self.shop.products[gid]["status"], "ACTIVE")


class TestNothingPutsItBack(ShopCase):
	def test_saving_a_variant_keeps_the_design_hidden(self):
		template, variants = self.template([{"Colour": "ZZ Teal"}, {"Colour": "ZZ Plum"}])
		self.drain(template)
		self.save(template, publish_to_shopify=0)
		self.drain(template)

		self.save(variants[0], description="a new note")
		self.drain(variants[0], template)

		product = self.shop.only_product()
		self.assertEqual(product["status"], "DRAFT")
		updates = [v["product"].get("status") for op, v in self.shop.calls if op == "productUpdate"]
		self.assertNotIn("ACTIVE", updates[updates.index("DRAFT") :], "something sent it ACTIVE again")

	def test_a_price_push_does_not_touch_the_status(self):
		from shopify_integration.outbound.price import push_prices

		item = self.plain()
		self.drain(item)
		self.save(item, publish_to_shopify=0)
		self.drain(item)

		before = len(self.shop.calls)
		push_prices(
			self.store, [{"name": "zz", "ref_docname": item, "dedupe_key": f"price:{self.store}:{item}"}]
		)

		self.assertEqual(self.shop.only_product()["status"], "DRAFT")
		self.assertNotIn("productUpdate", [op for op, _ in self.shop.calls[before:]])


class TestWhatUntickingLeavesAlone(ShopCase):
	def test_an_item_never_sent_stays_a_no_op(self):
		item = self.plain(publish=0)
		self.save(item, description="edited")
		self.assertEqual(self.pending(item), [])
		self.assertEqual(self.shop.calls, [])

	def test_an_item_unticked_before_its_first_send_is_never_created(self):
		item = self.plain()
		self.assertTrue(self.pending(item))
		self.save(item, publish_to_shopify=0)
		self.drain(item)
		self.assertEqual(self.shop.count("productCreate"), 0)

	def test_a_product_imported_from_shopify_is_not_hidden(self):
		"""It was never ticked, so its empty box is not a request to take it down."""
		item = self.plain(publish=0)
		created = self.shop._productCreate({"product": {"title": "Imported", "status": "ACTIVE"}})
		gid = created["productCreate"]["product"]["id"]
		variant = self.shop.products[gid]["variants"][0]
		variant["sku"] = item

		link = frappe.new_doc("Shopify Item Link")
		link.store = self.store
		link.item_code = item
		link.product_gid = gid
		link.variant_gid = variant["id"]
		link.sku = item
		link.origin = "Shopify"
		link.insert(ignore_permissions=True)
		frappe.db.commit()

		self.save(item, description="edited in ERPNext")
		self.drain(item)

		self.assertEqual(self.shop.products[gid]["status"], "ACTIVE")
		self.assertEqual(self.shop.count("productVariantsBulkUpdate"), 0, "its SKU is the merchant's")
