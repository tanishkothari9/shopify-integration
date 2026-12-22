"""Webhook receiver (spec §8.1, §15).

This is the app's only publicly reachable endpoint, so it is deliberately the dumbest code
in the repo. It does four things and nothing else: verify, deduplicate, log, enqueue.

Three constraints shape every line of it:

1. Shopify treats a response slower than ~5s as a failure, so no document work happens
   inline -- handlers run on a worker.
2. A 5xx makes Shopify retry for ~48 hours, so an unrecognised topic returns 200 and is
   marked Skipped rather than raising.
3. The endpoint is ``allow_guest=True``, so nothing may touch the database on behalf of the
   caller until the HMAC has verified.

Ordering note: the spec's §8.1 sketch verifies HMAC at step 2 and resolves the store at
step 3, but its own closing note corrects this -- the secret is per-store, so the store must
be resolved from the shop-domain header first. Resolution is a single indexed read of a
doctype we control, with no side effects, which is why it is safe to do pre-verification.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import frappe
from frappe.utils import now_datetime

#: Shopify's own cap is 20 MiB on some resources; anything near it is not a real webhook.
#: Capping before hashing keeps a hostile caller from making us digest arbitrary megabytes.
MAX_BODY_BYTES = 5 * 1024 * 1024

HEADER_HMAC = "X-Shopify-Hmac-Sha256"
HEADER_TOPIC = "X-Shopify-Topic"
HEADER_DOMAIN = "X-Shopify-Shop-Domain"
HEADER_WEBHOOK_ID = "X-Shopify-Webhook-Id"

#: Slash-form topic -> dotted path of the handler that processes it.
#: Each phase adds its handlers here. A topic with no entry is logged Skipped, which is why
#: subscribing to every topic up front is safe.
TOPIC_HANDLERS: dict[str, str] = {
	"orders/create": "shopify_integration.inbound.order.on_order_create",
	"orders/paid": "shopify_integration.inbound.order.on_order_paid",
	"orders/fulfilled": "shopify_integration.inbound.order.on_order_fulfilled",
	"orders/partially_fulfilled": "shopify_integration.inbound.order.on_order_fulfilled",
	"orders/cancelled": "shopify_integration.inbound.order.on_order_cancelled",
	"refunds/create": "shopify_integration.inbound.refund.on_refund_create",
	"products/create": "shopify_integration.inbound.product.on_product_create",
	"products/update": "shopify_integration.inbound.product.on_product_update",
	"products/delete": "shopify_integration.inbound.product.on_product_delete",
	# Drift detection only. This never writes ERPNext stock -- see inbound/inventory.py.
	"inventory_levels/update": "shopify_integration.inbound.inventory.on_inventory_level_update",
	"customers/create": "shopify_integration.inbound.customer.on_customer_create",
	"customers/update": "shopify_integration.inbound.customer.on_customer_update",
}


def verify_hmac(raw_body: bytes, secret: str, provided_hmac: str) -> bool:
	"""Constant-time HMAC-SHA256 (base64) check over the raw request body.

	Pure and dependency-free so it can be tested directly.

	``compare_digest`` rather than ``==``: a naive comparison returns as soon as two bytes
	differ, and that timing difference leaks the expected digest one byte at a time to a
	caller willing to make enough requests.
	"""
	if not secret or not provided_hmac:
		return False
	digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
	expected = base64.b64encode(digest).decode()
	return hmac.compare_digest(expected, provided_hmac)


def resolve_store(shop_domain: str) -> str | None:
	"""Find the enabled Shopify Store for a shop domain, or None.

	Multi-store from day one: the shop domain is what tells us *which* store's secret to
	verify against, so it is read before anything else.
	"""
	if not shop_domain:
		return None
	return frappe.db.get_value(
		"Shopify Store", {"shop_domain": shop_domain.strip().lower(), "enabled": 1}, "name"
	)


@frappe.whitelist(allow_guest=True)
def webhook():
	"""Receive, verify, deduplicate, log and enqueue one Shopify webhook."""
	request = frappe.local.request
	raw_body = request.get_data()

	if len(raw_body) > MAX_BODY_BYTES:
		return _respond(413, "Payload too large")

	headers = request.headers
	shop_domain = headers.get(HEADER_DOMAIN, "")
	topic = headers.get(HEADER_TOPIC, "")
	webhook_id = headers.get(HEADER_WEBHOOK_ID, "")
	provided_hmac = headers.get(HEADER_HMAC, "")

	store = resolve_store(shop_domain)
	if not store:
		# Unknown or disabled shop. 401 rather than 404: saying "no such store" would let an
		# unauthenticated caller enumerate which shops this site is connected to.
		return _respond(401, "Unauthorised")

	secret = frappe.get_cached_doc("Shopify Store", store).get_password("api_secret", raise_exception=False)
	if not verify_hmac(raw_body, secret or "", provided_hmac):
		frappe.logger("shopify_integration").warning(
			f"Rejected webhook with invalid HMAC for store {store} (topic {topic or 'unknown'})"
		)
		return _respond(401, "Unauthorised")

	# --- verified beyond this point; the payload is now trusted enough to store ---

	if not webhook_id:
		# Without an id there is no dedupe key, and Shopify's at-least-once delivery would
		# eventually double-post a document. Refusing is safer than guessing.
		return _respond(400, "Missing webhook id")

	if frappe.db.exists("Shopify Event Log", {"webhook_id": webhook_id}):
		# Redelivery of something already accepted. 200 without reprocessing: Shopify retries
		# for ~48h and duplicates are normal traffic, not an error.
		return _respond(200, "Duplicate")

	handler = TOPIC_HANDLERS.get(topic)
	try:
		event = _log_event(
			store=store,
			webhook_id=webhook_id,
			topic=topic,
			raw_body=raw_body,
			status="Queued" if handler else "Skipped",
		)
	except frappe.DuplicateEntryError:
		# Shopify delivers at least once and sometimes twice at the same instant. Both copies
		# pass the `exists` check above, and the loser's insert hits the unique index on
		# webhook_id. Left uncaught that is a 500, and a 5xx makes Shopify retry the same
		# webhook for about 48 hours. It is the same duplicate the check above already answers
		# with a 200.
		return _respond(200, "Duplicate")

	if not handler:
		return _respond(200, "Skipped")

	frappe.enqueue(
		run_handler,
		queue="default",
		job_id=f"shopify_webhook::{event}",
		deduplicate=True,
		enqueue_after_commit=True,
		event_log=event,
		handler=handler,
	)
	return _respond(200, "Queued")


def run_handler(event_log: str, handler: str):
	"""Run a webhook handler as Administrator.

	This endpoint is ``allow_guest=True``, so the request belongs to Guest -- and Frappe copies
	``frappe.session.user`` onto the background job, so the handler would run as Guest too.

	That fails, and not in a way ``ignore_permissions`` can rescue: building a Sales Order takes
	ERPNext through ``get_item_details``, which calls ``check_permission()`` on the Item itself,
	below the level any flag on the parent document reaches.

	Administrator is the right identity because the work is not being done on the caller's
	behalf. The caller is Shopify, which has no ERPNext user; the app is acting on its own
	configuration. Nothing here is derived from the session -- the handler reads only the stored
	event log -- so widening the identity grants the payload no new reach.
	"""
	frappe.set_user("Administrator")
	return frappe.get_attr(handler)(event_log=event_log)


@frappe.whitelist()
def retry_failed_events(limit: int = 50) -> int:
	"""Scheduled sweep: re-run inbound handlers that failed and are due another go.

	The outbound queue has retried since the beginning; the inbound side never did, so a
	webhook that failed for any reason at all stayed failed until a person opened the log.
	`reconcile_orders` only replays `orders/create`, so a dropped `orders/paid`,
	`orders/fulfilled` or `refunds/create` was simply lost.

	Bounded on both axes: `Shopify Event Log.MAX_ATTEMPTS` per event, and `limit` per sweep
	so a backlog of failures cannot crowd out live traffic.
	"""
	from shopify_integration.shopify_integration.doctype.shopify_event_log.shopify_event_log import (
		ShopifyEventLog,
	)

	due = frappe.get_all(
		"Shopify Event Log",
		filters={
			"status": "Error",
			"next_attempt_at": ["<=", now_datetime()],
			"attempts": ["<", ShopifyEventLog.MAX_ATTEMPTS],
		},
		order_by="next_attempt_at asc",
		limit=limit,
		pluck="name",
	)

	queued = 0
	for name in due:
		log = frappe.get_doc("Shopify Event Log", name)
		handler = TOPIC_HANDLERS.get(log.topic)
		if not handler:
			# Nothing to run it with. Stop considering it rather than asking every sweep.
			log.db_set("next_attempt_at", None, update_modified=False)
			continue

		log.db_set({"status": "Queued", "next_attempt_at": None}, update_modified=False)
		frappe.enqueue(
			run_handler,
			queue="default",
			job_id=f"shopify_webhook_retry::{name}",
			deduplicate=True,
			enqueue_after_commit=True,
			event_log=name,
			handler=handler,
		)
		queued += 1

	frappe.db.commit()
	return queued


#: How long an event may sit at Queued, with no job carrying it, before it counts as lost.
#: A worker restart takes seconds; a real backlog shows up as a job that is still queued.
LOST_AFTER_MINUTES = 15

#: Every job id that can be carrying an event log, as each enqueue site names it: the
#: webhook receiver, the retry sweep and its Retry button, and the nightly reconcile's replays.
EVENT_JOB_IDS = ("shopify_webhook::{}", "shopify_webhook_retry::{}", "shopify_replay::{}")


def _carried_by_a_job(event_log: str) -> bool | None:
	"""Whether a live job is carrying this event. None if the queue cannot be asked."""
	from frappe.utils.background_jobs import is_job_enqueued

	try:
		return any(is_job_enqueued(pattern.format(event_log)) for pattern in EVENT_JOB_IDS)
	except Exception:
		frappe.logger("shopify_integration").warning(
			f"Could not ask the queue about {event_log}; leaving it.", exc_info=True
		)
		return None


def requeue_lost_events(limit: int = 50) -> int:
	"""Run again the events whose job was lost before it ran.

	The receiver logs an event as Queued and hands it to a job. If the workers restart or
	crash in between, the job is gone and the log says Queued for ever: the sweep above only
	looks at Error, and the nightly reconcile only replays orders that are missing entirely.
	So a dropped `orders/paid`, `orders/fulfilled`, `orders/cancelled` or `refunds/create`
	was never processed -- the invoice stayed unpaid or the refund was never booked -- and
	nothing told anybody.

	Only after `LOST_AFTER_MINUTES`, and only once the queue confirms no job carries it, so
	an event that is merely waiting its turn behind a busy queue is never run twice. Each
	pick-up counts as an attempt, and one that has used them all is left visibly in Error
	rather than retried for ever.
	"""
	from frappe.utils import add_to_date

	from shopify_integration.shopify_integration.doctype.shopify_event_log.shopify_event_log import (
		ShopifyEventLog,
	)

	cutoff = add_to_date(now_datetime(), minutes=-LOST_AFTER_MINUTES, as_datetime=True)
	stale = frappe.get_all(
		"Shopify Event Log",
		filters={"status": "Queued", "creation": ["<", cutoff]},
		fields=["name", "topic", "attempts"],
		order_by="creation asc",
		limit=limit,
	)

	requeued = 0
	for row in stale:
		if _carried_by_a_job(row.name) is not False:
			# Still in the queue -- or the queue could not be asked, which is no reason to
			# risk running the same event twice.
			continue

		handler = TOPIC_HANDLERS.get(row.topic)
		attempts = (row.attempts or 0) + 1
		if not handler or attempts >= ShopifyEventLog.MAX_ATTEMPTS:
			frappe.db.set_value(
				"Shopify Event Log",
				row.name,
				{
					"status": "Error",
					"attempts": attempts,
					"next_attempt_at": None,
					"traceback": (
						f"Lost: this event was queued but its job never ran, and it was picked "
						f"up again {attempts} time(s) without finishing. Press Retry once the "
						f"workers are healthy."
						if handler
						else f"Lost, and there is no handler for {row.topic} to run it with."
					),
				},
				update_modified=False,
			)
			from shopify_integration.alerts import event_gave_up

			event_gave_up(row.name)
			continue

		frappe.db.set_value("Shopify Event Log", row.name, {"attempts": attempts}, update_modified=False)
		frappe.enqueue(
			run_handler,
			queue="default",
			job_id=f"shopify_webhook_retry::{row.name}",
			deduplicate=True,
			enqueue_after_commit=True,
			event_log=row.name,
			handler=handler,
		)
		frappe.logger("shopify_integration").warning(
			f"Re-queued {row.topic} event {row.name}: its job was lost before it ran (attempt {attempts})."
		)
		requeued += 1

	frappe.db.commit()
	return requeued


def _log_event(*, store: str, webhook_id: str, topic: str, raw_body: bytes, status: str) -> str:
	"""Persist the raw payload. Returns the Shopify Event Log name.

	The body is stored exactly as received so a Retry replays precisely what Shopify sent,
	and so support can read what actually arrived rather than our interpretation of it.
	"""
	try:
		payload = raw_body.decode("utf-8")
	except UnicodeDecodeError:
		payload = raw_body.decode("utf-8", errors="replace")

	doc = frappe.new_doc("Shopify Event Log")
	doc.store = store
	doc.webhook_id = webhook_id
	doc.topic = topic or "unknown"
	doc.payload = payload
	doc.status = status
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return doc.name


def _respond(status_code: int, message: str) -> dict:
	frappe.local.response["http_status_code"] = status_code
	return {"message": message}


def payload_of(event_log_name: str) -> dict:
	"""Parse a stored payload back into a dict, for handlers and for Retry."""
	raw = frappe.db.get_value("Shopify Event Log", event_log_name, "payload")
	if not raw:
		return {}
	try:
		return json.loads(raw)
	except ValueError:
		frappe.throw(f"Shopify Event Log {event_log_name} does not contain valid JSON")
		return {}
