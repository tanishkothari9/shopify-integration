"""Reconciliation: find and repair drift (spec §12).

Webhooks get dropped. Workers get killed. Sites go down for an afternoon. An integration
without a repair job quietly diverges and someone has to babysit it; one with a repair job
converges on its own, and the count of repairs it makes is the signal that something upstream
is failing.

Two halves, matching the two ways things drift:

* **Inventory.** Page every mapped variant's Shopify level, compare it against what ERPNext
  computes, and enqueue a corrective push where they differ.
* **Orders.** Ask Shopify for orders created since the last run and check each one produced a
  Sales Order. Missing ones are replayed through the ordinary webhook path, so they are as
  observable as any other event.

Corrections always run ERPNext -> Shopify. Repairing in the other direction would mean writing
ERPNext stock from Shopify, which has no stable fixed point (spec §10.4).
"""

from __future__ import annotations

import json
from datetime import timezone

import frappe
from frappe.utils import add_to_date, cint, cstr, get_datetime, get_system_timezone, now_datetime

from shopify_integration.api.client import ShopifyClient, load_query
from shopify_integration.sync.engine import enqueue_sync

#: Inventory items per levels query. Not Shopify's `nodes(ids:)` ceiling of 250 but its
#: *cost* ceiling: this document asks each item for up to 20 locations, which Shopify
#: prices at 62 points per item, and a single query may not exceed 1,000. At 200 a page
#: this was refused outright, so the nightly drift check -- the safety net for everything
#: else -- failed on its first page for every store and was swallowed by the caller.
LEVELS_PAGE = 15

#: How far back the nightly check looks at orders -- by when they last *changed*, not when
#: they were placed. A payment, a shipment or a refund on an older order changes it, so the
#: window still sees the order; with `created_at` from the last run, an order placed the night
#: before was never looked at again, and a payment or refund that went missing stayed missing.
ORDER_LOOKBACK_DAYS = 14

#: When nights were missed, how far back the window may stretch to cover them.
MAX_CATCH_UP_DAYS = 60

#: A store's nightly run is its own job on the long queue. The scheduler's default queue
#: kills a job at 300 seconds, which a catalogue of several thousand products can outlast.
RECONCILE_TIMEOUT_SECONDS = 3600


def reconcile_all_stores() -> dict:
	"""Scheduled entry point: one long-queue job per enabled store."""
	summary = {}
	for store in frappe.get_all(
		"Shopify Store", filters={"enabled": 1, "reconcile_enabled": 1}, pluck="name"
	):
		frappe.enqueue(
			"shopify_integration.sync.reconcile.run_store_reconciliation",
			queue="long",
			timeout=RECONCILE_TIMEOUT_SECONDS,
			job_id=f"shopify_reconcile::{store}",
			deduplicate=True,
			store=store,
		)
		summary[store] = "queued"
	return summary


def run_store_reconciliation(store: str) -> dict:
	try:
		return reconcile_store(store)
	except Exception:
		frappe.log_error(title=f"Shopify reconciliation failed for {store}", message=frappe.get_traceback())
		return {"error": True}


def reconcile_store(store: str) -> dict:
	"""Reconcile one store and record what was found."""
	store_doc = frappe.get_cached_doc("Shopify Store", store)
	started = now_datetime()

	# Orders first. A sold piece is reserved by its Sales Order; replaying a missed order
	# before the stock check means the check holds back any raise for that order's items
	# (see inbound/open_orders.py) instead of putting the sold piece back on sale.
	#
	# Each step is committed as it finishes, so the stock corrections are kept whatever
	# happens to the slower steps after them.
	result: dict = {"started_on": str(started)}
	result["orders"] = reconcile_orders(store_doc)
	frappe.db.commit()
	result["inventory"] = reconcile_inventory(store_doc)
	frappe.db.commit()
	result["collections"] = reconcile_collections(store_doc)
	frappe.db.commit()
	# And the manual website collections: anything taken out of one by hand, or a group's
	# default that never reached a product, is put right through the queue.
	from shopify_integration.outbound.website_collections import reconcile_website_collections

	result["website_collections"] = reconcile_website_collections(store_doc)
	frappe.db.commit()

	frappe.db.set_value(
		"Shopify Store",
		store,
		{"last_reconciled_on": started, "last_reconciliation_summary": json.dumps(result, indent=2)},
		update_modified=False,
	)
	frappe.db.commit()

	corrections = (
		result["inventory"].get("corrected", 0)
		+ result["orders"].get("replayed", 0)
		+ result["collections"].get("queued", 0)
	)
	if corrections:
		# Worth a log line even on success: a rising correction count over successive runs is
		# how an operator learns that webhooks or the queue are failing upstream.
		frappe.logger("shopify_integration").warning(
			f"Reconciliation repaired {corrections} item(s) for {store}. "
			f"Inventory: {result['inventory']}. Orders: {result['orders']}."
		)
	return result


