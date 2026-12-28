"""A design whose variants do not all use the same attributes still goes on the shop.

STOITEM202607458 has Dark Purple in three design numbers and four other colours with a colour
alone. The product got both options, Shopify refused the four colours for naming only one --
and with them the whole batch -- and an empty product was left behind at 0.00.

A variant with no value is sent as "Standard", on Shopify only. ERPNext's attributes are
never touched, and the echo coming back must not write the stand-in in.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.catalogue.spelling import MISSING_OPTION_VALUE
from shopify_integration.exceptions import PartialFailure
from shopify_integration.outbound.content import ContentError
from shopify_integration.tests.fake_shopify import SIZE_ATTRIBUTE, ShopCase

SHADE = "ZZ Mixed Shade"
DESIGN = "ZZ Design Number"

#: The live design's shape: one colour in three designs, the rest in none.
MIXED = [
	{SHADE: "Dark Purple", DESIGN: "1"},
	{SHADE: "Dark Purple", DESIGN: "2"},
	{SHADE: "Dark Purple", DESIGN: "3"},
	{SHADE: "Maroon"},
	{SHADE: "Rust"},
]


def _child(code: str, *pairs: tuple[str, str]) -> dict:
	return {
		"item_code": code,
		"values": [frappe._dict(attribute=a, attribute_value=v) for a, v in pairs],
	}


class TestFillingTheGaps(FrappeTestCase):
	"""No database, no Shopify: what is worked out before anything is sent."""

	def test_a_variant_without_an_attribute_gets_the_stand_in(self):
		from shopify_integration.outbound.product import _options_from, _with_every_option

		filled = _with_every_option(
			[_child("A", (SHADE, "Dark Purple"), (DESIGN, "1")), _child("B", (SHADE, "Maroon"))]
		)

		b = {row.attribute: row.attribute_value for row in filled[1]["values"]}
		self.assertEqual(b, {SHADE: "Maroon", DESIGN: MISSING_OPTION_VALUE})
		options = {o["name"]: [v["name"] for v in o["values"]] for o in _options_from(filled)}
		self.assertEqual(options, {SHADE: ["Dark Purple", "Maroon"], DESIGN: ["1", MISSING_OPTION_VALUE]})

	def test_variants_that_agree_come_back_exactly_as_they_went_in(self):
		"""382 products are live. Theirs must not change by a byte."""
		from shopify_integration.outbound.product import _with_every_option

		children = [
			_child("A", (SHADE, "Maroon"), (SIZE_ATTRIBUTE, "M")),
			_child("B", (SHADE, "Rust"), (SIZE_ATTRIBUTE, "XL")),
		]
		filled = _with_every_option(children)

		self.assertEqual(filled, children)
		self.assertTrue(all(a is b for a, b in zip(filled, children, strict=True)))

	def test_an_empty_value_counts_as_missing(self):
		from shopify_integration.outbound.product import _with_every_option

		filled = _with_every_option(
			[_child("A", (SHADE, "Maroon"), (DESIGN, "1")), _child("B", (SHADE, "Rust"), (DESIGN, " "))]
		)
		named = [
			(row.attribute, row.attribute_value) for row in filled[1]["values"] if row.attribute_value.strip()
		]
		self.assertEqual(sorted(named), [(DESIGN, MISSING_OPTION_VALUE), (SHADE, "Rust")])

	def test_the_erpnext_rows_are_not_changed(self):
		from shopify_integration.outbound.product import _with_every_option

		b = _child("B", (SHADE, "Maroon"))
		_with_every_option([_child("A", (SHADE, "Dark Purple"), (DESIGN, "1")), b])
		self.assertEqual(len(b["values"]), 1)

	def test_designs_that_differ_only_by_a_missing_value_are_distinct(self):
		from shopify_integration.outbound.product import _assert_distinct_options, _with_every_option

		_assert_distinct_options(
			"T",
			_with_every_option(
				[_child("A", (SHADE, "Maroon"), (DESIGN, "1")), _child("B", (SHADE, "Maroon"))]
			),
		)

	def test_a_real_standard_beside_a_missing_one_is_refused_by_name(self):
		"""Both would be Maroon / Standard on Shopify: one combination twice."""
		from shopify_integration.outbound.product import _assert_distinct_options, _with_every_option

		with self.assertRaises(ContentError) as caught:
			_assert_distinct_options(
				"T",
				_with_every_option(
					[_child("A", (SHADE, "Maroon"), (DESIGN, "Standard")), _child("B", (SHADE, "Maroon"))]
				),
			)
		message = str(caught.exception)
		self.assertIn("A (", message)
		self.assertIn("B (", message)
		self.assertIn(f"B ({SHADE} 'Maroon')", message, "the stand-in is not presented as ERPNext's")

	def test_the_echo_drops_the_stand_in_only_where_the_item_has_no_value(self):
		from shopify_integration.catalogue.mapping import _without_stand_ins

		item = frappe._dict(attributes=[frappe._dict(attribute="Size", attribute_value="Standard")])
		self.assertEqual(
			_without_stand_ins(item, [("Size", "Standard"), (DESIGN, "Standard"), (SHADE, "Maroon")]),
			[("Size", "Standard"), (SHADE, "Maroon")],
		)


class MixedCase(ShopCase):
	def design_values(self, variant: str) -> list[str]:
		return frappe.get_all(
			"Item Variant Attribute",
			filters={"parent": variant, "attribute": DESIGN},
			pluck="attribute_value",
		)

	def selected(self, variant: str) -> dict[str, str]:
		gid = self.link(variant).variant_gid
		shopify = next(v for v in self.shop.only_product()["variants"] if v["id"] == gid)
		return {o["name"]: o["value"] for o in shopify["selectedOptions"]}

	def sold(self) -> list[dict]:
		return [v for v in self.shop.only_product()["variants"] if v.get("sku")]


class TestPublishingAMixedDesign(MixedCase):
	def test_every_colour_goes_on_one_live_product(self):
		template, variants = self.template(MIXED)
		self.drain(template)

		product = self.shop.only_product()
		self.assertEqual(product["status"], "ACTIVE")
		self.assertTrue(product["published"])
		self.assertEqual(sorted(v["sku"] for v in self.sold()), sorted(variants))
		self.assertEqual(
			{o["name"]: o["values"] for o in product["options"]},
			{SHADE: ["Dark Purple", "Maroon", "Rust"], DESIGN: ["1", "2", "3", MISSING_OPTION_VALUE]},
		)
		self.assertEqual(self.selected(variants[1]), {SHADE: "Dark Purple", DESIGN: "2"})
		self.assertEqual(self.selected(variants[3]), {SHADE: "Maroon", DESIGN: MISSING_OPTION_VALUE})
		for variant in variants:
			self.assertTrue(self.link(variant).variant_gid, f"{variant} was not linked")

		self.assertEqual(self.design_values(variants[3]), [], "the stand-in was written into ERPNext")
		self.assertEqual(self.design_values(variants[0]), ["1"])

	def test_a_design_that_agrees_sends_no_stand_in(self):
		template, _ = self.template(
			[{SHADE: "Maroon", SIZE_ATTRIBUTE: "M"}, {SHADE: "Rust", SIZE_ATTRIBUTE: "XL"}]
		)
		self.drain(template)

		sent = [
			value["name"]
			for op, variables in self.shop.calls
			if op == "productVariantsBulkCreate"
			for variant in variables["variants"]
			for value in variant["optionValues"]
		]
		self.assertNotIn(MISSING_OPTION_VALUE, sent)
		self.assertEqual(len(self.sold()), 2)

	def test_a_colour_added_later_without_the_attribute_joins_the_product(self):
		from shopify_integration.tests.test_integration import with_hsn

		template, _ = self.template(MIXED[:4])
		self.drain(template)
		self.attribute_value(SHADE, "Rust")

		variant = frappe.new_doc("Item")
		variant.item_code = variant.item_name = f"{template}-later"
		variant.item_group = frappe.db.get_value("Item", template, "item_group")
		variant.stock_uom = "Nos"
		variant.is_stock_item = 1
		variant.variant_of = template
		variant.append("attributes", {"attribute": SHADE, "attribute_value": "Rust"})
		with_hsn(variant)
		variant.insert(ignore_permissions=True)
		frappe.db.commit()
		self._delete_later("Item", variant.name)

		self.drain(variant.name)

		self.assertEqual(self.selected(variant.name), {SHADE: "Rust", DESIGN: MISSING_OPTION_VALUE})
		self.assertEqual(len(self.sold()), 5)
		self.assertEqual(self.design_values(variant.name), [])


class TestTheShellLeftBehindIsFinished(MixedCase):
	def test_the_next_save_completes_the_product_the_old_code_left_empty(self):
		"""Live today: the product exists with both options and nothing to sell."""
		from shopify_integration.outbound import product as product_module

		template, variants = self.template(MIXED)
		with (
			patch.object(product_module, "_with_every_option", side_effect=lambda children: children),
			self.assertRaises(PartialFailure),
		):
			self.drain(template)
		self.assertEqual(self.sold(), [], "the old code's refusal is what this reproduces")
		# As the old code left it on the live shop.
		self.shop.only_product()["status"] = "ACTIVE"

		self.requeue(template)
		self.drain(template)

		product = self.shop.only_product()
		self.assertEqual(sorted(v["sku"] for v in self.sold()), sorted(variants))
		self.assertEqual(len(product["variants"]), len(variants), "the placeholder is gone")
		self.assertEqual(product["status"], "ACTIVE")
		self.assertTrue(product["published"])
		self.assertEqual(self.shop.count("productCreate"), 1, "finished, not made again")


class TestAFailedBatchIsNotLeftLive(MixedCase):
	def test_a_template_whose_variants_are_refused_stays_draft_until_finished(self):
		template, variants = self.template(
			[{SHADE: "Maroon", SIZE_ATTRIBUTE: "M"}, {SHADE: "Rust", SIZE_ATTRIBUTE: "XL"}]
		)
		self.shop.refuse["productVariantsBulkCreate"] = 1

		with self.assertRaises(PartialFailure):
			self.drain(template)

		product = self.shop.only_product()
		self.assertEqual(product["status"], "DRAFT", "an empty product was left ACTIVE at 0.00")
		self.assertFalse(product["published"])

		self.requeue(template)
		self.drain(template)

		product = self.shop.only_product()
		self.assertEqual(sorted(v["sku"] for v in self.sold()), sorted(variants))
		self.assertEqual(product["status"], "ACTIVE")
		self.assertTrue(product["published"])

	def test_a_plain_item_whose_price_is_refused_stays_draft_too(self):
		item = self.plain()
		self.shop.refuse["productVariantsBulkUpdate"] = 1

		with self.assertRaises(PartialFailure):
			self.drain(item)

		product = self.shop.only_product()
		self.assertEqual(product["status"], "DRAFT")
		self.assertFalse(product["published"])

		self.requeue(item)
		self.drain(item)
		self.assertEqual(self.shop.only_product()["status"], "ACTIVE")
		self.assertTrue(self.shop.only_product()["published"])


class TestTheEchoComesBack(MixedCase):
	def _echo_back(self, template: str) -> dict:
		from shopify_integration.catalogue import mapping

		result = mapping.write_product_mapping(self.store, self.shop.echo(self.shop.only_product()["id"]))
		frappe.db.commit()
		self.assertEqual(result["template"], template)
		return result

	def test_the_stand_in_is_not_written_into_erpnext(self):
		"""A variant with no stock history would otherwise have "Standard" saved onto it."""
		template, variants = self.template(MIXED)
		self.drain(template)

		result = self._echo_back(template)

		self.assertFalse(result.get("warnings"), result.get("warnings"))
		self.assertEqual(self.design_values(variants[3]), [])
		self.assertEqual(self.design_values(variants[4]), [])
		self.assertEqual(self.design_values(variants[0]), ["1"])
		self.assertNotIn(
			MISSING_OPTION_VALUE,
			frappe.get_all("Item Attribute Value", filters={"parent": DESIGN}, pluck="attribute_value"),
			"the stand-in was added to the Item Attribute",
		)

	def test_a_stocked_variant_does_not_warn_on_every_update(self):
		from shopify_integration.catalogue import mapping

		template, _ = self.template(MIXED)
		self.drain(template)

		with patch.object(mapping, "_has_stock_history", return_value=True):
			result = self._echo_back(template)

		self.assertFalse(result.get("warnings"), result.get("warnings"))
