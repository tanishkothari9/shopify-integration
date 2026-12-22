"""Stock comes first, keeps trying, and the nightly check survives a big catalogue.

* A stock push that failed on a temporary error is retried within minutes, not at 03:00.
* A product row hands back to a waiting stock row, so a bulk upload cannot delay a sale.
* Each variant is sent with inventoryPolicy DENY rather than the shop's default.
* The nightly check repairs orders before stock, commits each step, runs per store on the
  long queue, and queues the collection sweep instead of calling Shopify per product.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe

from shopify_integration.sync import engine, reconcile
from shopify_integration.tests.fake_shopify import ShopCase
from shopify_integration.tests.test_integration import a_test_store


def _row(store, operation, state, last_error, modified=None):
	doc = frappe.new_doc("Shopify Sync Queue")
	doc.store = store
	doc.operation = operation
	doc.dedupe_key = f"{operation}:{store}:zz-{frappe.generate_hash(length=8)}"
	doc.state = "Pending"
	doc.next_attempt_at = frappe.utils.now_datetime()
	doc.insert(ignore_permissions=True)
	values = {"state": state, "last_error": last_error, "pending_dedupe_key": None, "attempts": 5}
	frappe.db.set_value("Shopify Sync Queue", doc.name, values, update_modified=False)
	frappe.db.set_value(
		"Shopify Sync Queue",
		doc.name,
		"modified",
		modified or frappe.utils.now_datetime(),
		update_modified=False,
	)
	frappe.db.commit()
	return doc.name


class TestFailedStockIsRetried(ShopCase):
	def test_only_recent_temporary_stock_failures_come_back(self):
		self.addCleanup(frappe.db.commit)
		self.addCleanup(
			frappe.db.delete, "Shopify Sync Queue", {"store": self.store, "dedupe_key": ["like", "%:zz-%"]}
		)
		temporary = _row(
			self.store, "inventory", "Failed", "Giving up after 5 attempts. ShopifyTransportError: 502"
		)
		refused = _row(self.store, "inventory", "Failed", "ShopifyUserError: inventory item not stocked")
		product = _row(self.store, "product", "Failed", "Giving up after 5 attempts. ShopifyThrottled: 429")
		old = _row(
			self.store,
			"inventory",
			"Failed",
			"Giving up after 5 attempts. ShopifyTransportError: 502",
			modified=frappe.utils.add_days(frappe.utils.now_datetime(), -2),
		)

		engine.retry_failed_stock()

		state = lambda name: frappe.db.get_value("Shopify Sync Queue", name, ["state", "attempts"])  # noqa: E731
		self.assertEqual(state(temporary), ("Pending", 0))
		self.assertEqual(state(refused)[0], "Failed", "a refusal is a person's to look at")
		self.assertEqual(state(product)[0], "Failed")
		self.assertEqual(state(old)[0], "Failed", "past a day the nightly check has been round")


class TestStockGoesFirst(ShopCase):
	def test_product_rows_hand_back_to_a_waiting_stock_row(self):
		items = [self.plain() for _ in range(3)]
		engine.enqueue_sync(
			self.store,
			"inventory",
			dedupe_key=f"inventory:{self.store}:zz:loc",
			ref_doctype="Item",
			ref_docname=items[0],
		)
		self.addCleanup(
			frappe.db.delete, "Shopify Sync Queue", {"dedupe_key": f"inventory:{self.store}:zz:loc"}
		)
		frappe.db.commit()

		from shopify_integration.exceptions import PartialFailure

		rows = [dict(row) for item in items for row in self.pending(item)]
		with patch.object(engine, "DRAIN_BUDGET_SECONDS", 600), self.assertRaises(PartialFailure) as caught:
			self.product_module.push_products(self.store, rows)

		deferred = [
			name for name, exc in caught.exception.failures.items() if type(exc).__name__ == "Deferred"
		]
		self.assertEqual(len(deferred), 2)
		self.assertEqual(len(self.shop.products), 1)


class TestVariantsDoNotOversell(ShopCase):
	def _policies(self, op):
		return [
			v.get("inventoryPolicy") for name, call in self.shop.calls if name == op for v in call["variants"]
		]

	def test_a_plain_item(self):
		self.drain(self.plain())
		self.assertEqual(self._policies("productVariantsBulkUpdate"), ["DENY"])

	def test_a_template(self):
		template, _ = self.template([{"Colour": "ZZ Teal"}, {"Colour": "ZZ Plum"}])
		self.drain(template)
		self.assertEqual(self._policies("productVariantsBulkCreate"), ["DENY", "DENY"])


class TestTheNightlyCheck(ShopCase):
	def test_each_store_is_its_own_long_job(self):
		before = frappe.db.get_value(
			"Shopify Store", self.store, ["enabled", "reconcile_enabled"], as_dict=True
		)
		self.addCleanup(frappe.db.set_value, "Shopify Store", self.store, dict(before))
		frappe.db.set_value("Shopify Store", self.store, {"enabled": 1, "reconcile_enabled": 1})
		with patch.object(frappe, "enqueue") as enqueue:
			result = reconcile.reconcile_all_stores()
		self.assertEqual(result.get(self.store), "queued")
		call = next(c for c in enqueue.call_args_list if c.kwargs.get("store") == self.store)
		self.assertEqual(call.kwargs["queue"], "long")

	def test_orders_come_before_stock_and_each_step_is_kept(self):
		steps = []
		with (
			patch.object(reconcile, "reconcile_orders", side_effect=lambda d: steps.append("orders") or {}),
			patch.object(
				reconcile, "reconcile_inventory", side_effect=lambda d: steps.append("inventory") or {}
			),
			patch.object(reconcile, "reconcile_collections", side_effect=RuntimeError("Shopify timed out")),
			patch.object(frappe.db, "commit", side_effect=lambda: steps.append("commit")),
			patch.object(frappe, "log_error"),
		):
			self.assertEqual(reconcile.run_store_reconciliation(self.store), {"error": True})

		self.assertEqual(steps[:4], ["orders", "commit", "inventory", "commit"])

	def test_the_collection_sweep_goes_through_the_queue(self):
		from shopify_integration.api.client import ShopifyClient

		item = self.plain()
		self.drain(item)
		calls_before = len(self.shop.calls)
		with (
			patch(
				"shopify_integration.outbound.collections.tax_collection_map",
				return_value={"GST 5%": "gid://c/1"},
			),
			patch("shopify_integration.outbound.collections.enqueue_for_item", return_value="row") as enqueue,
			patch.object(ShopifyClient, "for_store", side_effect=AssertionError("called Shopify inline")),
		):
			result = reconcile.reconcile_collections(frappe.get_cached_doc("Shopify Store", a_test_store()))

		self.assertGreaterEqual(result["queued"], 1)
		self.assertTrue(all(call.kwargs.get("sweep") for call in enqueue.call_args_list))
		self.assertEqual(len(self.shop.calls), calls_before)