# --------------------------------------------------------------------------------------
# Inventory
# --------------------------------------------------------------------------------------


def reconcile_inventory(store_doc) -> dict:
	"""Compare Shopify's levels against ERPNext's and enqueue corrections."""
	from shopify_integration.outbound.inventory import available_for_location

	if not store_doc.sync_inventory:
		return {"checked": 0, "drifted": 0, "corrected": 0, "skipped": "sync_inventory is off"}

	links = frappe.get_all(
		"Shopify Item Link",
		filters={"store": store_doc.name, "inventory_item_gid": ["is", "set"]},
		fields=["name", "item_code", "inventory_item_gid"],
	)
	if not links:
		return {"checked": 0, "drifted": 0, "corrected": 0}

	client = ShopifyClient.for_store(store_doc.name)
	by_gid = {link.inventory_item_gid: link for link in links}

	checked = drifted = corrected = 0
	details = []

	for start in range(0, len(links), LEVELS_PAGE):
		page = links[start : start + LEVELS_PAGE]
		ids = [link.inventory_item_gid for link in page]
		data = client.execute(load_query("inventory_levels"), {"ids": ids}, cost_hint=5 + len(ids))

		for node in data.get("nodes") or []:
			if not node:
				continue
			link = by_gid.get(node.get("id"))
			if not link:
				continue

			for level in (node.get("inventoryLevels") or {}).get("nodes") or []:
				location_gid = (level.get("location") or {}).get("id")
				if not location_gid:
					continue

				shopify_available = _available_from(level)
				if shopify_available is None:
					continue

				checked += 1
				erpnext_available = available_for_location(store_doc, link.item_code, location_gid)
				if shopify_available == erpnext_available:
					continue

				drifted += 1
				queued = enqueue_sync(
					store_doc.name,
					"inventory",
					dedupe_key=f"inventory:{store_doc.name}:{link.item_code}:{location_gid}",
					ref_doctype="Shopify Item Link",
					ref_docname=link.name,
					payload={"item_code": link.item_code, "location_gid": location_gid},
					# The nightly drift check is a correction too, for the same reason
					# detect_drift's is: it must not release a hold a website sale placed.
					release_hold=False,
				)
				if queued:
					corrected += 1
				details.append(
					{
						"item_code": link.item_code,
						"location": location_gid,
						"shopify": shopify_available,
						"erpnext": erpnext_available,
					}
				)

	return {
		"checked": checked,
		"drifted": drifted,
		"corrected": corrected,
		# Bounded on purpose: a store with thousands of drifted items should not write a
		# multi-megabyte summary onto the store document.
		"examples": details[:20],
	}


def _available_from(level: dict) -> int | None:
	for quantity in level.get("quantities") or []:
		if quantity.get("name") == "available":
			return cint(quantity.get("quantity"))
	return None


# --------------------------------------------------------------------------------------
# Orders
# --------------------------------------------------------------------------------------


def _as_utc(moment) -> str:
	"""A site-local timestamp expressed as UTC, which is what Shopify's search parses.

	`last_reconciled_on` is written from `now_datetime()`, which is naive local time. Stamping
	a `Z` on it and handing it to Shopify claims it is already UTC, so every run asks for
	orders newer than local-time-read-as-UTC.

	East of UTC that window starts *later* than it should, and the gap is never revisited: an
	IST site reconciling at 03:00 asks next time for everything after 08:30 IST, and an order
	created in between is invisible to every run there will ever be. Reconciliation is the net
	that catches orders whose webhook was dropped, so one lost there is lost for good.
	"""
	from zoneinfo import ZoneInfo

	local = get_datetime(moment)
	if local.tzinfo is None:
		local = local.replace(tzinfo=ZoneInfo(get_system_timezone()))
	return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reconcile_collections(store_doc) -> dict:
	"""Repair products sitting in the wrong tax collection (spec §12).

	The webhooks and the queue should keep membership right, but a dropped drain or a price
	edited while the worker was down leaves a product charging the wrong tax on the
	storefront -- which is the kind of error nobody notices until a return is filed. A no-op
	on any store that has not mapped any collections.
	"""
	from shopify_integration.outbound.collections import enqueue_for_item, tax_collection_map

	if not tax_collection_map(store_doc):
		return {"checked": 0, "queued": 0, "skipped": "no tax collection map"}

	products = frappe.get_all(
		"Shopify Item Link",
		filters={"store": store_doc.name, "product_gid": ["is", "set"]},
		fields=["item_code", "template_item"],
	)

	# One product per membership, so a template's variants are not each checked separately.
	subjects = sorted({row.template_item or row.item_code for row in products})

	# Through the queue, at sweep priority, rather than two API calls per product here. Done
	# inline it was hours of calls for a catalogue of thousands, inside one scheduled job --
	# killed long before the end, and taking the uncommitted stock corrections with it.
	checked = queued = 0
	for item_code in subjects:
		checked += 1
		if enqueue_for_item(store_doc.name, item_code, sweep=True):
			queued += 1
	return {"checked": checked, "queued": queued}


