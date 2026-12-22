"""The nightly check brings a missed paid order back whole, and keeps trying.

It used to replay only orders/create, so a missed order came back with no invoice; it looked
only at orders created since the last run, so the payment or refund that followed was never
looked at; and a replay that failed once was blocked for good by its own webhook id.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe

from shopify_integration.sync import reconcile
from shopify_integration.tests.test_handlers import FakeClient
from shopify_integration.tests.test_reconcile import ORDERS_QUERY, ReconcileTestCase, orders_response


class RecoveryCase(ReconcileTestCase):
	def setUp(self):
		super().setUp()
		before = frappe.db.get_value(
			"Shopify Store", self.store, ["sync_orders", "sync_invoices", "last_reconciled_on"], as_dict=True
		)
		frappe.db.set_value("Shopify Store", self.store, {"sync_orders": 1, "sync_invoices": 1})
		frappe.db.commit()
		frappe.clear_document_cache("Shopify Store", self.store)
		self.addCleanup(frappe.clear_document_cache, "Shopify Store", self.store)
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.set_value, "Shopify Store", self.store, dict(before))
		self._forget()
		self.addCleanup(self._forget)

	def _forget(self):
		for name in frappe.get_all(
			"Shopify Event Log", filters={"webhook_id": ["like", "reconcile::%zzrec%"]}, pluck="name"
		):
			frappe.delete_doc("Shopify Event Log", name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def run_with(self, nodes):
		client = FakeClient({ORDERS_QUERY: orders_response(nodes)})
		with (
			patch.object(reconcile.ShopifyClient, "for_store", return_value=client),
			patch.object(frappe, "enqueue") as enqueue,
		):
			result = reconcile.reconcile_orders(frappe.get_cached_doc("Shopify Store", self.store))
		return result, client, enqueue

	@staticmethod
	def node(status="PAID"):
		return {
			"id": f"gid://shopify/Order/zzrec{frappe.generate_hash(length=8)}",
			"name": "#9001",
			"createdAt": "2026-12-01T10:00:00Z",
			"cancelledAt": None,
			"displayFinancialStatus": status,
			"displayFulfillmentStatus": "UNFULFILLED",
		}


class TestAMissedPaidOrderComesBackWhole(RecoveryCase):
	def test_its_payment_is_replayed_with_it(self):
		node = self.node("PAID")
		result, _, enqueue = self.run_with([node])

		self.assertEqual(result["replayed"], 1)
		self.assertEqual(result["payments_replayed"], 1, "the order came back with no invoice")
		topics = sorted(
			frappe.get_all(
				"Shopify Event Log", filters={"webhook_id": ["like", f"%{node['id']}"]}, pluck="topic"
			)
		)
		self.assertEqual(topics, ["orders/create", "orders/paid"])
		self.assertEqual(enqueue.call_count, 2)

	def test_an_unpaid_order_is_replayed_alone(self):
		result, _, _ = self.run_with([self.node("PENDING")])
		self.assertEqual(result["payments_replayed"], 0)


class TestAnOrderCancelledInErpnext(RecoveryCase):
	def test_is_neither_replayed_nor_checked(self):
		real_get_all = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			if doctype == "Sales Order":
				return [2]
			return real_get_all(doctype, *args, **kwargs)

		with patch.object(reconcile.frappe, "get_all", side_effect=get_all):
			result, _, enqueue = self.run_with([self.node("PAID")])
		self.assertEqual((result["missing"], result["replayed"], result["payments_replayed"]), (0, 0, 0))
		enqueue.assert_not_called()


class TestTheWindow(RecoveryCase):
	def test_it_looks_back_two_weeks_by_last_change(self):
		_, client, _ = self.run_with([])
		search = client.calls[0]["variables"]["search"]
		self.assertTrue(search.startswith("updated_at:>="), search)

		since = frappe.utils.get_datetime(search.split("'")[1].replace("Z", "").replace("T", " "))
		days = (frappe.utils.now_datetime() - since).days
		self.assertGreaterEqual(days, 13)
		self.assertLessEqual(days, 15)

	def test_missed_nights_are_covered(self):
		frappe.db.set_value(
			"Shopify Store",
			self.store,
			"last_reconciled_on",
			frappe.utils.add_days(frappe.utils.now_datetime(), -30),
		)
		frappe.db.commit()
		frappe.clear_document_cache("Shopify Store", self.store)
		_, client, _ = self.run_with([])
		since = frappe.utils.get_datetime(
			client.calls[0]["variables"]["search"].split("'")[1].replace("Z", "").replace("T", " ")
		)
		self.assertGreaterEqual((frappe.utils.now_datetime() - since).days, 29)


class TestAFailedReplayIsNotBlockedForEver(RecoveryCase):
	def _log(self, status, next_attempt_at=None, attempts=5):
		gid = f"gid://shopify/Order/zzrec{frappe.generate_hash(length=8)}"
		log = frappe.new_doc("Shopify Event Log")
		log.store = self.store
		log.webhook_id = f"reconcile::orders/paid::{gid}"
		log.topic = "orders/paid"
		log.payload = "{}"
		log.status = status
		log.attempts = attempts
		log.next_attempt_at = next_attempt_at
		log.insert(ignore_permissions=True)
		frappe.db.commit()
		return gid, log.name

	def test_a_replay_that_gave_up_gets_a_fresh_start(self):
		gid, name = self._log("Error")
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertTrue(reconcile._replay(self.store, "orders/paid", gid))
		self.assertEqual(
			frappe.db.get_value("Shopify Event Log", name, ["status", "attempts"]), ("Queued", 0)
		)
		enqueue.assert_called_once()

	def test_one_that_was_refused_stays_stopped(self):
		"""mark_refused stops an event on purpose: a person has to change something first."""
		gid, name = self._log("Error", attempts=0)
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertFalse(reconcile._replay(self.store, "orders/paid", gid))
		enqueue.assert_not_called()
		self.assertEqual(frappe.db.get_value("Shopify Event Log", name, "status"), "Error")

	def test_one_still_being_retried_is_left_to_the_sweep(self):
		gid, _ = self._log("Error", next_attempt_at=frappe.utils.add_to_date(None, minutes=5), attempts=2)
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertFalse(reconcile._replay(self.store, "orders/paid", gid))
		enqueue.assert_not_called()

	def test_one_that_worked_is_not_run_again(self):
		gid, _ = self._log("Success", attempts=1)
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertFalse(reconcile._replay(self.store, "orders/paid", gid))
		enqueue.assert_not_called()
