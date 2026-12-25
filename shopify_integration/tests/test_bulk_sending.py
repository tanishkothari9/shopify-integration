"""A few hundred products can be sent at once, and no retry ever makes a second product.

Three faults, each of which used to leave a duplicate:

* the "short" queue kills a job at 300 seconds, and a drain took up to 50 products at once;
* a plain item's link was written only after three more calls, so a job killed in between
  left a product nobody knew about, and the retry made another;
* the client retried `productCreate` on a lost answer, after Shopify had already made it.

Now a drain stops starting rows after its budget, the link is committed the moment Shopify
makes the product, every product carries its item code in a unique metafield that is
looked up before creating, and the create itself is tried once.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe

from shopify_integration.exceptions import Deferred, PartialFailure, ShopifyGraphQLError
from shopify_integration.sync import engine
from shopify_integration.tests.fake_shopify import SIZE_ATTRIBUTE, Killed, ShopCase


class TestAKilledJobIsFinishedNotRepeated(ShopCase):
	def _run_and_die(self, item):
		with self.assertRaises(Killed):
			self.drain(item)
		# Whatever the dead worker had not committed is gone with it.
		frappe.db.rollback()

	def test_killed_after_shopify_made_the_product_before_anything_was_linked(self):
		item = self.plain()
		self.shop.die_after["productCreate"] = 1
		self._run_and_die(item)
		self.assertIsNone(self.link(item), "nothing knew about the product -- the old duplicate")

		self.requeue(item)
		self.drain(item)

		self.assertEqual(self.shop.count("productCreate"), 1, "the retry made a second product")
		product = self.shop.only_product()
		self.assertEqual(product["variants"][0]["sku"], item)
		self.assertEqual(self.link(item).product_gid, product["id"])

	def test_killed_after_the_sku_was_sent_but_before_the_variant_was_linked(self):
		item = self.plain()
		self.shop.die_after["productVariantsBulkUpdate"] = 1
		self._run_and_die(item)
		self.assertTrue(self.link(item).product_gid, "the link has to be committed straight away")

		self.requeue(item)
		self.drain(item)

		self.assertEqual(self.shop.count("productCreate"), 1)
		self.assertEqual(self.link(item).sku, item, "the variant was never linked")

	def test_a_template_killed_before_its_variants_gets_them_once(self):
		template, variants = self.template([{"Colour": "ZZ Teal"}, {"Colour": "ZZ Plum"}])
		self.shop.die_after["productCreate"] = 1
		self._run_and_die(template)

		self.requeue(template)
		self.drain(template)

		product = self.shop.only_product()
		self.assertEqual(self.shop.count("productCreate"), 1)
		self.assertEqual(sorted(v["sku"] for v in product["variants"]), sorted(variants))
		self.assertTrue(
			all(v["selectedOptions"] for v in product["variants"]), "a placeholder was left behind"
		)
		for variant in variants:
			self.assertTrue(self.link(variant).variant_gid)

	def test_a_template_killed_after_its_variants_links_them_instead_of_making_them_again(self):
		template, variants = self.template([{"Colour": "ZZ Teal"}, {"Colour": "ZZ Plum"}])
		self.shop.die_after["productVariantsBulkCreate"] = 1
		self._run_and_die(template)

		self.requeue(template)
		self.drain(template)

		self.assertEqual(self.shop.count("productVariantsBulkCreate"), 1, "the variants were made twice")
		self.assertEqual(len(self.shop.only_product()["variants"]), 2)
		for variant in variants:
			self.assertTrue(self.link(variant).variant_gid)

	def test_a_template_is_finished_by_any_later_save(self):
		"""Not only by its own row: a variant saved later finds the design incomplete too."""
		template, variants = self.template([{"Colour": "ZZ Teal"}, {"Colour": "ZZ Plum"}])
		self.shop.die_after["productVariantsBulkCreate"] = 1
		self._run_and_die(template)

		self.save(variants[1], description="edited")
		self.drain(variants[1], template)

		self.assertEqual(self.shop.count("productVariantsBulkCreate"), 1)
		for variant in variants:
			self.assertTrue(self.link(variant).variant_gid)


class TestALostAnswerIsNotTakenAsNo(ShopCase):
	def test_shopify_made_it_but_the_answer_was_lost(self):
		item = self.plain()
		self.shop.lose_reply_of.add("productCreate")
		self.drain(item)

		self.assertEqual(self.shop.count("productCreate"), 1, "the client tried the create again")
		self.assertEqual(len(self.shop.products), 1)
		self.assertEqual(self.link(item).product_gid, self.shop.only_product()["id"])
		self.assertEqual(self.link(item).sku, item)

	def test_the_create_is_tried_once_and_the_client_is_left_as_it_was(self):
		from shopify_integration.outbound.product import _single_attempt

		class Client:
			max_attempts = 5

		client = Client()
		with _single_attempt(client):
			self.assertEqual(client.max_attempts, 1)
		self.assertEqual(client.max_attempts, 5)

	def test_a_product_shopify_holds_for_the_item_is_adopted(self):
		"""Made by a run that died before its link was written."""
		item = self.plain()
		self.shop.define()
		self.shop._productCreate(
			{
				"product": {
					"title": "made by a run that died",
					"status": "ACTIVE",
					"metafields": [{"namespace": "erpnext", "key": "item_code", "value": item}],
				}
			}
		)
		self.drain(item)

		self.assertEqual(self.shop.count("productCreate"), 0)
		self.assertEqual(len(self.shop.products), 1)
		self.assertEqual(self.link(item).sku, item)


class TestTheItemCodeField(ShopCase):
	def test_it_is_set_up_once_as_an_id_field(self):
		first, second = self.plain(), self.plain()
		self.drain(first)
		self.drain(second)

		self.assertEqual(self.shop.definition["type"], "id")
		self.assertEqual(self.shop.count("metafieldDefinitionCreate"), 1)
		codes = sorted(p["item_code"] for p in self.shop.products.values())
		self.assertEqual(codes, sorted([first, second]))
		sent = [m for op, v in self.shop.calls if op == "productCreate" for m in v["product"]["metafields"]]
		self.assertEqual({m["type"] for m in sent}, {"id"})

	def test_the_text_field_the_last_version_made_is_replaced(self):
		"""What 8e33b31 left on the live store: a unique single-line text field, on no
		product. Shopify refuses to look a product up by it."""
		self.shop.define("single_line_text_field")
		wrong = self.shop.definition["id"]
		item = self.plain()
		self.drain(item)

		deleted = [v["id"] for op, v in self.shop.calls if op == "metafieldDefinitionDelete"]
		self.assertEqual(deleted, [wrong])
		self.assertEqual(self.shop.definition["type"], "id")
		self.assertEqual(self.shop.only_product()["item_code"], item)

	def test_a_text_field_products_already_carry_is_left_alone(self):
		started = frappe.utils.now_datetime()
		self.shop.define("single_line_text_field")
		self.shop._productCreate(
			{
				"product": {
					"title": "carries a value",
					"status": "ACTIVE",
					"metafields": [{"namespace": "erpnext", "key": "item_code", "value": "ZZ-ELSEWHERE"}],
				}
			}
		)
		item = self.plain()
		self.drain(item)

		self.assertEqual(self.shop.count("metafieldDefinitionDelete"), 0)
		self.assertEqual(self.shop.definition["type"], "single_line_text_field")
		self.assertEqual(self.shop.count("productByIdentifier"), 0)
		self.assertEqual(len(self.shop.products), 2)
		self.assertEqual(self.link(item).sku, item)
		self.assertTrue(
			frappe.db.exists(
				"Error Log",
				{
					"method": f"Shopify duplicate check unavailable on {self.store}",
					"error": ["like", "%1 product(s) already carry it%"],
					"creation": [">=", started],
				},
			)
		)

	def test_a_delete_refused_for_want_of_a_scope_still_publishes(self):
		"""A missing scope is a top-level error, not a userError."""
		self.shop.define("single_line_text_field")

		def no_scope(v):
			raise ShopifyGraphQLError("Access denied for metafieldDefinitionDelete field.")

		self.shop._metafieldDefinitionDelete = no_scope
		item = self.plain()
		self.drain(item)

		self.assertEqual(self.shop.count("metafieldDefinitionDelete"), 1)
		self.assertEqual(self.shop.definition["type"], "single_line_text_field")
		self.assertEqual(self.shop.count("productByIdentifier"), 0)
		self.assertIsNone(self.shop.only_product()["item_code"])
		self.assertEqual(self.link(item).sku, item)

	def test_a_create_refused_for_want_of_a_scope_still_publishes(self):
		def no_scope(v):
			raise ShopifyGraphQLError("Access denied for metafieldDefinitionCreate field.")

		self.shop._metafieldDefinitionCreate = no_scope
		item = self.plain()
		self.drain(item)

		self.assertIsNone(self.shop.definition)
		self.assertIsNone(self.shop.only_product()["item_code"])
		self.assertEqual(self.link(item).sku, item)

	def test_a_yes_remembered_by_the_last_version_is_not_trusted(self):
		self.shop.define("single_line_text_field")
		frappe.cache().set_value(f"shopify_item_code_identifier:{self.store}", "yes", expires_in_sec=86400)
		item = self.plain()
		self.drain(item)

		self.assertEqual(self.shop.definition["type"], "id")
		self.assertEqual(self.shop.only_product()["item_code"], item)

	def test_a_refused_lookup_forgets_the_remembered_yes(self):
		"""The definition changed in Shopify after the app said yes: the next try checks again."""
		self.drain(self.plain())
		key = self.product_module._item_code_cache_key(self.store)
		self.assertEqual(frappe.cache().get_value(key, expires=True), "yes")
		self.shop.definition["type"] = "single_line_text_field"

		with self.assertRaises(PartialFailure):
			self.drain(self.plain())
		self.assertIsNone(frappe.cache().get_value(key, expires=True))

	def test_a_store_that_refuses_it_still_publishes(self):
		self.shop._metafieldDefinitionCreate = lambda v: {"metafieldDefinitionCreate": {"userErrors": []}}
		item = self.plain()
		self.drain(item)

		self.assertEqual(len(self.shop.products), 1)
		self.assertIsNone(self.shop.only_product()["item_code"])
		self.assertTrue(
			frappe.db.exists("Error Log", {"method": f"Shopify duplicate check unavailable on {self.store}"})
		)


class TestADrainStopsInTime(ShopCase):
	def test_rows_not_started_go_back_without_counting_an_attempt(self):
		items = [self.plain() for _ in range(3)]
		with patch.object(engine, "DRAIN_BUDGET_SECONDS", 0):
			result = engine._drain_locked(self.store, 50)

		self.assertEqual(result["done"], 1, "a drain always gets one row done")
		self.assertEqual(result["requeued"], 2)
		self.assertEqual(len(self.shop.products), 1)
		waiting = [row for item in items for row in self.pending(item)]
		original = [row for row in waiting if row.attempts == 0]
		self.assertGreaterEqual(len(original), 2, "the unstarted rows must be ready again, untouched")

	def test_the_next_drain_carries_on(self):
		items = [self.plain() for _ in range(3)]
		with patch.object(engine, "DRAIN_BUDGET_SECONDS", 0):
			for _ in range(10):
				if not engine.has_pending(self.store):
					break
				engine._drain_locked(self.store, 50)

		self.assertEqual(len(self.shop.products), 3)
		self.assertEqual(self.shop.count("productCreate"), 3)
		for item in items:
			self.assertEqual(self.link(item).sku, item)

	def test_a_handed_back_row_whose_work_was_queued_again_is_retired(self):
		"""This path used to raise KeyError in the middle of the bookkeeping."""
		row = {"name": "zz-row", "dedupe_key": "product:x:y", "attempts": 0}
		with (
			patch.object(engine, "_key_taken_by_another", return_value=True),
			patch.object(engine, "_supersede") as supersede,
		):
			self.assertEqual(engine._handle_error(row, Deferred("time up")), "superseded")
		supersede.assert_called_once()

	def test_the_drain_counts_superseded_rows(self):
		self.plain()
		with (
			patch.object(engine, "_handle_error", return_value="superseded"),
			patch.object(self.product_module, "push_products", side_effect=Exception("boom")),
		):
			result = engine._drain_locked(self.store, 50)
		self.assertEqual(result["superseded"], 1)


class TestVariantsInLargeDesigns(ShopCase):
	def test_a_design_with_many_variants_is_sent_whole(self):
		combos = [{"Colour": f"ZZ Shade {n}", SIZE_ATTRIBUTE: size} for n in range(9) for size in ("M", "XL")]
		template, _ = self.template(combos)
		self.drain(template)
		self.assertEqual(len([v for v in self.shop.only_product()["variants"] if v.get("sku")]), 18)
		self.assertEqual(self.shop.count("productCreate"), 1)


class TestAProductIsOnlyCountedAsPublishedOnceItIs(ShopCase):
	"""The publish decision used to be recorded before the publish call, whatever it did."""

	def _decided(self, item) -> int:
		return frappe.db.get_value(
			"Shopify Item Link", {"store": self.store, "item_code": item}, "online_store_publish_done"
		)

	def test_a_refused_publish_is_reported_and_tried_again(self):
		from shopify_integration.exceptions import OnlinePublishFailed, PartialFailure

		item = self.plain()
		self.shop.refuse["publishablePublish"] = 1
		with self.assertRaises(PartialFailure) as caught:
			self.drain(item)

		failure = next(iter(caught.exception.failures.values()))
		self.assertIsInstance(failure, OnlinePublishFailed)
		self.assertTrue(failure.retryable, "a refused publish has to come back on its own")
		self.assertIn("Online Store", str(failure))
		self.assertFalse(self._decided(item), "marked as settled while it was off the shop")
		self.assertFalse(self.shop.only_product()["published"])

		self.requeue(item)
		self.drain(item)

		self.assertTrue(self.shop.only_product()["published"])
		self.assertTrue(self._decided(item))
		self.assertEqual(self.shop.count("productCreate"), 1)

	def test_a_job_stopped_before_the_publish_is_published_by_the_next_push(self):
		item = self.plain()
		# Dies after the re-read that follows the SKU, before the link and the publish.
		self.shop.die_after["product"] = 1
		with self.assertRaises(Killed):
			self.drain(item)
		frappe.db.rollback()
		self.assertFalse(self.shop.only_product()["published"])

		self.requeue(item)
		self.drain(item)

		self.assertTrue(self.shop.only_product()["published"])
		self.assertTrue(self._decided(item))

	def test_once_published_later_saves_make_no_publish_call(self):
		item = self.plain()
		self.drain(item)
		self.assertEqual(self.shop.count("publishablePublish"), 1)
		self.assertTrue(self._decided(item))

		self.save(item, description="edited")
		self.drain(item)
		self.assertEqual(self.shop.count("publishablePublish"), 1)

	def test_a_template_row_from_elsewhere_is_owned_by_the_app_that_made_the_product(self):
		from shopify_integration.outbound.product import _published_by_erpnext, link_template

		template, _ = self.template([{"Colour": "ZZ Teal"}])
		row = frappe.new_doc("Shopify Item Link")
		row.store = self.store
		row.item_code = template
		row.product_gid = "gid://shopify/Product/1"
		row.origin = "Shopify"
		row.insert(ignore_permissions=True)

		link_template(self.store, template, "gid://shopify/Product/2")
		self.assertTrue(_published_by_erpnext(self.store, "gid://shopify/Product/2"))
