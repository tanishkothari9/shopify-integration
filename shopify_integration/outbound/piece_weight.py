"""Every piece weighs 1 kg on Shopify, so checkout can charge shipping by the piece.

The owner charges shipping as ERPNext does: 100 for one piece, 50 more for each one after,
at most 500. Shopify's own rates can only count weight, so each piece is sent as 1 kg and
the rates are set by weight: up to 1.5 kg is one piece, up to 2.5 kg two, and so on.

The same 1 kg for every piece, whatever ERPNext holds: a saree weighed at 0.3 kg would make
three of them one piece's shipping. ERPNext's own weights are never changed by this, and
the 1 kg coming back from Shopify is not written into them.

Nothing here runs by itself. New pieces carry the weight as they are created; the pieces
already on Shopify get it from `set_piece_weights`, which a person runs from a terminal.
"""

from __future__ import annotations

import frappe
from frappe.utils import cstr, flt

from shopify_integration.api.client import ShopifyClient, load_query

PIECE_WEIGHT = {"unit": "KILOGRAMS", "value": 1.0}

#: How many inventory items one read asks for. Shopify takes up to 250 ids in `nodes`.
READ_BATCH = 100


def piece_weight() -> dict:
	"""The `measurement` Shopify takes on an inventory item. A copy, so no caller can change
	the one every other piece uses."""
	return {"weight": dict(PIECE_WEIGHT)}


def is_piece_weight(value, unit) -> bool:
	"""Whether a weight Shopify reports is the 1 kg this app sends for every piece."""
	return cstr(unit) == PIECE_WEIGHT["unit"] and abs(flt(value) - PIECE_WEIGHT["value"]) < 1e-9


def set_piece_weights(store: str, apply: bool = False) -> dict:
	"""Give every linked piece on this store's Shopify 1 kg, where it has no weight yet.

	Only the weight is sent -- one `inventoryItemUpdate` per piece, which changes nothing
	else (and, tried on one piece of the live shop, fired no products/update). A piece that already has a weight above 0 is left
	alone and listed, so a weight somebody set is never overwritten. Safe to run twice: the
	second run finds every piece weighed and skips it.

	Without `apply` nothing is written: it only reads and counts.
	"""
	client = ShopifyClient.for_store(store)
	links = frappe.get_all(
		"Shopify Item Link",
		filters={"store": store, "is_template": 0, "inventory_item_gid": ["is", "set"]},
		fields=["item_code", "inventory_item_gid"],
		order_by="item_code",
	)

	result = {
		"store": store,
		"applied": bool(apply),
		"pieces": len(links),
		"to_set": [],
		"done": [],
		"skipped": [],
		"failed": [],
	}

	for start in range(0, len(links), READ_BATCH):
		batch = links[start : start + READ_BATCH]
		current = _weights(client, [link.inventory_item_gid for link in batch])
		for link in batch:
			if link.inventory_item_gid not in current:
				result["failed"].append({"item_code": link.item_code, "reason": "not on Shopify"})
				continue
			weight = current[link.inventory_item_gid]
			if flt(weight.get("value")) > 0:
				result["skipped"].append(
					{"item_code": link.item_code, "weight": f"{weight.get('value')} {weight.get('unit')}"}
				)
				continue
			if not apply:
				result["to_set"].append(link.item_code)
				continue
			try:
				client.execute(
					load_query("inventory_item_weight_update"),
					{"id": link.inventory_item_gid, "input": {"measurement": piece_weight()}},
					cost_hint=10,
				)
			except Exception as exc:
				# One piece's refusal is that piece's. The rest still get their weight, and the
				# list says which to look at.
				result["failed"].append({"item_code": link.item_code, "reason": str(exc)})
				continue
			result["done"].append(link.item_code)

	result["counts"] = {key: len(result[key]) for key in ("to_set", "done", "skipped", "failed")}
	return result


def _weights(client: ShopifyClient, inventory_item_gids: list[str]) -> dict[str, dict]:
	"""Each inventory item's current weight, by id. One missing from the answer is not on
	Shopify any more."""
	data = client.execute(
		load_query("inventory_item_weights"),
		{"ids": inventory_item_gids},
		cost_hint=2 + len(inventory_item_gids),
	)
	found = {}
	for node in data.get("nodes") or []:
		if not node or not node.get("id"):
			continue
		found[node["id"]] = ((node.get("measurement") or {}).get("weight")) or {}
	return found
