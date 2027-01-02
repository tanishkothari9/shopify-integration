"""Every piece weighs 1 kg on Shopify, so checkout charges shipping by the piece.

The owner charges shipping as ERPNext does: 100 for one piece, 50 more for each after, at
most 500. Shopify's rates can only count weight, and every variant weighed 0. So each piece
is sent as exactly 1 kg -- whatever ERPNext holds, since a 0.3 kg saree would otherwise make
three of them one piece's shipping -- and ERPNext's own weights are never touched.
"""

from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.outbound.piece_weight import PIECE_WEIGHT, set_piece_weights
from shopify_integration.tests.fake_shopify import SIZE_ATTRIBUTE, ShopCase

SHADE = "ZZ Weight Shade"
ONE_KG = {"weight": PIECE_WEIGHT}


class WeightCase(ShopCase):
	def sent_measurements(self, op: str) -> list[dict]:
		return [
			variant["inventoryItem"].get("measurement")
			for name, variables in self.shop.calls
			if name == op
			for variant in variables["variants"]
			if "inventoryItem" in variant
		]

	def weighed_nothing_yet(self) -> None:
		"""As the live shop is today: every piece at 0."""
		for product in self.shop.products.values():
			for variant in product["variants"]:
				variant["inventoryItem"].pop("measurement", None)

	def weight_on_shopify(self, item: str) -> dict | None:
		link = frappe.db.get_value(
			"Shopify Item Link", {"store": self.store, "item_code": item}, "inventory_item_gid"
		)
		return (self.shop.inventory_item(link) or {}).get("measurement")


class TestNewPiecesCarryTheWeight(WeightCase):
	def test_every_colour_of_a_design_goes_up_at_1_kg(self):
		template, variants = self.template([{SHADE: "Maroon"}, {SHADE: "Rust"}])
		self.drain(template)

		self.assertEqual(self.sent_measurements("productVariantsBulkCreate"), [ONE_KG, ONE_KG])
		for variant in variants:
			self.assertEqual(self.weight_on_shopify(variant), ONE_KG)

	def test_a_single_item_goes_up_at_1_kg(self):
		item = self.plain()
		self.drain(item)

		self.assertEqual(self.sent_measurements("productVariantsBulkUpdate"), [ONE_KG])

	def test_a_colour_added_later_goes_up_at_1_kg(self):
		from shopify_integration.tests.test_integration import with_hsn

		template, _ = self.template([{SHADE: "Maroon"}])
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

		self.assertEqual(self.weight_on_shopify(variant.name), ONE_KG)

	def test_erpnexts_own_weight_is_not_sent_and_not_changed(self):
		"""Three 0.3 kg sarees must still be three pieces of shipping."""
		template, variants = self.template([{SHADE: "Maroon", SIZE_ATTRIBUTE: "M"}])
		frappe.db.set_value("Item", variants[0], {"weight_per_unit": 0.3, "weight_uom": "Kg"})
		frappe.db.commit()

		self.drain(template)

		self.assertEqual(self.weight_on_shopify(variants[0]), ONE_KG)
		self.assertEqual(frappe.db.get_value("Item", variants[0], "weight_per_unit"), 0.3)


