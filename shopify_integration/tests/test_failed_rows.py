"""A Failed queue row must be able to run again.

The live store had 38 Failed rows from 1-5 October -- five that failed only because the
store was switched off, 33 collection rows from a GraphQL type error long since fixed. Once
a row was Failed nothing ever ran it again, so every one of them was work lost for good.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.sync import engine
from shopify_integration.sync.engine import _disabled_marker, retry_failed_rows


class FailedRowCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from shopify_integration.tests.test_integration import SECRET_A, make_store

		cls.store = make_store("Test Store A", "test-a.myshopify.com", SECRET_A)
		cls.item = cls._linked_item()
		frappe.db.commit()

	@classmethod
	def _linked_item(cls):
		from shopify_integration.tests.test_integration import with_hsn

		doc = frappe.new_doc("Item")
		doc.item_code = doc.item_name = f"ZZ-FAILED-{frappe.generate_hash(length=5).upper()}"
		doc.item_group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		doc.stock_uom = "Nos"
		with_hsn(doc)
		doc.flags.ignore_mandatory = True
		doc.insert(ignore_permissions=True)
		link = frappe.new_doc("Shopify Item Link")
		link.store, link.item_code = cls.store, doc.name
		link.product_gid = f"gid://shopify/Product/{doc.name}"
		link.variant_gid = f"gid://shopify/ProductVariant/{doc.name}"
		link.insert(ignore_permissions=True)
		return doc.name

	def setUp(self):
		# Registered first so it runs last, after the rollback: `retry_failed_rows` commits,
		# and a store left switched off would break every later test that shares it.
		enabled = frappe.db.get_value("Shopify Store", self.store, "enabled")
		self.addCleanup(self._restore_enabled, enabled)
		frappe.db.sql(
			"DELETE FROM `tabShopify Sync Queue` WHERE store = %s AND ref_docname LIKE 'ZZ-%%'", self.store
		)
		self.addCleanup(frappe.db.rollback)
		self.drain = patch.object(engine, "schedule_drain")
		self.drain.start()
		self.addCleanup(self.drain.stop)

	def _restore_enabled(self, enabled):
		frappe.db.set_value("Shopify Store", self.store, "enabled", enabled)
		frappe.db.commit()

	def _failed(self, error, operation="collection", item=None, state="Failed"):
		item = item or self.item
		doc = frappe.new_doc("Shopify Sync Queue")
		doc.store, doc.operation = self.store, operation
		doc.dedupe_key = f"{operation}:{self.store}:{item}:{frappe.generate_hash(length=4)}"
		doc.ref_doctype, doc.ref_docname = "Item", item
		doc.state, doc.attempts, doc.last_error = state, 5, error
		doc.next_attempt_at = frappe.utils.now_datetime()
		doc.insert(ignore_permissions=True)
		return doc

	def state(self, name):
		return frappe.db.get_value(
			"Shopify Sync Queue", name, ["state", "attempts", "last_error"], as_dict=True
		)


class TestRetryingFailedRows(FailedRowCase):
	def test_a_row_failed_by_a_since_fixed_bug_runs_again(self):
		row = self._failed("Variable $product of type ProductInput! ... expected ProductUpdateInput!")
		result = retry_failed_rows(self.store)

		self.assertEqual(result["retried"], 1)
		after = self.state(row.name)
		self.assertEqual((after.state, after.attempts), ("Pending", 0))
		self.assertIn("Retried after", after.last_error, "the reason it failed should be kept")

	def test_a_row_whose_item_is_gone_is_cleared_not_retried(self):
		row = self._failed("whatever", item="ZZ-DELETED-LONG-AGO")
		result = retry_failed_rows(self.store)

		self.assertEqual(result["cleared"], 1)
		after = self.state(row.name)
		self.assertEqual(after.state, "Done")
		self.assertIn("no longer exists", after.last_error)

	def test_a_row_for_an_item_no_longer_on_the_store_is_cleared(self):
		from shopify_integration.tests.test_integration import with_hsn

		doc = frappe.new_doc("Item")
		doc.item_code = doc.item_name = f"ZZ-UNLINKED-{frappe.generate_hash(length=5).upper()}"
		doc.item_group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		doc.stock_uom = "Nos"
		with_hsn(doc)
		doc.flags.ignore_mandatory = True
		doc.insert(ignore_permissions=True)

		row = self._failed("whatever", operation="price", item=doc.name)
		self.assertEqual(retry_failed_rows(self.store)["cleared"], 1)
		self.assertEqual(self.state(row.name).state, "Done")

	def test_a_row_already_covered_by_a_newer_one_is_superseded(self):
		row = self._failed("whatever")
		newer = frappe.new_doc("Shopify Sync Queue")
		newer.store, newer.operation, newer.dedupe_key = self.store, "collection", row.dedupe_key
		newer.ref_doctype, newer.ref_docname, newer.state = "Item", self.item, "Pending"
		newer.attempts, newer.next_attempt_at = 0, frappe.utils.now_datetime()
		newer.insert(ignore_permissions=True)

		result = retry_failed_rows(self.store)
		self.assertEqual(result["superseded"], 1)
		self.assertEqual(self.state(row.name).state, "Done")
		self.assertEqual(self.state(newer.name).state, "Pending")

	def test_a_drain_is_asked_for_when_something_was_queued(self):
		self._failed("whatever")
		retry_failed_rows(self.store)
		engine.schedule_drain.assert_called_with(self.store)


class TestSwitchingTheStoreBackOn(FailedRowCase):
	def test_only_the_rows_that_failed_because_it_was_off_are_requeued(self):
		off = self._failed(f"ShopifyConfigurationError: {_disabled_marker(self.store)}", operation="price")
		other = self._failed("ShopifyUserError: something else entirely")

		result = retry_failed_rows(self.store, only_store_disabled=True)

		self.assertEqual(result["retried"], 1)
		self.assertEqual(self.state(off.name).state, "Pending")
		self.assertEqual(self.state(other.name).state, "Failed", "a real failure is a person's call")

	def test_switching_it_on_asks_for_that_retry(self):
		frappe.db.set_value("Shopify Store", self.store, "enabled", 0)
		doc = frappe.get_doc("Shopify Store", self.store)
		doc.enabled = 1
		with patch.object(frappe, "enqueue") as enqueue:
			doc.save(ignore_permissions=True)

		retried = [c for c in enqueue.call_args_list if c.args and c.args[0].endswith("retry_failed_rows")]
		self.assertEqual(len(retried), 1)
		self.assertTrue(retried[0].kwargs["only_store_disabled"])

	def test_switching_it_off_does_not(self):
		frappe.db.set_value("Shopify Store", self.store, "enabled", 1)
		doc = frappe.get_doc("Shopify Store", self.store)
		doc.enabled = 0
		with patch.object(frappe, "enqueue") as enqueue:
			doc.save(ignore_permissions=True)

		self.assertFalse(
			[c for c in enqueue.call_args_list if c.args and c.args[0].endswith("retry_failed_rows")]
		)

	def test_the_marker_is_the_clients_own_wording(self):
		"""If the client's message ever changes, this fails instead of the retry matching nothing."""
		from shopify_integration.api.client import credentials_for_store
		from shopify_integration.exceptions import ShopifyConfigurationError

		frappe.db.set_value("Shopify Store", self.store, "enabled", 0)
		with self.assertRaises(ShopifyConfigurationError) as caught:
			credentials_for_store(self.store)
		self.assertIn(_disabled_marker(self.store), str(caught.exception))
