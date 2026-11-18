"""An order partly refunded before it shipped must stop reserving the refunded units.

ERPNext will not shorten a line that is already invoiced in full, so the refunded units
stayed on the order, reserving stock the website then showed as unavailable, and the event
log asked somebody to close the order by hand. Once Shopify says nothing more is coming, the
undelivered remainder can only be what was refunded, and the order can close itself.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe

from shopify_integration.inbound import refund as refund_module
from shopify_integration.inbound.refund import close_when_the_rest_has_shipped
from shopify_integration.tests.test_inventory import InventoryTestCase


class TestClosingOnceTheRestHasShipped(InventoryTestCase):
	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		self.order_gid = f"gid://shopify/Order/close-{frappe.generate_hash(length=6)}"
		link = frappe.db.get_value(
			"Shopify Item Link",
			{"store": self.store, "sku": "INV-TEE"},
			["item_code", "variant_gid"],
			as_dict=True,
		)
		self.item, self.variant = link.item_code, link.variant_gid
		self.store_doc = frappe.get_doc("Shopify Store", self.store)
		self.sales_order = self._sales_order(qty=2)

	def _sales_order(self, qty):
		from shopify_integration.tests.test_orders import _ensure_customer

		so = frappe.new_doc("Sales Order")
		so.customer = _ensure_customer()
		so.company = self.store_doc.company
		so.currency = frappe.get_cached_value("Company", so.company, "default_currency")
		so.conversion_rate = 1
		so.shopify_store, so.shopify_order_gid = self.store, self.order_gid
		so.transaction_date = so.delivery_date = frappe.utils.nowdate()
		so.append("items", {"item_code": self.item, "qty": qty, "rate": 100, "warehouse": self.warehouse})
		so.flags.ignore_mandatory = True
		so.insert(ignore_permissions=True)
		so.submit()
		return so.name

	def _order(self, current, unfulfilled):
		return {
			"id": self.order_gid,
			"lineItems": {
				"nodes": [
					{
						"id": "gid://shopify/LineItem/1",
						"title": "Tee",
						"sku": "INV-TEE",
						"variant": {"id": self.variant},
						"quantity": 2,
						"currentQuantity": current,
						"unfulfilledQuantity": unfulfilled,
					}
				]
			},
		}

	def _refunded(self, yes=True):
		"""Whether a credit note exists for this order, without building a whole one."""
		real = frappe.db.exists

		def exists(doctype, filters=None, *args, **kwargs):
			if (
				doctype == "Sales Invoice"
				and isinstance(filters, dict)
				and filters.get("is_return") == 1
				and filters.get("shopify_order_gid") == self.order_gid
			):
				return "SINV-RETURN-STANDING-IN" if yes else None
			return real(doctype, filters, *args, **kwargs)

		return patch.object(refund_module.frappe.db, "exists", side_effect=exists)

	def status(self):
		return frappe.db.get_value("Sales Order", self.sales_order, "status")

	def test_the_last_shipment_closes_it_and_releases_the_refunded_unit(self):
		"""One of two refunded before shipping, the other has now shipped: nothing more is coming."""
		with self._refunded(), patch.object(refund_module, "_push_released_stock") as pushed:
			closed = close_when_the_rest_has_shipped(self.store_doc, self._order(current=1, unfulfilled=0))

		self.assertEqual(closed, self.sales_order)
		self.assertEqual(self.status(), "Closed")
		pushed.assert_called_once_with(self.store_doc, self.sales_order)

	def test_an_order_still_owed_something_is_left_open(self):
		with self._refunded():
			closed = close_when_the_rest_has_shipped(self.store_doc, self._order(current=1, unfulfilled=1))
		self.assertIsNone(closed)
		self.assertNotEqual(self.status(), "Closed")

	def test_without_a_refund_it_is_left_for_a_person(self):
		"""Then an undelivered line is a delivery that went wrong, not a refunded unit."""
		with self._refunded(yes=False):
			closed = close_when_the_rest_has_shipped(self.store_doc, self._order(current=2, unfulfilled=0))
		self.assertIsNone(closed)
		self.assertNotEqual(self.status(), "Closed")

	def test_a_line_that_cannot_be_identified_keeps_it_open(self):
		order = self._order(current=1, unfulfilled=0)
		order["lineItems"]["nodes"].append(
			{
				"id": "gid://shopify/LineItem/2",
				"title": "Mystery",
				"sku": "",
				"variant": {"id": "gid://shopify/ProductVariant/unknown"},
				"quantity": 1,
				"currentQuantity": 1,
				"unfulfilledQuantity": 1,
			}
		)
		with self._refunded():
			self.assertIsNone(close_when_the_rest_has_shipped(self.store_doc, order))

	def test_an_order_already_closed_is_not_touched_again(self):
		frappe.db.set_value("Sales Order", self.sales_order, "status", "Closed")
		with self._refunded(), patch.object(refund_module, "_push_released_stock") as pushed:
			self.assertIsNone(
				close_when_the_rest_has_shipped(self.store_doc, self._order(current=1, unfulfilled=0))
			)
		pushed.assert_not_called()

	def test_the_fulfilment_handler_does_it(self):
		"""Wired in, not just correct on its own: the last orders/fulfilled closes the order."""
		from shopify_integration.inbound import order as order_module

		frappe.db.set_value("Shopify Store", self.store, "sync_delivery_notes", 1)
		event = frappe.new_doc("Shopify Event Log")
		event.store, event.topic, event.status = self.store, "orders/fulfilled", "Queued"
		event.webhook_id = frappe.generate_hash(length=20)
		event.payload = frappe.as_json({"admin_graphql_api_id": self.order_gid})
		event.insert(ignore_permissions=True)

		with (
			patch.object(order_module, "fetch_order", return_value=self._order(current=1, unfulfilled=0)),
			patch.object(order_module, "create_delivery_notes", return_value=[]),
			patch.object(order_module.frappe.db, "commit"),
			patch.object(refund_module, "_push_released_stock"),
			self._refunded(),
		):
			result = order_module.on_order_fulfilled(event.name)

		self.assertEqual(result["closed_sales_order"], self.sales_order)
		self.assertEqual(self.status(), "Closed")
