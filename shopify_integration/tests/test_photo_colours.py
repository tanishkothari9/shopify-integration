"""A colour goes on the website with its own photo, or not yet.

The owner, 29 Dec: "Do not put their colors ... if we do not have their photo." Nine sarees
were stuck because one piece was photographed and the grey or the maroon was not -- every
enabled colour went up, photo or not.

Once any colour of a design has a photo, a new colour without one waits. A colour already
on the shop is never taken off. A design with no photos at all goes up whole, as before.
"""

from __future__ import annotations

import io
import itertools
from unittest.mock import patch

import frappe

from shopify_integration.catalogue.spelling import MISSING_OPTION_VALUE
from shopify_integration.tests.fake_shopify import ShopCase

SHADE = "ZZ Photo Shade"
DESIGN = "ZZ Photo Design"

_nth = itertools.count()


def _png() -> bytes:
	"""A 1x1 PNG, a different colour every call, so Frappe files each one separately."""
	from PIL import Image

	n = next(_nth)
	buffer = io.BytesIO()
	Image.new("RGB", (1, 1), ((n * 37) % 256, (n * 91) % 256, (n * 53) % 256)).save(buffer, format="PNG")
	return buffer.getvalue()


class PhotoCase(ShopCase):
	def photo(self, item: str, name: str = "") -> None:
		frappe.db.set_value("Item", item, "image", f"/files/{name or item}.png")
		frappe.db.commit()

	def attach(self, item: str, private: int) -> str:
		"""A real attachment, as staff upload one -- the phone photos are kept private."""
		doc = frappe.new_doc("File")
		doc.file_name = f"zz-{frappe.generate_hash(length=6)}.png"
		doc.attached_to_doctype = "Item"
		doc.attached_to_name = item
		doc.is_private = private
		doc.content = _png()
		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		self._delete_later("File", doc.name)
		return doc.file_url

	def on_shop(self) -> list[str]:
		if not self.shop.products:
			return []
		return sorted(v["sku"] for v in self.shop.only_product()["variants"] if v.get("sku"))

	def linked(self, item: str) -> bool:
		link = self.link(item)
		return bool(link and link.variant_gid)


class TestOnlyPhotographedColoursGoUp(PhotoCase):
	def test_the_colours_without_a_photo_wait(self):
		template, (black, grey, maroon) = self.template(
			[{SHADE: "Black"}, {SHADE: "Grey"}, {SHADE: "Maroon"}]
		)
		self.photo(black)

		with patch.object(self.product_module.frappe, "logger") as logger:
			self.drain(template)

		self.assertEqual(self.on_shop(), [black])
		product = self.shop.only_product()
		self.assertEqual(product["status"], "ACTIVE")
		self.assertTrue(product["published"])
		self.assertEqual({o["name"]: o["values"] for o in product["options"]}, {SHADE: ["Black"]})
		self.assertFalse(self.linked(grey))
		self.assertFalse(self.linked(maroon))
		said = " ".join(str(c) for c in logger.return_value.info.call_args_list)
		self.assertIn(grey, said, "a colour left off must be named, so nobody thinks it is lost")
		self.assertIn(maroon, said)
		self.assertIn("photo", said)

	def test_a_design_with_no_photos_at_all_goes_up_whole_as_before(self):
		template, variants = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])

		self.drain(template)

		self.assertEqual(self.on_shop(), sorted(variants))

	def test_a_public_attachment_counts_as_a_photo(self):
		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.attach(grey, private=0)

		self.drain(template)

		self.assertEqual(self.on_shop(), [grey])
		self.assertFalse(self.linked(black))


class TestAPrivatePhotoIsNotAPhoto(PhotoCase):
	"""The phone photos stay on the colour's Item, private. Shopify cannot fetch those, so a
	colour with nothing else would go up without a picture."""

	def test_a_colour_with_only_private_photos_waits(self):
		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.attach(black, private=0)
		self.attach(grey, private=1)

		self.drain(template)

		self.assertEqual(self.on_shop(), [black])
		self.assertFalse(self.linked(grey))

	def test_a_private_file_in_the_image_field_does_not_count_either(self):
		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.photo(black)
		self.save(grey, image=self.attach(grey, private=1))

		self.drain(template)

		self.assertEqual(self.on_shop(), [black])

	def test_it_joins_once_a_public_photo_is_added_and_the_item_saved(self):
		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.attach(black, private=0)
		self.attach(grey, private=1)
		self.drain(template)

		self.attach(grey, private=0)
		self.save(grey)
		self.drain(grey)

		self.assertEqual(self.on_shop(), sorted([black, grey]))
		self.assertTrue(self.linked(grey))

	def test_only_private_photos_everywhere_goes_up_as_today(self):
		template, variants = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		for variant in variants:
			self.attach(variant, private=1)

		self.drain(template)

		self.assertEqual(self.on_shop(), sorted(variants))


