"""Each live show gets a Shopify collection of its own, made from ERPNext.

The internal tool calls this once per show and may well call it twice -- a timeout, a retry,
two people pressing the button -- so a handle that already exists must come back as the same
collection rather than a second one. And nothing made here may pass for a GST collection:
those carry the price overrides, and their membership follows each item's tax template.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.exceptions import ShopifyUserError
from shopify_integration.outbound import manual_collections
from shopify_integration.outbound.manual_collections import create_manual_collection, handle_from
from shopify_integration.tests.test_integration import a_test_store

NEW_GID = "gid://shopify/Collection/770001"
PUBLICATION = "gid://shopify/Publication/1"


class _Shop:
	def __init__(self, existing: dict | None = None, publish_fails: bool = False):
		self.existing = existing
		self.publish_fails = publish_fails
		self.calls: list[tuple[str, dict]] = []

	def kinds(self) -> list[str]:
		return [kind for kind, _ in self.calls]

	def execute(self, query, variables, cost_hint=0):
		if "collectionByIdentifier" in query:
			self.calls.append(("lookup", variables))
			return {"collectionByIdentifier": self.existing}
		if "collectionCreate(" in query:
			self.calls.append(("create", variables))
			made = variables["input"]
			return {
				"collectionCreate": {
					"collection": {"id": NEW_GID, "title": made["title"], "handle": made["handle"]},
					"userErrors": [],
				}
			}
		if "query publications" in query:
			return {
				"publications": {
					"nodes": [
						{
							"id": PUBLICATION,
							"catalog": {
								"title": "Online Store",
								"apps": {"nodes": [{"handle": "online_store"}]},
							},
						}
					]
				}
			}
		if "publishablePublish(" in query:
			if self.publish_fails:
				raise ShopifyUserError(
					"publishablePublish rejected the write: Access denied",
					user_errors=[{"field": ["id"], "message": "Access denied"}],
				)
			self.calls.append(("publish", variables))
			return {"publishablePublish": {"publishable": {}, "userErrors": []}}
		raise AssertionError(f"unexpected call: {query[:60]}")


class TestCreatingAShowCollection(FrappeTestCase):
	def setUp(self):
		self.store = a_test_store()
		self._forget_publication()
		self.addCleanup(self._forget_publication)

	@staticmethod
	def _forget_publication():
		if hasattr(frappe.local, "shopify_online_store_publication"):
			delattr(frappe.local, "shopify_online_store_publication")

	def _create(self, shop: _Shop, **kwargs) -> dict:
		kwargs.setdefault("store", self.store)
		with patch.object(manual_collections.ShopifyClient, "for_store", return_value=shop):
			return create_manual_collection(**kwargs)

	def test_it_makes_a_manual_collection_and_puts_it_on_the_online_store(self):
		shop = _Shop()
		result = self._create(shop, title="Live 21 Nov 2026 – Gold Zari", handle="live-2026-11-21-gold-zari")

		self.assertEqual(
			result,
			{
				"gid": NEW_GID,
				"handle": "live-2026-11-21-gold-zari",
				"title": "Live 21 Nov 2026 – Gold Zari",
				"created": True,
				"published": True,
			},
		)
		self.assertEqual(shop.kinds(), ["lookup", "create", "publish"])
		sent = shop.calls[1][1]["input"]
		self.assertNotIn("ruleSet", sent, "a collection with rules is automatic, not manual")
		self.assertEqual(shop.calls[2][1], {"id": NEW_GID, "input": [{"publicationId": PUBLICATION}]})

	def test_asking_again_returns_the_same_collection(self):
		existing = {
			"id": "gid://shopify/Collection/5",
			"title": "Live 21 Nov",
			"handle": "live-2026-11-21-gold",
			"ruleSet": None,
		}
		shop = _Shop(existing=existing)
		result = self._create(shop, title="Live 21 Nov 2026 – Gold", handle="live-2026-11-21-gold")

		self.assertFalse(result["created"])
		self.assertEqual(result["gid"], "gid://shopify/Collection/5")
		self.assertEqual(result["title"], "Live 21 Nov", "Shopify's own title, not the one asked for")
		self.assertNotIn("create", shop.kinds(), "a second collection was made for the same handle")
		self.assertIn("publish", shop.kinds(), "a retry has to repair a publish that failed before")

	def test_the_handle_is_made_from_the_title_when_none_is_given(self):
		shop = _Shop()
		result = self._create(shop, title="Live 21 Nov 2026 – Gold Zari")
		self.assertEqual(result["handle"], "live-21-nov-2026-gold-zari")
		self.assertEqual(handle_from("  Saree & Dupatta!! "), "saree-dupatta")

	def test_a_description_is_sent_as_escaped_paragraphs(self):
		shop = _Shop()
		self._create(shop, title="Live Show", handle="live-show", description="<b>Gold</b>\n\nSecond line")
		self.assertEqual(
			shop.calls[1][1]["input"]["descriptionHtml"], "<p>&lt;b&gt;Gold&lt;/b&gt;</p><p>Second line</p>"
		)

	def test_a_name_that_looks_like_a_gst_collection_is_refused(self):
		for kwargs in (
			{"title": "GST 5%"},
			{"title": "Live show", "handle": "gst-5"},
			{"title": "Live GST3 show"},
		):
			shop = _Shop()
			with self.subTest(**kwargs), self.assertRaises(frappe.ValidationError) as caught:
				self._create(shop, **kwargs)
			self.assertIn("GST tax collection", str(caught.exception))
			self.assertEqual(shop.calls, [], "nothing should have reached Shopify")

	def test_a_word_merely_containing_the_letters_is_not_refused(self):
		self.assertTrue(self._create(_Shop(), title="Angst and Gold", handle="angst-and-gold")["created"])

	def test_an_existing_tax_collection_is_refused(self):
		taxed = {
			"id": "gid://shopify/Collection/9",
			"title": "Five percent",
			"handle": "five",
			"ruleSet": None,
		}
		with patch.object(manual_collections, "tax_collection_map", return_value={"GST 5%": taxed["id"]}):
			with self.assertRaises(frappe.ValidationError) as caught:
				self._create(_Shop(existing=taxed), title="Five", handle="five")
		self.assertIn("GST tax collection", str(caught.exception))

	def test_an_automatic_collection_is_refused(self):
		smart = {
			"id": "gid://shopify/Collection/8",
			"title": "New In",
			"handle": "new-in",
			"ruleSet": {"appliedDisjunctively": False},
		}
		shop = _Shop(existing=smart)
		with self.assertRaises(frappe.ValidationError) as caught:
			self._create(shop, title="New In", handle="new-in")
		self.assertIn("automatic collection", str(caught.exception))
		self.assertNotIn("publish", shop.kinds())

	def test_bad_input_is_refused_before_shopify_is_asked(self):
		for kwargs, message in (
			({"title": "  "}, "Title is required"),
			({"title": "x" * 256}, "at most 255"),
			({"title": "Live", "handle": "Live Show"}, "lowercase letters"),
			({"title": "Live", "handle": "live--show"}, "lowercase letters"),
			({"title": "लाइव"}, "Give a handle"),
		):
			shop = _Shop()
			with self.subTest(message=message), self.assertRaises(frappe.ValidationError) as caught:
				self._create(shop, **kwargs)
			self.assertIn(message, str(caught.exception))
			self.assertEqual(shop.calls, [])

	def test_a_refused_publish_still_returns_the_collection(self):
		result = self._create(_Shop(publish_fails=True), title="Live Show", handle="live-show")
		self.assertTrue(result["created"])
		self.assertFalse(result["published"])
		self.assertEqual(result["gid"], NEW_GID)

	def test_only_catalogue_roles_may_call_it(self):
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user("Guest")
		shop = _Shop()
		with self.assertRaises(frappe.PermissionError):
			self._create(shop, title="Live Show", handle="live-show")
		self.assertEqual(shop.calls, [])

	def test_it_is_post_only(self):
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func.get(create_manual_collection), ["POST"]
		)

	def test_with_several_stores_it_must_be_told_which(self):
		with patch.object(manual_collections.frappe, "get_all", return_value=["Shop One", "Shop Two"]):
			with self.assertRaises(frappe.ValidationError) as caught:
				manual_collections._store_for(None)
		self.assertIn("pass store", str(caught.exception))

	def test_with_one_store_it_needs_no_telling(self):
		with patch.object(manual_collections.frappe, "get_all", return_value=["Shop One"]):
			self.assertEqual(manual_collections._store_for(None), "Shop One")

	def test_a_store_that_does_not_exist_is_named(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			manual_collections._store_for("No Such Shop ZZ")
		self.assertIn("does not exist", str(caught.exception))
