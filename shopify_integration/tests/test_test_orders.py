"""A Shopify test order must never become real documents on a real shop.

On 3 October the live store had Import Test Orders ticked, and test order #1001 -- paid
through Razorpay in test mode, 1,000 -- became a submitted Sales Order, Sales Invoice,
Delivery Note and a Payment Entry into the real Razorpay account: money that never existed,
in the live books. Its refund then added a credit note and a return Delivery Note.

The setting alone is no longer what decides. A test order is booked only on a store Shopify
itself calls a development store.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.inbound import order as order_module
from shopify_integration.inbound.order import (
	TEST_ORDER_REMARK,
	TestOrderNotBooked,
	guard_test_order,
	is_development_store,
	mark_test_order,
)

TEST_ORDER = {"id": "gid://shopify/Order/1001", "name": "#1001", "test": True}
REAL_ORDER = {"id": "gid://shopify/Order/1002", "name": "#1002", "test": False}


class _ShopClient:
	"""Shopify answering the shop query, as a development store or a real one."""

	def __init__(self, development: bool | None, plan: str = "Basic"):
		self.development = development

		self.plan = plan

	def execute(self, query, variables=None, cost_hint=0):
		if self.development is None:
			raise ConnectionError("Shopify is unreachable")
		return {"shop": {"plan": {"partnerDevelopment": self.development, "publicDisplayName": self.plan}}}


class TestOrderCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from shopify_integration.tests.test_integration import SECRET_A, make_store

		cls.store = make_store("Test Store A", "test-a.myshopify.com", SECRET_A)
		frappe.db.commit()

	def setUp(self):
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.set_value, "Shopify Store", self.store, "import_test_orders", 0)

	def _shop(self, development, plan="Basic"):
		return patch.object(
			order_module.ShopifyClient, "for_store", return_value=_ShopClient(development, plan)
		)


class TestTheGuard(TestOrderCase):
	def test_a_real_order_is_never_stopped(self):
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 0)
		guard_test_order(self.store, REAL_ORDER)

	def test_a_test_order_is_skipped_where_they_are_not_imported(self):
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 0)
		with self.assertRaises(TestOrderNotBooked) as caught:
			guard_test_order(self.store, TEST_ORDER)
		self.assertFalse(caught.exception.refused, "an ordinary skip is not an error")

	def test_a_development_store_imports_them(self):
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 1)
		with self._shop(development=True):
			guard_test_order(self.store, TEST_ORDER)

	def test_a_real_shop_refuses_them_even_with_the_box_ticked(self):
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 1)
		before = frappe.db.count("Error Log")
		with self._shop(development=False, plan="Shopify"):
			with self.assertRaises(TestOrderNotBooked) as caught:
				guard_test_order(self.store, TEST_ORDER)

		self.assertTrue(caught.exception.refused)
		self.assertIn("#1001", str(caught.exception))
		self.assertGreater(frappe.db.count("Error Log"), before, "nothing a person would see")

	def test_an_unreachable_shopify_is_treated_as_a_real_shop(self):
		"""Fails safe. Guessing "development" here is how real money gets booked."""
		with self._shop(development=None):
			self.assertFalse(is_development_store(self.store))

	def test_the_answer_is_written_back_for_the_form(self):
		with self._shop(development=False, plan="Shopify"):
			is_development_store(self.store)
		row = frappe.db.get_value(
			"Shopify Store", self.store, ["is_development_store", "shopify_plan"], as_dict=True
		)
		self.assertEqual(row.is_development_store, 0)
		self.assertEqual(row.shopify_plan, "Shopify")

	def test_it_asks_again_every_time(self):
		"""A development store can be transferred to a merchant and become a real shop."""
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 1)
		with self._shop(development=True):
			guard_test_order(self.store, TEST_ORDER)
		with self._shop(development=False):
			with self.assertRaises(TestOrderNotBooked):
				guard_test_order(self.store, TEST_ORDER)


class TestNothingIsBookedOnARealShop(TestOrderCase):
	"""The done-when: on a real shop, a test order creates no ERPNext documents."""

	def _deliver(self, topic, handler, development):
		from shopify_integration.tests.test_handlers import log_for

		event = log_for(self.store, topic, {"admin_graphql_api_id": TEST_ORDER["id"]})
		self.addCleanup(frappe.delete_doc, "Shopify Event Log", event, force=True, ignore_permissions=True)

		class _Client(_ShopClient):
			"""The order when asked for one, the shop's plan otherwise."""

			def execute(self, query, variables=None, cost_hint=0):
				if str((variables or {}).get("id", "")).startswith("gid://shopify/Order/"):
					return {"order": dict(TEST_ORDER)}
				return super().execute(query, variables, cost_hint)

		with patch.object(order_module.ShopifyClient, "for_store", return_value=_Client(development)):
			handler(event)
		return event

	def test_orders_create_books_no_sales_order(self):
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 1)
		frappe.db.set_value("Shopify Store", self.store, "sync_orders", 1)
		before = frappe.db.count("Sales Order", {"shopify_order_gid": TEST_ORDER["id"]})

		event = self._deliver("orders/create", order_module.on_order_create, development=False)

		self.assertEqual(
			frappe.db.count("Sales Order", {"shopify_order_gid": TEST_ORDER["id"]}),
			before,
			"a test order on a real shop became a Sales Order",
		)
		row = frappe.db.get_value(
			"Shopify Event Log", event, ["status", "next_attempt_at", "traceback"], as_dict=True
		)
		self.assertEqual(row.status, "Error", "the misconfiguration must be visible")
		self.assertIsNone(row.next_attempt_at, "and not retried every two minutes for ever")
		self.assertIn("Import Test Orders", row.traceback)

	def test_orders_paid_books_no_invoice_or_payment(self):
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 1)
		frappe.db.set_value("Shopify Store", self.store, "sync_invoices", 1)
		before = frappe.db.count("Sales Invoice", {"shopify_order_gid": TEST_ORDER["id"]})

		self._deliver("orders/paid", order_module.on_order_paid, development=False)

		self.assertEqual(frappe.db.count("Sales Invoice", {"shopify_order_gid": TEST_ORDER["id"]}), before)

	def test_an_ordinary_skip_says_what_it_was(self):
		"""Not "order no longer exists", which is what a skipped test order used to be called."""
		frappe.db.set_value("Shopify Store", self.store, "import_test_orders", 0)
		frappe.db.set_value("Shopify Store", self.store, "sync_orders", 1)

		event = self._deliver("orders/create", order_module.on_order_create, development=False)

		row = frappe.db.get_value("Shopify Event Log", event, ["status", "result"], as_dict=True)
		self.assertEqual(row.status, "Skipped")
		self.assertIn("test order", (row.result or "").lower())