class TestThePiecesAlreadyOnShopify(WeightCase):
	def setUp(self):
		super().setUp()
		self.design, self.colours = self.template([{SHADE: "Maroon"}, {SHADE: "Rust"}, {SHADE: "Black"}])
		self.drain(self.design)
		self.weighed_nothing_yet()
		self.shop.calls.clear()
		self.modified = {
			code: frappe.db.get_value("Item", code, "modified") for code in [self.design, *self.colours]
		}

	def mine(self, result: dict) -> dict:
		"""The result for this test's own colours. The shared test store keeps links other
		suites left behind, which this shop has never heard of."""

		def code(entry):
			return entry if isinstance(entry, str) else entry["item_code"]

		return {
			key: [entry for entry in result[key] if code(entry) in self.colours]
			for key in ("to_set", "done", "skipped", "failed")
		}

	def counts(self, result: dict) -> dict:
		return {key: len(entries) for key, entries in self.mine(result).items()}

	def writes(self) -> list[str]:
		return [name for name, _ in self.shop.calls if name != "inventoryItemWeights"]

	def test_the_dry_run_only_counts(self):
		result = set_piece_weights(self.store)

		self.assertEqual(self.counts(result), {"to_set": 3, "done": 0, "skipped": 0, "failed": 0})
		self.assertEqual(self.writes(), [], "a dry run wrote to Shopify")
		for colour in self.colours:
			self.assertIsNone(self.weight_on_shopify(colour))

	def test_applying_it_sets_the_weight_and_nothing_else(self):
		result = set_piece_weights(self.store, apply=True)

		self.assertEqual(self.counts(result), {"to_set": 0, "done": 3, "skipped": 0, "failed": 0})
		for colour in self.colours:
			self.assertEqual(self.weight_on_shopify(colour), ONE_KG)
		self.assertEqual(set(self.writes()), {"inventoryItemUpdate"})
		for name, variables in self.shop.calls:
			if name == "inventoryItemUpdate":
				self.assertEqual(variables["input"], {"measurement": ONE_KG}, "more than the weight was sent")
		for code, modified in self.modified.items():
			self.assertEqual(frappe.db.get_value("Item", code, "modified"), modified, f"{code} was saved")

	def test_running_it_twice_changes_nothing_the_second_time(self):
		set_piece_weights(self.store, apply=True)
		self.shop.calls.clear()

		result = set_piece_weights(self.store, apply=True)

		self.assertEqual(self.counts(result), {"to_set": 0, "done": 0, "skipped": 3, "failed": 0})
		self.assertEqual(self.writes(), [])

	def test_a_weight_somebody_set_is_left_alone_and_listed(self):
		link = frappe.db.get_value(
			"Shopify Item Link", {"store": self.store, "item_code": self.colours[1]}, "inventory_item_gid"
		)
		self.shop.inventory_item(link)["measurement"] = {"weight": {"unit": "GRAMS", "value": 450.0}}

		result = set_piece_weights(self.store, apply=True)

		self.assertEqual(self.counts(result)["done"], 2)
		self.assertEqual(
			self.mine(result)["skipped"], [{"item_code": self.colours[1], "weight": "450.0 GRAMS"}]
		)
		self.assertEqual(self.shop.inventory_item(link)["measurement"]["weight"]["value"], 450.0)

	def test_one_refused_piece_does_not_stop_the_rest(self):
		self.shop.refuse["inventoryItemUpdate"] = 1

		result = set_piece_weights(self.store, apply=True)

		self.assertEqual(self.counts(result)["done"], 2)
		self.assertEqual(len(self.mine(result)["failed"]), 1)
		self.assertIn("rejected", self.mine(result)["failed"][0]["reason"])

	def test_a_piece_no_longer_on_shopify_is_reported_not_written(self):
		frappe.db.set_value(
			"Shopify Item Link",
			{"store": self.store, "item_code": self.colours[2]},
			"inventory_item_gid",
			"gid://shopify/InventoryItem/gone",
		)
		frappe.db.commit()

		result = set_piece_weights(self.store, apply=True)

		self.assertEqual(
			self.mine(result)["failed"], [{"item_code": self.colours[2], "reason": "not on Shopify"}]
		)
		self.assertEqual(self.counts(result)["done"], 2)


class TestItNeverStartsByItself(FrappeTestCase):
	def test_nothing_scheduled_or_hooked_runs_it(self):
		from shopify_integration import hooks

		wired = repr({name: getattr(hooks, name) for name in dir(hooks) if not name.startswith("_")})
		self.assertNotIn("piece_weight", wired)

	def test_it_is_a_bench_command(self):
		from shopify_integration.commands import commands

		self.assertIn("shopify-set-piece-weights", [command.name for command in commands])


class TestTheWeightComingBack(WeightCase):
	def test_the_1_kg_is_not_written_into_erpnext(self):
		from shopify_integration.catalogue import mapping

		template, variants = self.template([{SHADE: "Maroon"}, {SHADE: "Rust"}])
		frappe.db.set_value("Item", variants[1], {"weight_per_unit": 0.3, "weight_uom": "Kg"})
		frappe.db.commit()
		self.drain(template)
		product = self.shop.only_product()
		for variant in product["variants"]:
			variant["inventoryItem"]["measurement"] = {"weight": {"unit": "KILOGRAMS", "value": 1.0}}

		mapping.write_product_mapping(self.store, self.shop.echo(product["id"]))
		frappe.db.commit()

		self.assertEqual(frappe.db.get_value("Item", variants[0], "weight_per_unit"), 0)
		self.assertEqual(frappe.db.get_value("Item", variants[1], "weight_per_unit"), 0.3)

	def test_a_single_items_1_kg_is_not_written_either(self):
		from shopify_integration.catalogue import mapping

		item = self.plain()
		self.drain(item)
		product = self.shop.only_product()
		product["variants"][0]["inventoryItem"]["measurement"] = {
			"weight": {"unit": "KILOGRAMS", "value": 1.0}
		}

		mapping.write_product_mapping(self.store, self.shop.echo(product["id"]))
		frappe.db.commit()

		self.assertEqual(frappe.db.get_value("Item", item, "weight_per_unit"), 0)

	def test_another_weight_set_on_shopify_still_comes_back(self):
		from shopify_integration.catalogue.mapping import _apply_weight

		item = frappe._dict(weight_per_unit=0, weight_uom=None)
		_apply_weight(
			item,
			{"inventoryItem": {"measurement": {"weight": {"unit": "KILOGRAMS", "value": 2.0}}}},
			ours=True,
		)
		self.assertEqual(item.weight_per_unit, 2.0)

	def test_a_shopify_made_products_1_kg_still_comes_back(self):
		from shopify_integration.catalogue.mapping import _apply_weight

		item = frappe._dict(weight_per_unit=0, weight_uom=None)
		_apply_weight(item, {"inventoryItem": {"measurement": {"weight": dict(PIECE_WEIGHT)}}}, ours=False)
		self.assertEqual(item.weight_per_unit, 1.0)
