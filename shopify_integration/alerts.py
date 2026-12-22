"""Telling a person when the app has stopped trying.

Everything here retries on its own for a while: the outbound queue, the inbound event sweep,
the nightly reconcile. When it finally gives up, it used to say so only in a log nobody
opens -- an order that never became a Sales Order, a payment with no invoice, a refund with
no credit note, all silent until a customer asked.

So the give-up points call `notify`, which leaves an in-app alert (the bell on the desk) for
the people named on the Shopify Store, once per thing that failed.

The in-app alert is the one that is always sent, because it needs nothing else to work. An
email copy is optional, off by default, and never queued while the site's email queue is
suspended: an alert must not add to a backlog someone has deliberately stopped.

Nothing personal goes into an alert -- no customer name, address, phone or email, and no
traceback, which can carry all of those. It names the document, the order number and the
kind of failure, and links to where the detail is.
"""

from __future__ import annotations

import json
import re

import frappe
from frappe.utils import cint, cstr

#: The inbound topics whose failure costs money or stock: an order, its payment, its
#: shipment, its cancellation, its refund.
ORDER_TOPICS = (
	"orders/create",
	"orders/paid",
	"orders/fulfilled",
	"orders/partially_fulfilled",
	"orders/cancelled",
	"refunds/create",
)

_WHAT = {
	"orders/create": "an order",
	"orders/paid": "an order's payment",
	"orders/fulfilled": "an order's shipment",
	"orders/partially_fulfilled": "an order's shipment",
	"orders/cancelled": "an order's cancellation",
	"refunds/create": "a refund",
}


def recipients(store: str) -> list[str]:
	"""The users to alert: those named on the store, else every System Manager.

	Falling back rather than staying quiet, because an alert with nobody to receive it is
	the silence this module exists to end. Read defensively: the field arrives with a
	migrate, and new code can run for a few minutes before that on a busy server.
	"""
	named = []
	if frappe.get_meta("Shopify Store").has_field("alert_recipients"):
		raw = cstr(frappe.db.get_value("Shopify Store", store, "alert_recipients"))
		for entry in re.split(r"[\s,;]+", raw):
			entry = entry.strip()
			if not entry:
				continue
			user = frappe.db.get_value("User", {"name": entry, "enabled": 1}, "name") or frappe.db.get_value(
				"User", {"email": entry, "enabled": 1}, "name"
			)
			if user and user not in named:
				named.append(user)
	if named:
		return named

	managers = frappe.get_all(
		"Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent", distinct=True
	)
	return sorted(
		user
		for user in managers
		if user not in ("Administrator", "Guest") and frappe.db.get_value("User", user, "enabled")
	)


def notify(store: str, subject: str, message: str, reference_doctype: str, reference_name: str) -> int:
	"""Alert each recipient once about this document. Returns how many alerts were made.

	Once means once: an event retried by hand and failing again is the same failure, and a
	second bell for it teaches people to ignore the bell.
	"""
	made = 0
	for user in recipients(store):
		if frappe.db.exists(
			"Notification Log",
			{
				"for_user": user,
				"document_type": reference_doctype,
				"document_name": reference_name,
				"subject": subject,
			},
		):
			continue
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"from_user": "Administrator",
				# "Alert" is the type Frappe never emails for, on every version this app runs on.
				"type": "Alert",
				"subject": subject,
				"email_content": message,
				"document_type": reference_doctype,
				"document_name": reference_name,
			}
		).insert(ignore_permissions=True)
		made += 1

	if made:
		_email(store, subject, message)
	return made


def _email(store: str, subject: str, message: str) -> None:
	"""The optional email copy. Off unless the store asks, and never into a suspended queue."""
	meta = frappe.get_meta("Shopify Store")
	if not meta.has_field("alert_by_email") or not frappe.db.get_value(
		"Shopify Store", store, "alert_by_email"
	):
		return
	if cint(frappe.db.get_default("suspend_email_queue")) == 1 or frappe.are_emails_muted():
		frappe.logger("shopify_integration").info(
			f"Not emailing the alert '{subject}': this site's email queue is suspended. The in-app "
			"alert was made."
		)
		return

	addresses = [
		frappe.db.get_value("User", user, "email") for user in recipients(store) if user != "Administrator"
	]
	addresses = [address for address in addresses if address]
	if addresses:
		frappe.sendmail(recipients=addresses, subject=subject, message=message)


def event_gave_up(event_log: str) -> None:
	"""Called when an order, payment, shipment, cancellation or refund event stops retrying."""
	log = frappe.db.get_value(
		"Shopify Event Log",
		event_log,
		["name", "store", "topic", "attempts", "payload", "traceback"],
		as_dict=True,
	)
	if not log or log.topic not in ORDER_TOPICS:
		return

	order = _order_label(log.payload)
	what = _WHAT.get(log.topic, log.topic)
	subject = f"Shopify: {what} could not be imported" + (f" ({order})" if order else "")
	message = (
		f"<p>{frappe.utils.escape_html(log.store)}: the {log.topic} event {log.name}"
		+ (f" for order {frappe.utils.escape_html(order)}" if order else "")
		+ f" failed and the app has stopped retrying it ({cint(log.attempts)} attempt(s)). "
		f"The error was {frappe.utils.escape_html(_error_kind(log.traceback))}.</p>"
		"<p>Open the Shopify Event Log to read the detail, put the cause right, and press "
		"Retry. Until then this order is not fully in ERPNext.</p>"
	)
	try:
		notify(log.store, subject, message, "Shopify Event Log", log.name)
	except Exception:
		# The alert must never become a second failure on top of the first.
		frappe.log_error(title=f"Shopify alert could not be made for {event_log}")


def _order_label(payload: str | None) -> str:
	"""The order's number, as the shop prints it: "#1023". Never anything about the buyer."""
	try:
		data = json.loads(payload or "{}")
	except ValueError:
		return ""
	name = cstr(data.get("name")).strip()
	if name:
		return name
	number = cstr(data.get("order_number") or "").strip()
	return f"#{number}" if number else ""


def _error_kind(traceback: str | None) -> str:
	"""The exception's class name, from the last line of a traceback. Its message is left
	out: it is where a customer's name or address would turn up."""
	lines = [line.strip() for line in cstr(traceback).strip().splitlines() if line.strip()]
	if not lines:
		return "not recorded"
	last = lines[-1]
	kind = last.split(":", 1)[0].strip()
	return kind.rsplit(".", 1)[-1] if re.fullmatch(r"[\w.]+", kind) else "a refusal (see the log)"
