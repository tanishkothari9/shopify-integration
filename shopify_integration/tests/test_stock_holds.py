"""A sold piece is never put back on sale while its order has not finished importing.

Shopify lowers its count at checkout; ERPNext's figure drops only when the Sales Order that
reserves the piece is imported. If that import is late or has failed, every push in the
meantime -- the 45-second drift correction, the 03:00 check -- told Shopify the piece was
back. With most launch colours stocked as one piece, that was an oversell.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe

from shopify_integration.inbound import open_orders
from shopify_integration.outbound import inventory as inv
from shopify_integration.tests.test_inventory import LOCATION, InventoryTestCase


class _Shop:
	"""Shopify's count at the location, and a record of what was set."""

	def __init__(self, current: int | None, variant: str | None = None, cancelled: bool = False):
		self.current = current
		self.variant = variant
		self.cancelled = cancelled
		self.sent: list[dict] = []

	def execute(self, query, variables=None, **kwargs):
		if "inventoryLevelAt" in query:
			nodes = []
			for gid in variables["ids"]:
				level = (
					None
					if self.current is None
					else {"quantities": [{"name": "available", "quantity": self.current}]}
				)
				nodes.append({"id": gid, "inventoryLevel": level})
			return {"nodes": nodes}
		if "inventorySetQuantities" in query:
			self.sent.extend(variables["input"]["quantities"])
			return {"inventorySetQuantities": {"inventoryAdjustmentGroup": {"id": "x"}, "userErrors": []}}
		if "query order(" in query:
			return {
				"order": {
					"cancelledAt": "2026-12-20T10:00:00Z" if self.cancelled else None,
					"lineItems": {"nodes": [{"sku": None, "variant": {"id": self.variant}}]},
				}
			}
		raise AssertionError(query[:60])


class StockHoldCase(InventoryTestCase):
	def setUp(self):
		super().setUp()
		link = frappe.db.get_value(
			"Shopify Item Link",
			{"store": self.store, "item_code": self.item_code},
			["variant_gid", "inventory_item_gid"],
			as_dict=True,
		)
		self.variant_gid = link.variant_gid
		self.logs: list[str] = []
		self.addCleanup(self._forget_logs)
		# Order events other tests left open on this shared test store would hold or fetch for
		# items these tests know nothing about. Set aside for the test, and put back after.
		others = frappe.get_all(
			"Shopify Event Log",
			filters={
				"store": self.store,
				"status": ["in", ["Queued", "Error"]],
				"topic": ["in", list(open_orders.ORDER_TOPICS)],
			},
			fields=["name", "status"],
		)
		for other in others:
			frappe.db.set_value("Shopify Event Log", other.name, "status", "Skipped", update_modified=False)
			self.addCleanup(
				frappe.db.set_value,
				"Shopify Event Log",
				other.name,
				"status",
				other.status,
				update_modified=False,
			)
		frappe.db.commit()
		self.set_available(5)

	def _forget_logs(self):
		for name in self.logs:
			frappe.delete_doc("Shopify Event Log", name, force=True, ignore_permissions=True)
		frappe.cache().delete_keys("shopify_order_lines:")
		frappe.db.commit()

	def set_available(self, quantity: int) -> None:
		name = frappe.db.get_value("Bin", {"item_code": self.item_code, "warehouse": self.warehouse}, "name")
		frappe.db.set_value("Bin", name, {"actual_qty": quantity, "reserved_qty": 0})

	def order_event(self, status="Queued", topic="orders/create", lines=True, order_id=None):
		order_id = order_id or frappe.generate_hash(length=10)
		payload = {"id": order_id, "admin_graphql_api_id": f"gid://shopify/Order/{order_id}"}
		if lines:
			payload["line_items"] = [
				{"variant_id": self.variant_gid.rsplit("/", 1)[-1], "sku": "x", "quantity": 1}
			]
		log = frappe.new_doc("Shopify Event Log")
		log.store = self.store
		log.topic = topic
		log.webhook_id = f"zz-hold-{frappe.generate_hash(length=10)}"
		log.payload = json.dumps(payload)
		log.status = status
		log.insert(ignore_permissions=True)
		frappe.db.commit()
		self.logs.append(log.name)
		return log.name

	def push(self, shop: _Shop) -> list[dict]:
		row = {"name": "zz", "dedupe_key": f"inventory:{self.store}:{self.item_code}:{LOCATION}"}
		with patch.object(inv.ShopifyClient, "for_store", return_value=shop):
			inv.push_inventory(self.store, [row])
		return shop.sent


class TestWhichItemsAreHeld(StockHoldCase):
	def test_an_item_in_a_waiting_order_is_held(self):
		self.order_event("Queued")
		self.assertIn(self.item_code, open_orders.items_awaiting_import(self.store))

	def test_an_item_in_a_failed_order_is_held(self):
		self.order_event("Error")
		self.assertIn(self.item_code, open_orders.items_awaiting_import(self.store, _Shop(0)))

	def test_a_failed_order_cancelled_on_shopify_holds_nothing(self):
		"""Nothing will ever import it, and nothing was sold."""
		self.order_event("Error")
		self.assertNotIn(
			self.item_code, open_orders.items_awaiting_import(self.store, _Shop(0, cancelled=True))
		)

	def test_a_finished_order_holds_nothing(self):
		self.order_event("Success")
		self.assertNotIn(self.item_code, open_orders.items_awaiting_import(self.store))

	def test_an_order_erpnext_already_has_holds_nothing(self):
		"""Its Sales Order reserves the piece, so ERPNext's figure is already right -- and one a
		person cancelled in ERPNext was cancelled on purpose."""
		self.order_event("Error")
		with patch.object(open_orders, "order_imported", return_value=True):
			self.assertNotIn(self.item_code, open_orders.items_awaiting_import(self.store, _Shop(0)))

	def test_a_cancelled_sales_order_still_counts_as_booked(self):
		with patch.object(open_orders.frappe.db, "exists", return_value="SAL-ORD-CANCELLED") as exists:
			self.assertTrue(open_orders.order_imported(self.store, "gid://shopify/Order/1"))
		self.assertNotIn("docstatus", exists.call_args.args[1])

	def test_a_replayed_event_learns_its_items_from_shopify(self):
		"""The nightly replay stores only the order's id."""
		self.order_event("Queued", lines=False)
		shop = _Shop(0, variant=self.variant_gid)
		self.assertIn(self.item_code, open_orders.items_awaiting_import(self.store, shop))


class TestThePushHoldsTheRaise(StockHoldCase):
	def test_a_sold_piece_is_not_put_back_while_its_order_waits(self):
		self.order_event("Error")
		self.assertEqual(self.push(_Shop(current=0)), [], "the sold piece went back on sale")

	def test_lowering_is_always_allowed(self):
		self.order_event("Error")
		self.set_available(2)
		sent = self.push(_Shop(current=4))
		self.assertEqual([entry["quantity"] for entry in sent], [2])

	def test_with_no_order_waiting_the_raise_goes_out(self):
		self.assertEqual([entry["quantity"] for entry in self.push(_Shop(current=0))], [5])

	def test_an_unrelated_failed_order_blocks_nothing(self):
		log = self.order_event("Error")
		frappe.db.set_value(
			"Shopify Event Log",
			log,
			"payload",
			json.dumps({"id": "1", "line_items": [{"variant_id": "999999999", "sku": "SOMETHING-ELSE"}]}),
		)
		frappe.db.commit()
		self.assertEqual([entry["quantity"] for entry in self.push(_Shop(current=0))], [5])