def reconcile_orders(store_doc) -> dict:
	"""Replay orders Shopify has that ERPNext does not (spec §12).

	The safety net for dropped webhooks and downtime. Replaying through the normal handler,
	rather than building the order here, means a replayed order is logged, retryable and
	debuggable exactly like one that arrived by webhook.
	"""
	if not store_doc.sync_orders:
		return {"checked": 0, "missing": 0, "replayed": 0, "skipped": "sync_orders is off"}

	since = add_to_date(now_datetime(), days=-ORDER_LOOKBACK_DAYS, as_datetime=True)
	last = store_doc.last_reconciled_on
	if last and get_datetime(last) < since:
		since = max(
			get_datetime(last), add_to_date(now_datetime(), days=-MAX_CATCH_UP_DAYS, as_datetime=True)
		)
	search = f"updated_at:>='{_as_utc(since)}'"

	client = ShopifyClient.for_store(store_doc.name)
	checked = missing = replayed = 0
	behind: dict[str, int] = {"orders/paid": 0, "orders/fulfilled": 0, "refunds/create": 0}
	details = []

	for node in client.paginate(load_query("orders_since"), {"search": search}, "orders", cost_hint=20):
		checked += 1
		order_gid = node.get("id")

		booked = frappe.get_all(
			"Sales Order",
			filters={"shopify_store": store_doc.name, "shopify_order_gid": order_gid},
			pluck="docstatus",
		)
		if booked and all(status == 2 for status in booked):
			# Booked, then cancelled in ERPNext by a person. That is a decision, not a gap:
			# replaying it every night would only fail, give up and be revived again.
			continue
		if booked:
			# Present, but possibly behind. An order whose orders/paid or refunds/create job
			# was lost exists here perfectly well and is still wrong -- unpaid, unshipped or
			# unrefunded -- and the missing-order check above can never see that.
			for topic, gid in _behind_on(client, store_doc, node):
				if _replay(store_doc.name, topic, gid):
					behind[topic] += 1
					details.append({"order": node.get("name"), "replayed": topic})
			continue

		if node.get("cancelledAt"):
			# A cancelled order that never reached us has nothing to book.
			continue

		missing += 1
		if _replay_order(store_doc.name, node):
			replayed += 1
			details.append({"order": node.get("name"), "gid": order_gid})
			# And everything that happened to it since: an order whose create was lost is
			# almost always paid, and replaying the create alone left it with no invoice. Each
			# is its own event; one that runs before the order has imported fails and is
			# picked up again by the retry sweep a couple of minutes later.
			for topic, gid in _behind_on(client, store_doc, node):
				if _replay(store_doc.name, topic, gid):
					behind[topic] += 1

	return {
		"checked": checked,
		"missing": missing,
		"replayed": replayed,
		"payments_replayed": behind["orders/paid"],
		"fulfilments_replayed": behind["orders/fulfilled"],
		"refunds_replayed": behind["refunds/create"],
		"examples": details[:20],
	}


#: Shopify's word for an order whose money is in, wholly or partly.
PAID = frozenset({"PAID", "PARTIALLY_PAID", "PARTIALLY_REFUNDED", "REFUNDED"})
#: ... and for one whose money has, at least partly, gone back.
REFUNDED = frozenset({"PARTIALLY_REFUNDED", "REFUNDED"})
#: ... and for one that has, at least partly, shipped.
SHIPPED = frozenset({"FULFILLED", "PARTIALLY_FULFILLED"})