class TestWhatIsAlreadyOnTheShopStays(PhotoCase):
	def test_a_live_colour_without_a_photo_is_never_taken_off(self):
		"""202607284 Pink is live without a photo, by the owner's exception."""
		template, (black, pink) = self.template([{SHADE: "Black"}, {SHADE: "Pink"}])
		self.drain(template)
		self.assertEqual(self.on_shop(), sorted([black, pink]))

		self.photo(black)
		self.save(template, description="photographed now")
		self.drain(template)
		self.save(black)
		self.drain(black)

		self.assertEqual(self.on_shop(), sorted([black, pink]))
		self.assertTrue(self.linked(pink))
		self.assertEqual(self.shop.count("productVariantsBulkCreate"), 1, "nothing was sent again")


class TestEveryPathFollowsTheRule(PhotoCase):
	def test_the_next_save_of_the_design_does_not_add_the_colour_back(self):
		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.photo(black)
		self.drain(template)

		self.save(template, description="a later save")
		self.drain(template)

		self.assertEqual(self.on_shop(), [black])
		self.assertFalse(self.linked(grey))

	def test_saving_the_waiting_colour_itself_adds_nothing_and_fails_nothing(self):
		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.photo(black)
		self.drain(template)

		self.save(grey, description="saved, still no photo")
		self.drain(grey)

		self.assertEqual(self.on_shop(), [black])
		self.assertEqual(self.shop.count("productCreate"), 1, "no product of its own was made for it")
		self.assertFalse(self.linked(grey))

	def test_a_new_colour_without_a_photo_waits_too(self):
		from shopify_integration.tests.test_integration import with_hsn

		template, (black,) = self.template([{SHADE: "Black"}])
		self.photo(black)
		self.drain(template)
		self.attribute_value(SHADE, "Grey")

		variant = frappe.new_doc("Item")
		variant.item_code = variant.item_name = f"{template}-new"
		variant.item_group = frappe.db.get_value("Item", template, "item_group")
		variant.stock_uom = "Nos"
		variant.is_stock_item = 1
		variant.variant_of = template
		variant.append("attributes", {"attribute": SHADE, "attribute_value": "Grey"})
		with_hsn(variant)
		variant.insert(ignore_permissions=True)
		frappe.db.commit()
		self._delete_later("Item", variant.name)

		self.drain(variant.name)

		self.assertEqual(self.on_shop(), [black])
		self.assertFalse(self.linked(variant.name))


class TestItJoinsOnceItHasItsPhoto(PhotoCase):
	def test_the_photo_and_a_save_put_the_colour_on_the_product(self):
		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.photo(black)
		self.drain(template)

		self.save(grey, image="/files/grey.png")
		self.drain(grey)

		self.assertEqual(self.on_shop(), sorted([black, grey]))
		self.assertTrue(self.linked(grey))
		self.assertEqual(self.shop.count("productCreate"), 1)


class TestOnlyTheColoursSentShapeTheProduct(PhotoCase):
	def test_options_and_stand_ins_come_from_the_colours_sent(self):
		template, variants = self.template(
			[
				{SHADE: "Dark Purple", DESIGN: "1"},
				{SHADE: "Dark Purple", DESIGN: "2"},
				{SHADE: "Maroon"},
				{SHADE: "Rust"},
			]
		)
		self.photo(variants[0])
		self.photo(variants[2])

		self.drain(template)

		product = self.shop.only_product()
		self.assertEqual(self.on_shop(), sorted([variants[0], variants[2]]))
		self.assertEqual(
			{o["name"]: o["values"] for o in product["options"]},
			{SHADE: ["Dark Purple", "Maroon"], DESIGN: ["1", MISSING_OPTION_VALUE]},
			"neither Dark Purple 2 nor Rust may leave a value behind",
		)

	def test_without_the_one_design_numbered_colour_there_is_no_design_option(self):
		template, variants = self.template([{SHADE: "Dark Purple", DESIGN: "1"}, {SHADE: "Maroon"}])
		self.photo(variants[1])

		self.drain(template)

		product = self.shop.only_product()
		self.assertEqual({o["name"]: o["values"] for o in product["options"]}, {SHADE: ["Maroon"]})
		sent = [
			value["name"]
			for op, variables in self.shop.calls
			if op == "productVariantsBulkCreate"
			for variant in variables["variants"]
			for value in variant["optionValues"]
		]
		self.assertNotIn(MISSING_OPTION_VALUE, sent)

	def test_a_waiting_colours_stock_and_price_stay_silent(self):
		from shopify_integration.outbound import inventory, price

		template, (black, grey) = self.template([{SHADE: "Black"}, {SHADE: "Grey"}])
		self.photo(black)
		self.drain(template)
		frappe.db.set_value("Shopify Store", self.store, {"sync_inventory": 1, "sync_prices": 1})
		frappe.db.commit()
		frappe.clear_document_cache("Shopify Store", self.store)

		warehouse = frappe.get_all("Warehouse", filters={"is_group": 0}, limit=1, pluck="name")[0]
		self.assertEqual(inventory.enqueue_for_item(grey, warehouse, "Item", grey), 0)
		price.on_price_change(frappe._dict(selling=1, item_code=grey, price_list="Standard Selling"))
		frappe.db.commit()

		self.assertEqual(
			frappe.get_all(
				"Shopify Sync Queue",
				filters={
					"store": self.store,
					"ref_docname": grey,
					"state": "Pending",
					"operation": ["!=", "product"],
				},
				pluck="operation",
			),
			[],
		)
