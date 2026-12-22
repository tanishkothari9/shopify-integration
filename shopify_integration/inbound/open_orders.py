"""Which items are in a website order that ERPNext has not finished importing.

A website sale lowers Shopify's count at once, and ERPNext's only when the Sales Order that
reserves the unit has been imported. Between the two, ERPNext still believes the piece is on
the shelf -- and if the import fails, it goes on believing it. Every push in that gap, a
drift correction 45 seconds later, the 03:00 reconcile, a stock receipt of something else,
tells Shopify the sold piece is back. With 298 of the launch colours stocked as a single
piece, that is the oversell.

So the stock push asks this module first, and for the items it names it may lower Shopify's
number but never raise it. Only orders still waiting or failed count, only their own items
are held, and an order ERPNext already has holds nothing: its reservation is in ERPNext's
figure already.
"""

from __future__ import annotations

import json

import frappe
from frappe.utils import cstr

#: The order events whose line items reserve stock once imported.
ORDER_TOPICS = (
	"orders/create",
	"orders/paid",
	"orders/fulfilled",
	"orders/partially_fulfilled",
	"orders/cancelled",
)

#: How long an order's line items, read from Shopify for a replayed event, are remembered.
LINES_TTL_SECONDS = 3600


def items_awaiting_import(store: str, client=None) -> set[str]:
	"""Item codes in an order event for this store that is still Queued or in Error."""
	logs = frappe.get_all(
		"Shopify Event Log",
		filters={"store": store, "status": ["in", ["Queued", "Error"]], "topic": ["in", list(ORDER_TOPICS)]},
		fields=["name", "payload", "status"],
	)
	held: set[str] = set()
	for log in logs:
		data = _parse(log.payload)
		order_gid = _order_gid(data)
		if order_gid and order_imported(store, order_gid):
			continue

		if data.get("cancelled_at"):
			continue

		lines = data.get("line_items")
		# A failed event is asked about on Shopify: if the order has since been cancelled there,
		# nothing will ever import it and nothing was sold, so it holds nothing. An event the
		# nightly reconcile replayed carries only the order's id, so it is asked for its lines.
		if order_gid and (lines is None or log.status == "Error"):
			order = _order_from_shopify(store, order_gid, client)
			if order["cancelled"]:
				continue
			if lines is None:
				lines = order["lines"]
		for line in lines or []:
			code = _item_for_line(store, line)
			if code:
				held.add(code)
	return held


def order_imported(store: str, order_gid: str) -> bool:
	"""Whether ERPNext has booked this order. At any docstatus: a live one's reservation is in
	ERPNext's figure already, and one a person cancelled was cancelled on purpose."""
	return bool(frappe.db.exists("Sales Order", {"shopify_store": store, "shopify_order_gid": order_gid}))


def _parse(payload: str | None) -> dict:
	try:
		data = json.loads(payload or "{}")
	except ValueError:
		return {}
	return data if isinstance(data, dict) else {}


def _order_gid(data: dict) -> str | None:
	gid = cstr(data.get("admin_graphql_api_id"))
	if gid.startswith("gid://shopify/Order/"):
		return gid
	numeric = cstr(data.get("order_id") or data.get("id")).strip()
	return f"gid://shopify/Order/{numeric}" if numeric else None


def _order_from_shopify(store: str, order_gid: str, client) -> dict:
	"""{"lines": [{sku, variant_id}], "cancelled": bool} for the order, remembered for an hour."""
	cache_key = f"shopify_order_lines:{store}:{order_gid}"
	remembered = frappe.cache().get_value(cache_key, expires=True)
	if remembered is not None:
		return remembered

	from shopify_integration.api.client import ShopifyClient, load_query

	client = client or ShopifyClient.for_store(store)
	data = client.execute(load_query("order_by_id"), {"id": order_gid}, cost_hint=20)
	order = data.get("order") or {}
	found = {
		"lines": [
			{"sku": node.get("sku"), "variant_id": ((node.get("variant") or {}).get("id"))}
			for node in (order.get("lineItems") or {}).get("nodes") or []
		],
		"cancelled": bool(order.get("cancelledAt")),
	}
	frappe.cache().set_value(cache_key, found, expires_in_sec=LINES_TTL_SECONDS)
	return found


def _item_for_line(store: str, line: dict) -> str | None:
	variant = cstr(line.get("variant_id")).strip()
	if variant:
		gid = variant if variant.startswith("gid://") else f"gid://shopify/ProductVariant/{variant}"
		code = frappe.db.get_value("Shopify Item Link", {"store": store, "variant_gid": gid}, "item_code")
		if code:
			return code

	sku = cstr(line.get("sku")).strip()
	if not sku:
		return None
	return frappe.db.get_value("Shopify Item Link", {"store": store, "sku": sku}, "item_code") or (
		sku if frappe.db.exists("Item", sku) else None
	)
