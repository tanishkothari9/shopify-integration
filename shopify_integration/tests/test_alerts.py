"""When the app stops trying, a person is told -- once, on the desk, without customer details.

Covers the three places that give up: an order, payment, shipment or refund event that has
used its retries; a store whose webhooks have gone missing; and a shipment carrying goods
Shopify has no link for, which used to be skipped in silence.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration import alerts
from shopify_integration.tests.test_integration import a_test_store, fixture_item


class AlertCase(FrappeTestCase):
	def setUp(self):
		self.store = a_test_store()
		before = frappe.db.get_value(
			"Shopify Store", self.store, ["alert_recipients", "alert_by_email"], as_dict=True
		)
		frappe.db.set_value(
			"Shopify Store", self.store, {"alert_recipients": "Administrator", "alert_by_email": 0}
		)
		frappe.db.commit()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.set_value, "Shopify Store", self.store, dict(before))
		self.made: list[tuple[str, str]] = []
		self.addCleanup(self._forget)

	def _forget(self):
		for doctype, name in self.made:
			for log in frappe.get_all(
				"Notification Log", filters={"document_type": doctype, "document_name": name}, pluck="name"
			):
				frappe.delete_doc("Notification Log", log, force=True, ignore_permissions=True)
			if doctype == "Shopify Event Log" and frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def alerts_for(self, doctype, name):
		return frappe.get_all(
			"Notification Log",
			filters={"document_type": doctype, "document_name": name},
			fields=["for_user", "subject", "email_content", "type"],
		)

	def event(self, topic="orders/create"):
		log = frappe.new_doc("Shopify Event Log")
		log.store = self.store
		log.topic = topic
		log.webhook_id = f"zz-alert-{frappe.generate_hash(length=10)}"
		log.payload = json.dumps(
			{
				"id": 1,
				"name": "#1023",
				"email": "asha.rao@example.com",
				"customer": {"first_name": "Asha", "last_name": "Rao", "phone": "+919800000000"},
				"shipping_address": {"address1": "12 Lake Road"},
			}
		)
		log.status = "Error"
		log.traceback = (
			"Traceback (most recent call last):\n  ...\n"
			"frappe.exceptions.ValidationError: Customer Asha Rao (asha.rao@example.com) is disabled"
		)
		log.insert(ignore_permissions=True)
		frappe.db.commit()
		self.made.append(("Shopify Event Log", log.name))
		return frappe.get_doc("Shopify Event Log", log.name)


class TestAnEventThatGivesUp(AlertCase):
	def test_the_last_attempt_raises_one_alert(self):
		log = self.event()
		for _ in range(log.MAX_ATTEMPTS - 1):
			log.due_again()
		self.assertEqual(self.alerts_for("Shopify Event Log", log.name), [], "alerted before giving up")

		log.due_again()
		made = self.alerts_for("Shopify Event Log", log.name)
		self.assertEqual(len(made), 1)
		self.assertEqual(made[0].type, "Alert")
		self.assertIn("#1023", made[0].subject)
		self.assertIn("ValidationError", made[0].email_content)

	def test_no_customer_details_go_into_it(self):
		log = self.event()
		alerts.event_gave_up(log.name)
		made = self.alerts_for("Shopify Event Log", log.name)[0]
		text = f"{made.subject} {made.email_content}"
		for private in ("Asha", "Rao", "asha.rao@example.com", "9800000000", "Lake Road"):
			self.assertNotIn(private, text)

	def test_the_same_event_is_not_alerted_twice(self):
		log = self.event()
		alerts.event_gave_up(log.name)
		alerts.event_gave_up(log.name)
		self.assertEqual(len(self.alerts_for("Shopify Event Log", log.name)), 1)

	def test_a_refused_event_alerts_too(self):
		log = self.event("refunds/create")
		log.mark_refused("No account is set for this payment method.")
		self.assertEqual(len(self.alerts_for("Shopify Event Log", log.name)), 1)

	def test_a_product_event_is_not_an_alert(self):
		log = self.event("products/update")
		alerts.event_gave_up(log.name)
		self.assertEqual(self.alerts_for("Shopify Event Log", log.name), [])


class TestWhoIsTold(AlertCase):
	def test_the_people_named_on_the_store(self):
		self.assertEqual(alerts.recipients(self.store), ["Administrator"])

	def test_with_nobody_named_every_system_manager(self):
		frappe.db.set_value("Shopify Store", self.store, "alert_recipients", "")
		managers = alerts.recipients(self.store)
		self.assertNotIn("Administrator", managers)
		for user in managers:
			self.assertIn("System Manager", frappe.get_roles(user))


class TestEmailIsOptional(AlertCase):
	def _alert(self):
		log = self.event()
		with patch.object(frappe, "sendmail") as sendmail:
			alerts.event_gave_up(log.name)
		return sendmail

	def test_off_by_default(self):
		self.assertFalse(self._alert().called)

	def test_never_into_a_suspended_queue(self):
		frappe.db.set_value("Shopify Store", self.store, "alert_by_email", 1)
		previous = frappe.db.get_default("suspend_email_queue") or 0
		frappe.db.set_default("suspend_email_queue", 1)
		self.addCleanup(frappe.db.set_default, "suspend_email_queue", previous)
		self.assertFalse(self._alert().called, "an alert was queued while email is suspended")

	def test_sent_when_asked_and_the_queue_is_running(self):
		email = f"zz-alert-{frappe.generate_hash(length=6)}@example.com"
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "ZZ Alert", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "User", email, force=True, ignore_permissions=True)
		frappe.db.set_value("Shopify Store", self.store, {"alert_by_email": 1, "alert_recipients": email})
		previous = frappe.db.get_default("suspend_email_queue") or 0
		frappe.db.set_default("suspend_email_queue", 0)
		self.addCleanup(frappe.db.set_default, "suspend_email_queue", previous)
		with patch.object(frappe, "are_emails_muted", return_value=False):
			self.assertTrue(self._alert().called)


class TestTheWebhookCheck(AlertCase):
	TARGET_SITE = "https://shop.example.com"

	def _run(self, present: tuple[str, ...], site=TARGET_SITE):
		from shopify_integration.api import webhooks

		target = webhooks.callback_url(site)
		existing = {
			topic: [{"id": f"gid://w/{n}", "endpoint": {"callbackUrl": target}}]
			for n, topic in enumerate(present)
		}
		self.made.append(("Shopify Store", self.store))
		with (
			patch.object(webhooks.ShopifyClient, "for_store"),
			patch("frappe.utils.get_url", return_value=site),
			patch.object(webhooks, "existing_subscriptions", return_value=existing),
			patch.object(
				webhooks,
				"register",
				return_value={"created": ["orders/paid"], "replaced": [], "failed": []},
			) as register,
		):
			result = webhooks.check_store(self.store)
		return result, register

	def test_all_present_does_nothing(self):
		from shopify_integration.api.webhooks import REQUIRED_TOPICS

		result, register = self._run(REQUIRED_TOPICS)
		self.assertEqual(result, {"missing": []})
		register.assert_not_called()

	def test_only_the_missing_topic_is_registered(self):
		from shopify_integration.api.webhooks import REQUIRED_TOPICS

		result, register = self._run(tuple(t for t in REQUIRED_TOPICS if t != "orders/paid"))
		self.assertEqual(result["missing"], ["orders/paid"])
		self.assertEqual(register.call_args.kwargs["topics"], ("orders/paid",))

	def test_an_address_shopify_cannot_reach_is_not_registered_but_reported(self):
		result, register = self._run((), site="http://localhost:8000")
		register.assert_not_called()
		self.assertEqual(result["registered"], [])
		self.assertEqual(len(self.alerts_for("Shopify Store", self.store)), 1)


class TestAShipmentWithUnlinkedGoods(AlertCase):
	def test_unlinked_stock_items_are_named_and_others_are_not(self):
		from shopify_integration.outbound import fulfillment

		unlinked = fixture_item(f"ZZ-SHIP-{frappe.generate_hash(length=6)}", self.addCleanup, is_stock_item=1)
		service = fixture_item(f"ZZ-SVC-{frappe.generate_hash(length=6)}", self.addCleanup, is_stock_item=0)
		freight = fixture_item(f"ZZ-FRT-{frappe.generate_hash(length=6)}", self.addCleanup, is_stock_item=1)
		store_doc = frappe._dict({"name": self.store, "shipping_item": freight})

		real_get_all = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			if doctype == "Delivery Note Item":
				return [unlinked, service, freight]
			return real_get_all(doctype, *args, **kwargs)

		with patch.object(fulfillment.frappe, "get_all", side_effect=get_all):
			self.assertEqual(fulfillment.unlinked_goods("DN-ZZ", store_doc), [unlinked])

	def test_the_row_fails_visibly_and_alerts(self):
		from shopify_integration.exceptions import PartialFailure
		from shopify_integration.outbound import fulfillment

		note = frappe._dict({"docstatus": 1, "shopify_fulfillment_gid": "gid://shopify/Fulfillment/1"})
		note.get = lambda key, default=None: note[key] if key in note else default
		self.made.append(("Delivery Note", "DN-ZZ-1"))

		real_get_doc = frappe.get_doc

		def exists(doctype, *args, **kwargs):
			return doctype == "Delivery Note" or frappe.db.__class__.exists(
				frappe.db, doctype, *args, **kwargs
			)

		with (
			patch.object(fulfillment.ShopifyClient, "for_store"),
			patch.object(fulfillment.frappe.db, "exists", side_effect=exists),
			patch.object(
				fulfillment.frappe,
				"get_doc",
				side_effect=lambda *a, **k: note if a and a[0] == "Delivery Note" else real_get_doc(*a, **k),
			),
			patch.object(
				fulfillment, "shopify_order_for", return_value=(self.store, "gid://shopify/Order/1")
			),
			patch.object(fulfillment, "tracking_for", return_value=None),
			patch.object(
				fulfillment,
				"unlinked_goods",
				side_effect=lambda name, store_doc: ["ZZ-NO-LINK"] if name == "DN-ZZ-1" else [],
			),
			self.assertRaises(PartialFailure) as caught,
		):
			fulfillment.push_fulfillments(
				self.store,
				[
					{"name": "row-bad", "ref_docname": "DN-ZZ-1"},
					{"name": "row-good", "ref_docname": "DN-ZZ-2"},
				],
			)

		self.assertEqual(list(caught.exception.failures), ["row-bad"], "a good note failed with the bad one")
		failure = caught.exception.failures["row-bad"]
		self.assertIsInstance(failure, fulfillment.UnlinkedShipment)
		self.assertIn("ZZ-NO-LINK", str(failure))
		self.assertEqual(len(self.alerts_for("Delivery Note", "DN-ZZ-1")), 1)
