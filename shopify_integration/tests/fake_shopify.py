"""A small Shopify that remembers, for tests that must see what a run left behind.

The other fakes in this suite answer one call at a time and forget it. Publishing a product
is several calls that each change the shop, and the faults that matter -- a job killed
between two of them, an answer lost on the network -- only show in what the shop holds
afterwards: one product or two, a placeholder variant left over, a SKU never sent. So this
one keeps products, variants, SKUs, statuses and the item-code metafield, and can be told to
die, or to lose its reply, at a chosen call.

Not collected as tests (no `test_` prefix); `ShopCase` below is the base the new tests share.
"""

from __future__ import annotations

import itertools
import random
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from shopify_integration.exceptions import ShopifyGraphQLError, ShopifyTransportError, ShopifyUserError

PUBLICATION = "gid://shopify/Publication/1"
SIZE_ATTRIBUTE = "ZZ Test Size"


class Killed(BaseException):
	"""The worker dying mid-call. A BaseException, so nothing in the app catches it -- as
	nothing catches the SIGKILL it stands for."""


class FakeShop:
	def __init__(self):
		self.products: dict[str, dict] = {}
		#: The erpnext.item_code definition: {"id", "type", "unique"}, or None.
		self.definition: dict | None = None
		self.calls: list[tuple[str, dict]] = []
		#: op -> the occurrence after which the worker dies (the call itself took effect).
		self.die_after: dict[str, int] = {}
		#: ops whose next call takes effect and then has its answer lost.
		self.lose_reply_of: set[str] = set()
		#: op -> how many more times Shopify refuses it outright (nothing happens).
		self.refuse: dict[str, int] = {}
		self._ids = itertools.count(random.randint(10**9, 9 * 10**9))

	# ---------------------------------------------------------------- bookkeeping

	def count(self, op: str) -> int:
		return sum(1 for name, _ in self.calls if name == op)

	def only_product(self) -> dict:
		assert len(self.products) == 1, f"expected one product, the shop has {len(self.products)}"
		return next(iter(self.products.values()))

	def _gid(self, kind: str) -> str:
		return f"gid://shopify/{kind}/{next(self._ids)}"

	@staticmethod
	def _op(query: str) -> str:
		for marker, name in (
			("productCreate(", "productCreate"),
			("productUpdate(", "productUpdate"),
			("productVariantsBulkUpdate(", "productVariantsBulkUpdate"),
			("productVariantsBulkCreate(", "productVariantsBulkCreate"),
			("publishablePublish(", "publishablePublish"),
			("metafieldDefinitionCreate(", "metafieldDefinitionCreate"),
			("metafieldDefinitionDelete(", "metafieldDefinitionDelete"),
			("productByIdentifier", "productByIdentifier"),
			("inventoryItemUpdate(", "inventoryItemUpdate"),
			("query inventoryItemWeights", "inventoryItemWeights"),
			("query ItemCodeDefinition", "ItemCodeDefinition"),
			("query publications", "publications"),
			("query productStatus", "productStatus"),
			("query product(", "product"),
		):
			if marker in query:
				return name
		return "other"

	def execute(self, query, variables=None, cost_hint=0):
		op = self._op(query)
		self.calls.append((op, variables or {}))
		if self.refuse.get(op):
			self.refuse[op] -= 1
			raise ShopifyUserError(f"{op} rejected the write: Access denied")
		answer = getattr(self, f"_{op}", lambda v: {})(variables or {})
		if self.die_after.get(op) == self.count(op):
			raise Killed(op)
		if op in self.lose_reply_of:
			self.lose_reply_of.discard(op)
			raise ShopifyTransportError(f"Read timed out waiting for {op}")
		return answer

	# ---------------------------------------------------------------- what Shopify does

	def _productCreate(self, v):
		spec = v["product"]
		metafield = next(
			(
				m
				for m in spec.get("metafields") or []
				if (m["namespace"], m["key"]) == ("erpnext", "item_code")
			),
			None,
		)
		code = metafield["value"] if metafield else None
		if metafield and self.definition and metafield.get("type") not in (None, self.definition["type"]):
			raise ShopifyUserError(
				"productCreate rejected the write: metafields.0.type: Type must be the same as the "
				"definition's type"
			)
		if code and (self.definition or {}).get("unique"):
			if any(p["item_code"] == code for p in self.products.values()):
				raise ShopifyUserError("productCreate rejected the write: Value has already been taken")
		gid = self._gid("Product")
		placeholder = {
			"id": self._gid("ProductVariant"),
			"sku": None,
			"title": "Default Title",
			"selectedOptions": [],
			"inventoryItem": {"id": self._gid("InventoryItem"), "tracked": False},
		}
		self.products[gid] = {
			"id": gid,
			"title": spec.get("title"),
			"handle": f"zz-{gid.rsplit('/', 1)[-1]}",
			"status": spec.get("status"),
			"productType": spec.get("productType"),
			"options": [
				{"name": o["name"], "position": o.get("position"), "values": [x["name"] for x in o["values"]]}
				for o in spec.get("productOptions") or []
			],
			"variants": [placeholder],
			"item_code": code,
			"published": False,
		}
		return {
			"productCreate": {
				"product": {"id": gid, "variants": {"nodes": [{"id": placeholder["id"], "sku": None}]}},
				"userErrors": [],
			}
		}

	def _productVariantsBulkUpdate(self, v):
		product = self.products[v["productId"]]
		for spec in v["variants"]:
			variant = next(x for x in product["variants"] if x["id"] == spec["id"])
			if "price" in spec:
				variant["price"] = spec["price"]
			inventory = spec.get("inventoryItem") or {}
			if "sku" in inventory:
				variant["sku"] = inventory["sku"]
			if "measurement" in inventory:
				variant["inventoryItem"]["measurement"] = inventory["measurement"]
		return {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}

	def _productVariantsBulkCreate(self, v):
		product = self.products[v["productId"]]
		if v.get("strategy") == "REMOVE_STANDALONE_VARIANT":
			product["variants"] = [x for x in product["variants"] if x.get("selectedOptions")]

		def combination(pairs):
			return sorted((name, value.casefold()) for name, value in pairs)

		# What Shopify asks of every variant: one value for every option the product has, and
		# no option it does not have. One variant short refuses the whole batch.
		options = {o["name"]: o for o in product["options"]}
		for spec in v["variants"]:
			named = [o["optionName"] for o in spec["optionValues"]]
			if options and sorted(named) != sorted(options):
				raise ShopifyUserError(
					"productVariantsBulkCreate rejected the write: variants.optionValues: Variant "
					f"options {named} do not match the product's options {sorted(options)}"
				)

		for spec in v["variants"]:
			for o in spec["optionValues"]:
				# A value the option does not have yet is created, as Shopify does.
				values = options[o["optionName"]]["values"] if options else []
				if options and o["name"].casefold() not in {x.casefold() for x in values}:
					values.append(o["name"])
			wanted = combination((o["optionName"], o["name"]) for o in spec["optionValues"])
			for existing in product["variants"]:
				have = combination((o["name"], o["value"]) for o in existing["selectedOptions"])
				if have == wanted:
					raise ShopifyUserError(
						"productVariantsBulkCreate rejected the write: The variant already exists"
					)
			product["variants"].append(
				{
					"id": self._gid("ProductVariant"),
					"sku": spec["inventoryItem"]["sku"],
					"price": spec.get("price"),
					"title": " / ".join(o["name"] for o in spec["optionValues"]),
					"selectedOptions": [
						{"name": o["optionName"], "value": o["name"]} for o in spec["optionValues"]
					],
					"inventoryItem": {
						"id": self._gid("InventoryItem"),
						"tracked": True,
						**(
							{"measurement": spec["inventoryItem"]["measurement"]}
							if "measurement" in spec["inventoryItem"]
							else {}
						),
					},
				}
			)
		return {"productVariantsBulkCreate": {"productVariants": [], "userErrors": []}}

	def _productUpdate(self, v):
		spec = v["product"]
		product = self.products[spec["id"]]
		for key in ("status", "productType", "title"):
			if key in spec:
				product[key] = spec[key]
		return {"productUpdate": {"product": {"id": spec["id"]}, "userErrors": []}}

	def _product(self, v):
		product = self.products.get(v["id"])
		if not product:
			return {"product": None}
		return {"product": self.echo(v["id"], connection=True)}

	def _productStatus(self, v):
		product = self.products.get(v["id"])
		return {"product": {"id": v["id"], "status": product["status"]} if product else None}

	def _publications(self, v):
		return {
			"publications": {
				"nodes": [
					{
						"id": PUBLICATION,
						"catalog": {"title": "Online Store", "apps": {"nodes": [{"handle": "online_store"}]}},
					}
				]
			}
		}

	def _publishablePublish(self, v):
		if v["id"] in self.products:
			self.products[v["id"]]["published"] = True
		return {"publishablePublish": {"publishable": {}, "userErrors": []}}

	def inventory_item(self, gid: str) -> dict | None:
		for product in self.products.values():
			for variant in product["variants"]:
				if variant["inventoryItem"]["id"] == gid:
					return variant["inventoryItem"]
		return None

	def _inventoryItemWeights(self, v):
		nodes = []
		for gid in v["ids"]:
			item = self.inventory_item(gid)
			# Shopify reports an unweighed item as 0 kg, not as no weight.
			weight = (item or {}).get("measurement", {}).get("weight") or {"unit": "KILOGRAMS", "value": 0.0}
			nodes.append({"id": gid, "measurement": {"weight": weight}} if item else None)
		return {"nodes": nodes}

	def _inventoryItemUpdate(self, v):
		item = self.inventory_item(v["id"])
		if not item:
			raise ShopifyUserError("inventoryItemUpdate rejected the write: Inventory item does not exist")
		if "measurement" in v["input"]:
			item["measurement"] = v["input"]["measurement"]
		return {"inventoryItemUpdate": {"inventoryItem": {"id": v["id"]}, "userErrors": []}}

	def define(self, type_: str = "id", unique: bool = True) -> None:
		"""Put an item-code definition on the shop, as an earlier run or a person left it."""
		self.definition = {"id": self._gid("MetafieldDefinition"), "type": type_, "unique": unique}

	def _ItemCodeDefinition(self, v):
		if not self.definition:
			return {"metafieldDefinitions": {"nodes": []}}
		node = {
			"id": self.definition["id"],
			"key": "item_code",
			"type": {"name": self.definition["type"]},
			"metafieldsCount": sum(1 for p in self.products.values() if p["item_code"]),
		}
		return {"metafieldDefinitions": {"nodes": [node]}}

	def _metafieldDefinitionCreate(self, v):
		if self.definition:
			raise ShopifyUserError("metafieldDefinitionCreate rejected the write: Key is in use")
		spec = v["definition"]
		capabilities = spec.get("capabilities") or {}
		# Shopify makes every `id` definition unique; other types only when asked.
		unique = spec["type"] == "id" or bool((capabilities.get("uniqueValues") or {}).get("enabled"))
		self.define(spec["type"], unique)
		return {
			"metafieldDefinitionCreate": {
				"createdDefinition": {"id": self.definition["id"]},
				"userErrors": [],
			}
		}

	def _metafieldDefinitionDelete(self, v):
		if not self.definition or v.get("id") != self.definition["id"]:
			raise ShopifyUserError("metafieldDefinitionDelete rejected the write: Definition not found")
		self.definition = None
		return {"metafieldDefinitionDelete": {"deletedDefinitionId": v["id"], "userErrors": []}}

	def _productByIdentifier(self, v):
		# What the real Shopify said to the first product sent on the live store.
		if (self.definition or {}).get("type") != "id":
			raise ShopifyGraphQLError("Metafield definition of type 'id' is required when using custom ids.")
		code = v["identifier"]["customId"]["value"]
		found = next((p["id"] for p in self.products.values() if p["item_code"] == code), None)
		return {"productByIdentifier": {"id": found} if found else None}

	# ---------------------------------------------------------------- what Shopify sends back

	def echo(self, gid: str, connection: bool = False) -> dict:
		"""The product as `product_by_id` returns it: what the webhook handler maps."""
		product = self.products[gid]
		variants = [
			{
				"id": x["id"],
				"title": x.get("title"),
				"sku": x.get("sku"),
				"price": x.get("price"),
				"selectedOptions": x["selectedOptions"],
				"inventoryItem": x["inventoryItem"],
			}
			for x in product["variants"]
		]
		return {
			"id": gid,
			"title": product["title"],
			"handle": product["handle"],
			"description": "",
			"status": product["status"],
			"productType": product["productType"],
			"vendor": "",
			"options": product["options"] or [{"name": "Title", "values": ["Default Title"]}],
			"variants": {"edges": [{"node": x} for x in variants]} if connection else variants,
		}


