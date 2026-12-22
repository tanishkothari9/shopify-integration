"""Colours and product types reach the website spelt properly, and ERPNext keeps its own.

The shop's values were typed by hand over years -- MAHEROON, Bottel Green, PLAZO SET, values
with trailing spaces. They are corrected on the way out only. The traps are on the way back:
Shopify echoes every product with the corrected words, and those must be recognised as what
ERPNext already has, never added as a new colour or a new Item Group.
"""

from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.catalogue.spelling import (
	erpnext_attribute_value,
	shopify_option_value,
	shopify_product_type,
)
from shopify_integration.exceptions import PartialFailure
from shopify_integration.tests.fake_shopify import SIZE_ATTRIBUTE, ShopCase


class TestTheWords(FrappeTestCase):
	def test_the_shops_misspelt_colours(self):
		for typed, shown in {
			"MAHEROON": "Maroon",
			"DARK MAHAROON": "Dark Maroon",
			"DARK PURRLE": "Dark Purple",
			"Bottel Green": "Bottle Green",
			"Lemmon Yellow": "Lemon Yellow",
			"Light Musturd": "Light Mustard",
			"CHIKU COLOUR": "Chiku",
			"BLUE &GREY": "Blue & Grey",
			"MOF": "Mauve",
		}.items():
			self.assertEqual(shopify_option_value("Colour", typed), shown, typed)

	def test_everything_else_is_trimmed_and_title_cased(self):
		self.assertEqual(shopify_option_value("Colour", "DARK GREEN "), "Dark Green")
		self.assertEqual(shopify_option_value("Colour", "  light   green"), "Light Green")

	def test_the_shops_own_colour_words_are_left_as_they_are(self):
		for word in ("Gajri", "Aboli", "Firozi", "Rama Green"):
			self.assertEqual(shopify_option_value("Colour", word), word)

	def test_only_the_colour_attribute_is_corrected(self):
		for attribute in ("Size", "Size Num", "Bangle Size", "Design Number", SIZE_ATTRIBUTE):
			for value in ("XL", "XXL", "3XL", "MAHEROON"):
				self.assertEqual(shopify_option_value(attribute, value), value)
		self.assertEqual(shopify_option_value("Size", " XL "), "XL", "trimmed, nothing more")

	def test_product_types(self):
		for group, shown in {
			"SAREE": "Saree",
			"ONE PEICE": "One Piece",
			"TWO PEICE": "Two Piece",
			"THREE PEICE": "Three Piece",
			"LONG ONE PEICE": "Long One Piece",
			"PLAZO SET": "Palazzo Set",
			"SARARA SET": "Sharara Set",
			"LAHANGA ODHNA": "Lehenga Odhna",
			"CO-ORD SET": "Co-ord Set",
			"PAINT SET": "Pant Set",
			"KURTI ": "Kurti",
		}.items():
			self.assertEqual(shopify_product_type(group), shown, group)

	def test_saree_stays_exactly_saree(self):
		"""The store's smart collections match on it."""
		self.assertEqual(shopify_product_type("SAREE"), "Saree")
		self.assertEqual(shopify_product_type("Saree"), "Saree")

	def test_shopifys_word_finds_the_erpnext_value(self):
		existing = ["MAHEROON", "Bottel Green", "Bottle Green", "Gajri"]
		self.assertEqual(erpnext_attribute_value("Colour", "Maroon", existing), "MAHEROON")
		self.assertEqual(erpnext_attribute_value("Colour", "Bottle Green", existing), "Bottle Green")
		self.assertEqual(erpnext_attribute_value("Colour", "Gajri", existing), "Gajri")
		self.assertIsNone(erpnext_attribute_value("Colour", "Teal", existing))


class TestWhatIsSent(ShopCase):
	def test_colours_and_type_go_out_corrected_and_erpnext_is_untouched(self):
		group = self.item_group("ZZ PLAZO SET")
		template, variants = self.template(
			[
				{"Colour": "MAHEROON", SIZE_ATTRIBUTE: "M"},
				{"Colour": "DARK GREEN ", SIZE_ATTRIBUTE: "XL"},
			],
			item_group=group,
		)
		self.drain(template)

		product = self.shop.only_product()
		self.assertEqual(product["productType"], "Zz Plazo Set")
		colour = next(o for o in product["options"] if o["name"] == "Colour")
		self.assertEqual(colour["values"], ["Maroon", "Dark Green"])
		sizes = next(o for o in product["options"] if o["name"] == SIZE_ATTRIBUTE)
		self.assertEqual(sizes["values"], ["M", "XL"], "sizes are sent exactly as typed")
		sent = sorted(o["value"] for v in product["variants"] for o in v["selectedOptions"])
		self.assertEqual(sent, ["Dark Green", "M", "Maroon", "XL"])

		self.assertEqual(
			frappe.db.get_value(
				"Item Variant Attribute", {"parent": variants[0], "attribute": "Colour"}, "attribute_value"
			),
			"MAHEROON",
			"ERPNext keeps its own spelling",
		)

	def test_the_type_follows_the_item_group_on_later_saves(self):
		"""Sent only at creation before, so moving an item to another group never reached Shopify."""
		item = self.plain()
		self.drain(item)
		self.save(item, item_group=self.item_group("ZZ ONE PEICE"))
		self.drain(item)
		self.assertEqual(self.shop.only_product()["productType"], "Zz One Peice")


