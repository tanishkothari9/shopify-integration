"""An event whose job was lost must still be processed.

The receiver logs a webhook as Queued and hands it to a job. If the workers restart or crash
in between, the job is gone and the log says Queued for ever: the retry sweep only looked at
Error, and the nightly reconcile only replayed orders missing altogether. A dropped
orders/paid left the invoice unpaid, a dropped refunds/create left the refund unbooked, and
nobody was told.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from shopify_integration.inbound import webhook
from shopify_integration.sync import reconcile
from shopify_integration.tests.test_handlers import FakeClient
from shopify_integration.tests.test_reconcile import ORDERS_QUERY, ReconcileTestCase, orders_response


class TestLostJobsAreFound(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from shopify_integration.tests.test_integration import SECRET_A, make_store

		cls.store = make_store("Test Store A", "test-a.myshopify.com", SECRET_A)

	def setUp(self):
		# Only this test's own rows matter. Older Queued rows left by other tests are real
		# candidates for the sweep too, so they are set aside rather than swept here.
		self.addCleanup(frappe.db.rollback)

	def _queued(self, topic="orders/paid", minutes_ago=30, attempts=0):
		doc = frappe.new_doc("Shopify Event Log")
		doc.store = self.store
		doc.webhook_id = frappe.generate_hash(length=20)
		doc.topic = topic
		doc.payload = frappe.as_json({"admin_graphql_api_id": "gid://shopify/Order/lost"})
		doc.status = "Queued"
		doc.attempts = attempts
		doc.insert(ignore_permissions=True)
		frappe.db.sql(
			"UPDATE `tabShopify Event Log` SET creation = %s WHERE name = %s",
			(now_datetime() - timedelta(minutes=minutes_ago), doc.name),
		)
		return doc.name

	def _sweep(self, alive=False, only=None):
		"""Run the sweep with the queue reporting every job `alive`, over `only` these rows."""
		calls = []

		def fake_enqueue(*args, **kwargs):
			calls.append(kwargs)

		original = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			rows = original(doctype, *args, **kwargs)
			if doctype == "Shopify Event Log" and only is not None:
				rows = [row for row in rows if row.name in only]
			return rows

		with (
			patch("frappe.utils.background_jobs.is_job_enqueued", return_value=alive),
			patch.object(webhook.frappe, "enqueue", side_effect=fake_enqueue),
			patch.object(webhook.frappe, "get_all", side_effect=get_all),
			patch.object(webhook.frappe.db, "commit"),
		):
			count = webhook.requeue_lost_events()
		return count, calls

	def test_an_event_whose_job_was_dropped_is_run_again(self):
		"""The done-when: an event whose job was dropped is processed by the next sweep."""
		name = self._queued()
		count, calls = self._sweep(alive=False, only={name})

		self.assertEqual(count, 1)
		self.assertEqual([c["event_log"] for c in calls], [name])
		self.assertEqual(calls[0]["handler"], webhook.TOPIC_HANDLERS["orders/paid"])
		self.assertEqual(
			frappe.db.get_value("Shopify Event Log", name, "attempts"), 1, "the attempt was not counted"
		)

	def test_an_event_still_in_the_queue_is_left_alone(self):
		"""Waiting behind a busy queue is not lost. Running it again would run it twice."""
		name = self._queued()
		count, calls = self._sweep(alive=True, only={name})
		self.assertEqual((count, calls), (0, []))

	def test_a_recent_event_is_given_time(self):
		name = self._queued(minutes_ago=2)
		count, calls = self._sweep(alive=False, only={name})
		self.assertEqual((count, calls), (0, []))

	def test_a_queue_that_cannot_be_asked_is_not_guessed_at(self):
		name = self._queued()
		with patch("frappe.utils.background_jobs.is_job_enqueued", side_effect=ConnectionError):
			with patch.object(webhook.frappe, "enqueue") as enqueue:
				with patch.object(
					webhook.frappe,
					"get_all",
					return_value=[frappe._dict(name=name, topic="orders/paid", attempts=0)],
				):
					webhook.requeue_lost_events()
		enqueue.assert_not_called()

	def test_one_that_keeps_getting_lost_is_left_visibly_in_error(self):
		from shopify_integration.shopify_integration.doctype.shopify_event_log.shopify_event_log import (
			ShopifyEventLog,
		)

		name = self._queued(attempts=ShopifyEventLog.MAX_ATTEMPTS - 1)
		count, calls = self._sweep(alive=False, only={name})

		self.assertEqual((count, calls), (0, []))
		row = frappe.db.get_value(
			"Shopify Event Log", name, ["status", "next_attempt_at", "traceback"], as_dict=True
		)
		self.assertEqual(row.status, "Error")
		self.assertIsNone(row.next_attempt_at)
		self.assertIn("Lost", row.traceback)

	def test_it_checks_every_kind_of_job_that_can_carry_an_event(self):
		"""Receiver, retry and reconcile replay each name their job differently."""
		asked = []
		with patch(
			"frappe.utils.background_jobs.is_job_enqueued",
			side_effect=lambda job_id: asked.append(job_id) or False,
		):
			webhook._carried_by_a_job("EVT-1")
		self.assertEqual(
			asked,
			["shopify_webhook::EVT-1", "shopify_webhook_retry::EVT-1", "shopify_replay::EVT-1"],
		)

	def test_it_runs_on_the_two_minute_sweep(self):
		hooks = frappe.get_hooks("scheduler_events")
		self.assertIn("shopify_integration.inbound.webhook.requeue_lost_events", hooks["cron"]["*/2 * * * *"])


class TestTheNightlyCheckSeesOrdersThatAreBehind(ReconcileTestCase):
	"""An order ERPNext has, but that Shopify has since paid, shipped or refunded."""

	ORDER = "gid://shopify/Order/80001"

	def _forget(self):
		"""Remove what `_replay` commits: it commits the whole transaction, this order included,
		so a rollback cannot take it back and the next test would collide with it."""
		for name in frappe.get_all(
			"Shopify Event Log", filters={"webhook_id": ["like", "reconcile::%"]}, pluck="name"
		):
			frappe.delete_doc("Shopify Event Log", name, force=True, ignore_permissions=True)
		for name in frappe.get_all("Sales Order", filters={"shopify_order_gid": self.ORDER}, pluck="name"):
			doc = frappe.get_doc("Sales Order", name)
			if doc.docstatus == 1:
				doc.cancel()
			frappe.delete_doc("Sales Order", name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		self._forget()
		self._sales_order()
		for field in ("sync_orders", "sync_invoices", "sync_delivery_notes", "sync_refunds"):
			self.store_doc.set(field, 1)

	def tearDown(self):
		frappe.db.rollback()
		self._forget()

	def _sales_order(self):
		from shopify_integration.tests.test_orders import _ensure_customer

		so = frappe.new_doc("Sales Order")
		so.customer = _ensure_customer()
		so.company = self.store_doc.company
		so.currency = frappe.get_cached_value("Company", self.store_doc.company, "default_currency")
		so.conversion_rate = 1
		so.shopify_store = self.store
		so.shopify_order_gid = self.ORDER
		so.transaction_date = so.delivery_date = frappe.utils.nowdate()
		# Through the link, not the SKU: on a site that names items by series they differ.
		item = frappe.db.get_value("Shopify Item Link", {"store": self.store, "sku": "INV-TEE"}, "item_code")
		so.append("items", {"item_code": item, "qty": 1, "rate": 10, "warehouse": self.warehouse})
		so.flags.ignore_mandatory = True
		so.insert(ignore_permissions=True)
		return so.name

	def _run(self, node, refunds=()):
		node = dict({"id": self.ORDER, "name": "#8001", "createdAt": "2026-11-10T10:00:00Z"}, **node)
		client = FakeClient(
			{
				ORDERS_QUERY: orders_response([node]),
				"query OrderRefunds": {"order": {"id": self.ORDER, "refunds": [{"id": r} for r in refunds]}},
			}
		)
		with (
			patch.object(reconcile.ShopifyClient, "for_store", return_value=client),
			patch.object(frappe, "enqueue") as enqueue,
		):
			result = reconcile.reconcile_orders(self.store_doc)
		return result, [c.kwargs.get("event_log") for c in enqueue.call_args_list]

	def _replayed(self):
		return sorted(
			frappe.get_all(
				"Shopify Event Log",
				filters={"webhook_id": ["like", "reconcile::%"]},
				pluck="topic",
			)
		)

	def test_a_paid_order_with_no_invoice_is_replayed_as_paid(self):
		result, _queued = self._run(
			{"displayFinancialStatus": "PAID", "displayFulfillmentStatus": "UNFULFILLED"}
		)
		self.assertEqual(result["payments_replayed"], 1)
		self.assertEqual(self._replayed(), ["orders/paid"])

	def test_a_shipped_order_with_no_delivery_note_is_replayed_as_fulfilled(self):
		result, _queued = self._run(
			{"displayFinancialStatus": "PENDING", "displayFulfillmentStatus": "FULFILLED"}
		)
		self.assertEqual(result["fulfilments_replayed"], 1)
		self.assertEqual(self._replayed(), ["orders/fulfilled"])

	def test_each_unbooked_refund_is_replayed_and_a_booked_one_is_not(self):
		booked, missing = "gid://shopify/Refund/booked", "gid://shopify/Refund/missing"

		# Stands in for a credit note already booked against `booked`, without editing a real
		# invoice: `_replay` commits, and a borrowed document would stay changed for good.
		real_exists = frappe.db.exists

		def exists(doctype, filters=None, *args, **kwargs):
			if (
				doctype == "Sales Invoice"
				and isinstance(filters, dict)
				and filters.get("shopify_refund_gid") == booked
			):
				return "SINV-STANDING-IN"
			return real_exists(doctype, filters, *args, **kwargs)

		with patch.object(reconcile.frappe.db, "exists", side_effect=exists):
			result, _queued = self._run(
				{"displayFinancialStatus": "PARTIALLY_REFUNDED", "displayFulfillmentStatus": "FULFILLED"},
				refunds=(booked, missing),
			)
		self.assertEqual(result["refunds_replayed"], 1)
		self.assertIn("refunds/create", self._replayed())
		self.assertTrue(
			frappe.db.exists("Shopify Event Log", {"webhook_id": f"reconcile::refunds/create::{missing}"})
		)
		self.assertFalse(
			frappe.db.exists("Shopify Event Log", {"webhook_id": f"reconcile::refunds/create::{booked}"})
		)

	def test_an_order_that_is_up_to_date_is_left_alone(self):
		result, queued = self._run(
			{"displayFinancialStatus": "PENDING", "displayFulfillmentStatus": "UNFULFILLED"}
		)
		self.assertEqual((result["payments_replayed"], result["fulfilments_replayed"]), (0, 0))
		self.assertEqual(queued, [])

	def test_a_second_night_does_not_replay_it_again(self):
		node = {"displayFinancialStatus": "PAID", "displayFulfillmentStatus": "UNFULFILLED"}
		self._run(node)
		result, queued = self._run(node)
		self.assertEqual(result["payments_replayed"], 0)
		self.assertEqual(queued, [])