def _behind_on(client, store_doc, node: dict) -> list[tuple[str, str]]:
	"""(topic, gid) for each thing Shopify has done to this order that ERPNext has not.

	Only the three that cost money or stock when missed: a payment with no invoice, a
	shipment with no delivery note, and a refund with no credit note. Each is judged from a
	document that exists or does not, so a second run finds nothing to do.
	"""
	order_gid = cstr(node.get("id"))
	financial = cstr(node.get("displayFinancialStatus")).upper()
	fulfilment = cstr(node.get("displayFulfillmentStatus")).upper()
	link = {"shopify_store": store_doc.name, "shopify_order_gid": order_gid, "docstatus": 1}
	found: list[tuple[str, str]] = []

	if store_doc.sync_invoices and financial in PAID and not node.get("cancelledAt"):
		if not frappe.db.exists("Sales Invoice", dict(link, is_return=0)):
			found.append(("orders/paid", order_gid))

	if store_doc.sync_delivery_notes and fulfilment in SHIPPED and not node.get("cancelledAt"):
		if not frappe.db.exists("Delivery Note", dict(link, is_return=0)):
			found.append(("orders/fulfilled", order_gid))

	# Refunds even on a cancelled order: cancelling with "refund later" is exactly how a
	# refund ends up arriving on its own, after the cancellation.
	if store_doc.sync_refunds and financial in REFUNDED:
		data = client.execute(load_query("order_refunds"), {"id": order_gid}, cost_hint=5)
		for refund in (data.get("order") or {}).get("refunds") or []:
			refund_gid = refund.get("id")
			if refund_gid and not frappe.db.exists(
				"Sales Invoice",
				{"shopify_store": store_doc.name, "shopify_refund_gid": refund_gid, "docstatus": 1},
			):
				found.append(("refunds/create", refund_gid))

	return found


def _replay(store: str, topic: str, gid: str) -> bool:
	"""Feed one missed event back through its ordinary handler, at most once per gid.

	The event log's unique webhook id is the dedupe, as it is for missing orders, so a
	second night that still sees the same gap does not queue it again while the first is in
	flight -- and if that first replay failed, it is in the log as an Error for a person.
	"""
	from shopify_integration.inbound.webhook import TOPIC_HANDLERS

	log = _replay_log(store, topic, gid, f"reconcile::{topic}::{gid}")
	if not log:
		return False

	frappe.enqueue(
		TOPIC_HANDLERS[topic],
		queue="long",
		job_id=f"shopify_replay::{log}",
		deduplicate=True,
		enqueue_after_commit=True,
		event_log=log,
	)
	return True


def _replay_log(store: str, topic: str, gid: str, webhook_id: str) -> str | None:
	"""The event log to replay through, or None when there is nothing to do.

	The webhook id is unique, so it is what keeps a gap seen two nights running from being
	queued twice. But it used to keep it from being queued *ever* again: a replay that failed
	and gave up stayed given up, and every later night saw the same gap and did nothing. A
	log that is in flight, being retried, or done is left alone; one that used up its
	attempts is given a fresh start. One that was refused -- stopped on purpose, because a
	person has to change something first -- stays stopped.
	"""
	from shopify_integration.shopify_integration.doctype.shopify_event_log.shopify_event_log import (
		ShopifyEventLog,
	)

	existing = frappe.db.get_value(
		"Shopify Event Log",
		{"webhook_id": webhook_id},
		["name", "status", "next_attempt_at", "attempts"],
		as_dict=True,
	)
	if existing:
		gave_up = cint(existing.attempts) >= ShopifyEventLog.MAX_ATTEMPTS
		if existing.status != "Error" or existing.next_attempt_at or not gave_up:
			return None
		frappe.db.set_value(
			"Shopify Event Log",
			existing.name,
			{"status": "Queued", "attempts": 0, "traceback": None, "next_attempt_at": None},
			update_modified=False,
		)
		frappe.db.commit()
		return existing.name

	log = frappe.new_doc("Shopify Event Log")
	log.store = store
	log.webhook_id = webhook_id
	log.topic = topic
	log.payload = json.dumps({"admin_graphql_api_id": gid, "id": _numeric(gid)})
	log.status = "Queued"
	log.insert(ignore_permissions=True)
	frappe.db.commit()
	return log.name


def _replay_order(store: str, node: dict) -> bool:
	"""Feed a missed order back through the ordinary webhook path.

	The event log's unique webhook id doubles as the dedupe: a second reconciliation run that
	finds the same order still missing will not queue it twice while the first attempt is in
	flight.
	"""
	order_gid = cstr(node.get("id"))
	log = _replay_log(store, "orders/create", order_gid, f"reconcile::{order_gid}")
	if not log:
		return False

	frappe.enqueue(
		"shopify_integration.inbound.order.on_order_create",
		queue="long",
		job_id=f"shopify_replay::{log}",
		deduplicate=True,
		enqueue_after_commit=True,
		event_log=log,
	)
	return True


def _numeric(gid: str | None) -> str:
	return str(gid or "").rstrip("/").split("/")[-1]