class TestDocumentsAreMarked(FrappeTestCase):
	"""On a development store test orders are booked -- and labelled, so they can be found."""

	def test_the_flag_and_the_remark_go_on(self):
		doc = frappe.new_doc("Sales Invoice")
		mark_test_order(doc, TEST_ORDER)
		self.assertEqual(doc.shopify_test_order, 1)
		self.assertTrue(doc.remarks.startswith(TEST_ORDER_REMARK))

	def test_a_real_order_is_left_alone(self):
		doc = frappe.new_doc("Sales Invoice")
		mark_test_order(doc, REAL_ORDER)
		self.assertFalse(doc.get("shopify_test_order"))
		self.assertFalse(doc.get("remarks"))

	def test_the_remark_is_not_doubled(self):
		doc = frappe.new_doc("Payment Entry")
		mark_test_order(doc, TEST_ORDER)
		mark_test_order(doc, TEST_ORDER)
		self.assertEqual(doc.remarks.count(TEST_ORDER_REMARK), 1)

	def test_every_document_a_test_order_makes_can_carry_the_flag(self):
		for doctype in ("Sales Order", "Sales Invoice", "Delivery Note", "Payment Entry"):
			self.assertTrue(
				frappe.get_meta(doctype).has_field("shopify_test_order"),
				f"{doctype} cannot be marked as a test order",
			)


class TestTheStoreRefusesTheSetting(TestOrderCase):
	def test_ticking_it_on_a_real_shop_is_refused(self):
		from shopify_integration.shopify_integration.doctype.shopify_store import shopify_store

		doc = frappe.get_doc("Shopify Store", self.store)
		doc.import_test_orders = 1
		with patch.object(
			shopify_store, "_shop_plan", return_value={"development": False, "plan": "Shopify"}
		):
			with self.assertRaises(frappe.ValidationError) as caught:
				doc.save(ignore_permissions=True)
		self.assertIn("development store", str(caught.exception))

	def test_ticking_it_on_a_development_store_is_fine(self):
		from shopify_integration.shopify_integration.doctype.shopify_store import shopify_store

		doc = frappe.get_doc("Shopify Store", self.store)
		doc.import_test_orders = 1
		with patch.object(
			shopify_store, "_shop_plan", return_value={"development": True, "plan": "Development"}
		):
			doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Shopify Store", self.store, "is_development_store"), 1)