class TestColoursThatCollide(ShopCase):
	def test_two_variants_that_become_the_same_are_refused_by_name(self):
		template, variants = self.template(
			[
				{"Colour": "Bottel Green", SIZE_ATTRIBUTE: "M"},
				{"Colour": "Bottle Green", SIZE_ATTRIBUTE: "M"},
			]
		)
		with self.assertRaises(PartialFailure) as caught:
			self.drain(template)

		message = str(next(iter(caught.exception.failures.values())))
		self.assertIn(variants[0], message)
		self.assertIn(variants[1], message)
		self.assertIn("Bottle Green", message)
		self.assertEqual(self.shop.products, {}, "nothing is sent for a design that would lose a colour")

	def test_the_same_colour_in_different_sizes_is_one_option(self):
		template, _ = self.template(
			[
				{"Colour": "Bottel Green", SIZE_ATTRIBUTE: "M"},
				{"Colour": "Bottle Green", SIZE_ATTRIBUTE: "XL"},
			]
		)
		self.drain(template)

		product = self.shop.only_product()
		colour = next(o for o in product["options"] if o["name"] == "Colour")
		self.assertEqual(colour["values"], ["Bottle Green"])
		self.assertEqual(len([v for v in product["variants"] if v.get("sku")]), 2, "both are sold")


class TestTheEchoComesBack(ShopCase):
	def test_shopifys_spelling_adds_no_colour_and_no_item_group(self):
		from shopify_integration.catalogue import mapping

		group = self.item_group("ZZ PLAZO SET")
		template, variants = self.template(
			[{"Colour": "MAHEROON", SIZE_ATTRIBUTE: "M"}, {"Colour": "DARK GREEN ", SIZE_ATTRIBUTE: "XL"}],
			item_group=group,
		)
		self.drain(template)
		colours_before = sorted(
			frappe.get_all("Item Attribute Value", filters={"parent": "Colour"}, pluck="attribute_value")
		)
		groups_before = frappe.db.count("Item Group")

		echo = self.shop.echo(self.shop.only_product()["id"])
		self.assertEqual(echo["productType"], "Zz Plazo Set")
		result = mapping.write_product_mapping(self.store, echo)
		frappe.db.commit()

		self.assertEqual(result["template"], template, "the echo was not recognised as this design")
		self.assertEqual(
			sorted(
				frappe.get_all("Item Attribute Value", filters={"parent": "Colour"}, pluck="attribute_value")
			),
			colours_before,
			"Shopify's spelling was added to ERPNext as a new colour",
		)
		self.assertEqual(frappe.db.count("Item Group"), groups_before, "a new Item Group was made")
		self.assertEqual(
			frappe.db.get_value(
				"Item Variant Attribute", {"parent": variants[0], "attribute": "Colour"}, "attribute_value"
			),
			"MAHEROON",
		)
		self.assertEqual(frappe.db.get_value("Item", template, "item_group"), group, "the item was moved")

	def test_the_product_type_maps_back_to_its_group(self):
		from shopify_integration.catalogue.mapping import item_group_for

		group = self.item_group("ZZ SARARA SET")
		before = frappe.db.count("Item Group")
		self.assertEqual(item_group_for({"productType": "Zz Sarara Set"}), group)
		self.assertEqual(frappe.db.count("Item Group"), before)

	def test_a_value_shopify_spells_differently_is_not_added_again(self):
		from shopify_integration.catalogue.mapping import ensure_attribute_value

		if "Maroon" in frappe.get_all(
			"Item Attribute Value", filters={"parent": "Colour"}, pluck="attribute_value"
		):
			self.skipTest("this site already sells a colour called Maroon")
		self.attribute_value("Colour", "MAHEROON")
		self.assertEqual(ensure_attribute_value("Colour", "Maroon"), "MAHEROON")
		self.assertNotIn(
			"Maroon",
			frappe.get_all("Item Attribute Value", filters={"parent": "Colour"}, pluck="attribute_value"),
		)