class ShopCase(FrappeTestCase):
	"""A test store set to publish, a FakeShop behind it, and item builders that clean up."""

	def setUp(self):
		from shopify_integration.api.client import ShopifyClient
		from shopify_integration.outbound import product as product_module
		from shopify_integration.sync import engine
		from shopify_integration.tests.test_integration import a_test_store, publish_only_to

		self.product_module = product_module
		self.store = a_test_store()
		settings = (
			"publish_new_items",
			"sync_items",
			"sync_website_content",
			"sync_inventory",
			"sync_prices",
		)
		before = frappe.db.get_value("Shopify Store", self.store, list(settings), as_dict=True)
		frappe.db.set_value(
			"Shopify Store",
			self.store,
			{
				"publish_new_items": 1,
				"sync_items": 1,
				"sync_website_content": 1,
				"sync_inventory": 0,
				"sync_prices": 0,
			},
		)
		frappe.db.delete("Shopify Sync Queue", {"store": self.store, "state": ["in", ["Pending", "Running"]]})
		frappe.db.commit()
		frappe.clear_document_cache("Shopify Store", self.store)
		# Cleanups run last-registered-first: put the settings back, commit, forget the cache.
		self.addCleanup(frappe.clear_document_cache, "Shopify Store", self.store)
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.set_value, "Shopify Store", self.store, dict(before))

		publish_only_to(self, self.store)
		self._forget_memos()
		self.addCleanup(self._forget_memos)

		self.shop = FakeShop()
		self.price = 550
		self.prices: dict[str, float | None] = {}
		no_collections = {"join": [], "leave": [], "owned": [], "problems": []}
		for patcher in (
			patch.object(engine, "schedule_drain"),
			patch.object(product_module, "enqueue_media"),
			patch("shopify_integration.outbound.collections.enqueue_for_item"),
			patch.object(
				product_module,
				"_selling_price",
				side_effect=lambda code, store_doc: self.prices.get(code, self.price),
			),
			patch.object(product_module, "_push_metafields", return_value=[]),
			patch.object(product_module, "_collection_plan", return_value=no_collections),
			patch.object(product_module, "record_app_collections"),
			patch.object(ShopifyClient, "for_store", return_value=self.shop),
		):
			patcher.start()
			self.addCleanup(patcher.stop)

	def _forget_memos(self):
		frappe.cache().delete_value(self.product_module._item_code_cache_key(self.store))
		frappe.cache().delete_value(f"shopify_item_code_identifier:{self.store}")
		if hasattr(frappe.local, "shopify_online_store_publication"):
			delattr(frappe.local, "shopify_online_store_publication")

	# ---------------------------------------------------------------- items

	def plain(self, publish: int = 1) -> str:
		from shopify_integration.tests.test_integration import fixture_item

		code = f"ZZ-PLAIN-{frappe.generate_hash(length=6)}"
		name = fixture_item(code, self.addCleanup, is_stock_item=1, publish_to_shopify=publish)
		self.addCleanup(self._forget, name)
		return name

	def template(self, variants: list[dict], item_group: str | None = None) -> tuple[str, list[str]]:
		"""A template ticked for Shopify, with one variant per {attribute: value} given."""
		from shopify_integration.catalogue import mapping
		from shopify_integration.tests.test_integration import with_hsn

		attributes: list[str] = []
		for values in variants:
			for attribute, value in values.items():
				self.attribute_value(attribute, value)
				if attribute not in attributes:
					attributes.append(attribute)

		item = frappe.new_doc("Item")
		item.item_code = item.item_name = f"ZZ-TPL-{frappe.generate_hash(length=6)}"
		item.item_group = item_group or mapping.default_item_group()
		item.stock_uom = "Nos"
		item.is_stock_item = 1
		item.has_variants = 1
		item.publish_to_shopify = 1
		for attribute in attributes:
			item.append("attributes", {"attribute": attribute})
		with_hsn(item)
		item.insert(ignore_permissions=True)
		frappe.db.commit()
		template = item.name
		self._delete_later("Item", template)

		names = []
		for index, values in enumerate(variants):
			variant = frappe.new_doc("Item")
			variant.item_code = variant.item_name = f"{template}-{index}"
			variant.item_group = item.item_group
			variant.stock_uom = "Nos"
			variant.is_stock_item = 1
			variant.variant_of = template
			for attribute, value in values.items():
				variant.append("attributes", {"attribute": attribute, "attribute_value": value})
			with_hsn(variant)
			variant.insert(ignore_permissions=True)
			frappe.db.commit()
			self._delete_later("Item", variant.name)
			names.append(variant.name)
		return template, names

	def attribute_value(self, attribute: str, value: str) -> None:
		"""Make sure this exact value exists, and take it away afterwards if it was added here."""
		if frappe.db.exists("Item Attribute", attribute):
			doc = frappe.get_doc("Item Attribute", attribute)
		else:
			doc = frappe.new_doc("Item Attribute")
			doc.attribute_name = attribute
			doc.insert(ignore_permissions=True)
			self._delete_later("Item Attribute", doc.name)
		if any(row.attribute_value == value for row in doc.item_attribute_values or []):
			return
		taken = {(row.abbr or "").upper() for row in doc.item_attribute_values or []}
		abbr = "ZZ" + frappe.generate_hash(length=4).upper()
		while abbr in taken:
			abbr = "ZZ" + frappe.generate_hash(length=4).upper()
		doc.append("item_attribute_values", {"attribute_value": value, "abbr": abbr})
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		# Registered now, so it runs after the items using the value are gone.
		self.addCleanup(self._remove_value, attribute, value)

	def item_group(self, name: str) -> str:
		if frappe.db.exists("Item Group", name):
			return frappe.db.exists("Item Group", name)
		from shopify_integration.catalogue.mapping import root_item_group

		group = frappe.new_doc("Item Group")
		group.item_group_name = name
		group.parent_item_group = root_item_group()
		group.insert(ignore_permissions=True)
		frappe.db.commit()
		self._delete_later("Item Group", group.name)
		return group.name

	def _delete_later(self, doctype: str, name: str) -> None:
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.delete_doc, doctype, name, force=True, ignore_permissions=True)
		if doctype == "Item":
			self.addCleanup(self._forget, name)

	def _remove_value(self, attribute: str, value: str) -> None:
		if not frappe.db.exists("Item Attribute", attribute):
			return
		frappe.db.delete("Item Attribute Value", {"parent": attribute, "attribute_value": value})
		frappe.db.commit()

	def _forget(self, item: str) -> None:
		frappe.db.delete("Shopify Item Link", {"store": self.store, "item_code": item})
		frappe.db.delete("Shopify Item Link", {"store": self.store, "template_item": item})
		frappe.db.delete("Shopify Sync Queue", {"store": self.store, "ref_docname": item})
		frappe.db.commit()

	# ---------------------------------------------------------------- running the queue

	def save(self, item: str, **changes) -> None:
		doc = frappe.get_doc("Item", item)
		doc.update(changes)
		doc.save(ignore_permissions=True)
		frappe.db.commit()

	def pending(self, item: str) -> list[dict]:
		return frappe.get_all(
			"Shopify Sync Queue",
			filters={"store": self.store, "operation": "product", "ref_docname": item, "state": "Pending"},
			fields=["name", "ref_docname", "dedupe_key", "attempts"],
		)

	def drain(self, *items: str) -> None:
		"""Run the items' product rows as the queue would, follow-up passes included."""
		for _ in range(6):
			rows = [row for item in items for row in self.pending(item)]
			if not rows:
				return
			frappe.db.delete("Shopify Sync Queue", {"name": ("in", [row.name for row in rows])})
			frappe.db.commit()
			self.product_module.push_products(self.store, [dict(row) for row in rows])
		self.fail("the items kept queueing product passes")

	def requeue(self, item: str) -> None:
		"""What the janitor does for a row a killed worker left Running."""
		from shopify_integration.sync.engine import enqueue_sync

		enqueue_sync(
			self.store,
			"product",
			dedupe_key=f"product:{self.store}:{item}",
			ref_doctype="Item",
			ref_docname=item,
		)
		frappe.db.commit()

	def link(self, item: str):
		return frappe.db.get_value(
			"Shopify Item Link",
			{"store": self.store, "item_code": item},
			["name", "product_gid", "variant_gid", "sku", "origin"],
			as_dict=True,
		)
