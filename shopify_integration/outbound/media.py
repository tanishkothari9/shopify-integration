"""Every image an ERPNext Item has, mirrored onto its Shopify product. One way only.

ERPNext is the source of truth for which photographs a product has. Staff keep the main one
in the Item's Image field and the rest as attachments, and before this only the Image field
was ever sent -- so the second, third and fourth photograph of a saree existed in ERPNext
and nowhere a customer could see them, and clearing the Image field left the old picture on
the storefront for good.

Nothing here reads Shopify's images back into ERPNext. What it does read is which media the
app itself put there, recorded per file on the link, so that photography the merchant
uploaded in the Shopify admin is never moved and never deleted. That record is the whole
basis of the feature: without it the only safe rule is "touch nothing", which is where this
started.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote, urlparse

import frappe
from frappe.utils import cstr, get_datetime, get_url, now_datetime, time_diff_in_seconds

from shopify_integration.api.client import ShopifyClient, load_query
from shopify_integration.exceptions import PartialFailure, ShopifyError, ShopifyUserError

#: What Shopify will take as a product image. Anything else attached to the Item -- a PDF
#: size chart, a supplier's invoice -- is not a photograph and is left alone.
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")

#: Shopify's own ceiling on media per product.
MAX_MEDIA_PER_PRODUCT = 250

#: Media ids per `productDeleteMedia` call. The repair below can have hundreds to
#: remove, and Shopify refuses a list that long in one go.
MAX_DELETE_PER_CALL = 100

#: Variants read per product. A product cannot have more than 100 variants either.
VARIANT_PAGE = 100

#: How long a second sync of the same product waits for the first to finish. Long enough
#: to outlast a slow upload, short enough that a stuck lock does not hold a worker all day.
MEDIA_LOCK_TIMEOUT = 60

#: How long an upload has to be missing from the product's media before it is read
#: as deleted rather than still landing. Shopify surfaces a new media within seconds;
#: ten minutes is far past that and far short of a merchant noticing an image is back.
MEDIA_SETTLE_SECONDS = 600


# --------------------------------------------------------------------------------------
# What ERPNext says the product should have
# --------------------------------------------------------------------------------------


def public_url(file_url: str, subject: str) -> str | None:
	"""An absolute, publicly fetchable URL for one file, or None with a reason logged.

	Shopify fetches the image itself rather than accepting an upload, so the URL has to be
	reachable from the internet. Three things make that fail, and each is worth saying out
	loud rather than failing silently: there is no file; the file is private, so Frappe
	serves it only to a logged-in session and Shopify would store the login page as the
	product photo; or the site is only on localhost and there is nothing to fetch.
	"""
	file_url = cstr(file_url).strip()
	if not file_url:
		return None

	if file_url.startswith(("http://", "https://")):
		return file_url

	if is_private_file(file_url):
		frappe.logger("shopify_integration").info(
			f"Not sending {subject}'s image to Shopify: {file_url} is a private file, and "
			f"Shopify has no session to fetch it with. Re-upload it unticked as private."
		)
		return None

	base = cstr(get_url()).rstrip("/")
	host = urlparse(base).hostname or ""
	if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"):
		frappe.logger("shopify_integration").info(
			f"Not sending {subject}'s image to Shopify: this site is {base}, which Shopify "
			f"cannot reach. Set host_name in site_config to a public URL."
		)
		return None

	# The path is already URL-ish but filenames routinely carry spaces and commas.
	return base + quote(file_url, safe="/:@&=+$,-_.!~*'()")


def is_private_file(file_url: str) -> bool:
	"""Whether Frappe serves this file only to a logged-in session, so Shopify cannot fetch it."""
	return bool(frappe.db.exists("File", {"file_url": cstr(file_url).strip(), "is_private": 1}))


def _is_image(file_url: str) -> bool:
	return cstr(file_url).split("?")[0].lower().endswith(IMAGE_EXTENSIONS)


def image_attachments(item_code: str) -> list[str]:
	"""Every image file attached to the Item, oldest first.

	Oldest first because that is the order someone added them in, and it is the only order
	the attachment list offers that does not change when a file is renamed.
	"""
	return [
		row.file_url
		for row in frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Item", "attached_to_name": item_code},
			fields=["file_url", "is_private"],
			order_by="creation asc",
		)
		if row.file_url and _is_image(row.file_url)
	]


def desired_files(item_code: str) -> list[str]:
	"""The file_urls one Item should contribute, featured first.

	The Image field leads -- it is what ERPNext itself shows and what the merchant means by
	the product's photograph -- and the attachments follow. The same file counts once: the
	Image field is usually also an attachment, and uploading it twice would give the
	storefront a duplicate.
	"""
	ordered = []
	seen = set()
	for file_url in [cstr(frappe.db.get_value("Item", item_code, "image")), *image_attachments(item_code)]:
		file_url = cstr(file_url).strip()
		if file_url and file_url not in seen and _is_image(file_url):
			seen.add(file_url)
			ordered.append(file_url)
	return ordered


def sendable_files(item_code: str) -> list[str]:
	"""The Item's photographs Shopify can actually fetch: `desired_files` less the private ones.

	A phone photo kept on the Item as a private file is in `desired_files`, and is turned away
	when it is sent. Counted as a photo, it would put a colour on the shop with no picture.
	"""
	return [file_url for file_url in desired_files(item_code) if not is_private_file(file_url)]


def product_subject(item_code: str) -> str:
	"""The Item the Shopify product belongs to: a variant's template, or the item itself."""
	return cstr(frappe.db.get_value("Item", item_code, "variant_of")) or item_code


def media_plan(subject: str) -> dict:
	"""What the product should hold, in order, and which variant owns which file.

	The template's own images come first, so the storefront leads with the photograph set on
	the template, and each variant's images follow in variant order. A variant's image has
	to be on the product regardless -- Shopify will only attach media to a variant once the
	product already has it.
	"""
	order: list[str] = []
	seen: set[str] = set()

	def add(file_urls):
		for file_url in file_urls:
			if file_url not in seen:
				seen.add(file_url)
				order.append(file_url)

	add(desired_files(subject))

	by_variant = {}
	for variant in frappe.get_all(
		"Item", filters={"variant_of": subject, "disabled": 0}, order_by="item_code asc", pluck="name"
	):
		files = desired_files(variant)
		if files:
			by_variant[variant] = files
			add(files)

	return {"order": order, "by_variant": by_variant}


# --------------------------------------------------------------------------------------
# What the app put there, recorded per file
# --------------------------------------------------------------------------------------


def read_record(link_name: str) -> dict[str, dict]:
	"""file_url -> {"id": media gid, "at": when this app uploaded it}.

	Two forms are read. The original was a bare `{file_url: gid}`; entries written from
	now on carry the upload time beside the id, because that timestamp is the only thing
	that distinguishes media Shopify has not listed *yet* from media the merchant has
	deleted. An entry with no time is treated as long settled, which is the behaviour those
	entries already had.
	"""
	raw = frappe.db.get_value("Shopify Item Link", link_name, "app_media")
	if not raw:
		return {}
	try:
		recorded = json.loads(raw)
	except (TypeError, ValueError):
		return {}
	if not isinstance(recorded, dict):
		return {}

	record = {}
	for file_url, value in recorded.items():
		if not file_url:
			continue
		if isinstance(value, dict):
			gid, at = cstr(value.get("id")), cstr(value.get("at")) or None
		else:
			gid, at = cstr(value), None
		if gid:
			record[cstr(file_url)] = {"id": gid, "at": at}
	return record


def owned_media(link_name: str) -> dict[str, str]:
	"""file_url -> Shopify media id, for media this app created."""
	return {file_url: entry["id"] for file_url, entry in read_record(link_name).items()}


def _record_owned(link_name: str, record: dict[str, dict]) -> None:
	frappe.db.set_value(
		"Shopify Item Link",
		link_name,
		"app_media",
		json.dumps(record, indent=0, sort_keys=True) if record else None,
		update_modified=False,
	)


def _settled(at: str | None) -> bool:
	"""Whether enough time has passed that Shopify would be listing this media by now.

	Before this, an absence is Shopify being slow. After it, an absence is a deletion.
	"""
	if not at:
		return True
	try:
		return time_diff_in_seconds(now_datetime(), get_datetime(at)) > MEDIA_SETTLE_SECONDS
	except Exception:
		return True


# --------------------------------------------------------------------------------------
# The sync
# --------------------------------------------------------------------------------------


def _product_media_nodes(client: ShopifyClient, product_gid: str) -> list[dict]:
	data = client.execute(load_query("product_media"), {"id": product_gid}, cost_hint=10)
	product = data.get("product") or {}
	return [node for node in ((product.get("media") or {}).get("nodes") or []) if node.get("id")]


def _variant_media(client: ShopifyClient, product_gid: str) -> dict[str, list[str]]:
	"""variant gid -> the media already attached to it.

	Its own call, and only made when there is a variant image to attach: asking for it
	alongside the product's media is a connection inside a connection, and Shopify charges
	the product of the two.
	"""
	attached = {}
	for node in client.paginate(
		load_query("product_variant_media"),
		{"id": product_gid},
		"product.variants",
		cost_hint=20,
	):
		if node.get("id"):
			attached[node["id"]] = [
				m["id"] for m in ((node.get("media") or {}).get("nodes") or []) if m.get("id")
			]
	return attached


def _create(
	client: ShopifyClient,
	product_gid: str,
	sources: list[tuple[str, str]],
	subject: str,
	alts: dict[str, str] | None = None,
) -> dict:
	"""Upload images and return file_url -> media id for the ones Shopify accepted.

	The alt text goes on at upload. It cannot go on afterwards: Shopify processes media
	asynchronously and refuses `productUpdateMedia` with "Non-ready media cannot be
	updated" until it finishes, which is never true in the same pass that created it. Sent
	here it is simply part of the upload, and the merchant's words are on the image from
	the moment the storefront can show it.
	"""
	if not sources:
		return {}

	alts = alts or {}
	result = client.execute(
		load_query("product_create_media"),
		{
			"productId": product_gid,
			"media": [
				{
					"originalSource": url,
					"mediaContentType": "IMAGE",
					"alt": alts.get(file_url) or subject,
				}
				for file_url, url in sources
			],
		},
		cost_hint=10 + len(sources),
	)
	payload = result.get("productCreateMedia") or {}
	errors = payload.get("mediaUserErrors") or []
	if errors:
		raise MediaSyncError(f"{subject}: Shopify refused the images -- {_readable(errors)}")

	# Shopify returns them in the order they were sent.
	created = [node for node in (payload.get("media") or []) if node.get("id")]
	return {file_url: node["id"] for (file_url, _url), node in zip(sources, created, strict=False)}


def _readable(errors: list[dict]) -> str:
	return "; ".join(
		filter(
			None,
			(f"{cstr(e.get('code') or '').lower() or 'error'}: {cstr(e.get('message'))}" for e in errors),
		)
	)


class MediaSyncError(frappe.ValidationError):
	"""An image ERPNext holds did not end up on the product, and somebody should know."""


class MediaNotReady(ShopifyError):
	"""A variant's photo is on its way, but Shopify has not finished processing it.

	Retryable: Shopify attaches only media it has processed, which a photo uploaded a moment
	ago never is. The row is tried again shortly, and the photo is attached then.
	"""

	retryable = True


def sync_item_media(client: ShopifyClient, store_doc, item_code: str) -> dict:
	"""Make one Shopify product's images match what ERPNext holds.

	Uploads what is new, deletes the app's own media whose file ERPNext no longer has, puts
	the main image first, and attaches each variant's image to that variant. Media the
	merchant added in the Shopify admin is not in the app's record, so none of the three
	touch it.

	Held behind a lock per product, for the same reason creating one is. Everything below
	reads the product's media, decides from it, and writes back -- so two of these running
	together both read "no images yet" and both upload. Seen on a live store: a queued row
	and a direct call overlapped and left six images where three belong, with only three in
	the ownership record and the other three orphaned as the merchant's for ever, taking up
	room against the 250 ceiling and never removable by the app.
	"""
	from frappe.utils.synchronization import filelock

	from shopify_integration.outbound.product import product_link_for

	if not store_doc.sync_item_images:
		return {"skipped": "image sync is off for this store"}

	subject = product_subject(item_code)
	link = product_link_for(store_doc.name, subject)
	if not link or not link.product_gid:
		return {"skipped": f"{subject} has no Shopify product"}

	with filelock(f"shopify-media-{store_doc.name}-{subject}"[:120], timeout=MEDIA_LOCK_TIMEOUT):
		return _sync_media_unlocked(client, store_doc, subject, link)


def _sync_media_unlocked(client: ShopifyClient, store_doc, subject: str, link) -> dict:
	"""The sync itself. Only ever called with the product's lock held."""

	plan = media_plan(subject)
	on_product = {node["id"]: node for node in _product_media_nodes(client, link.product_gid)}

	# The record exactly as written. Nothing still in it is ever uploaded a second time,
	# which is the single rule that keeps this idempotent -- see `sources` below.
	record = read_record(link.name)

	# An entry Shopify is not showing is one of two things, and they look identical:
	# media this app created moments ago that has not surfaced on the product yet, or
	# media the merchant deleted in the admin. Only time tells them apart.
	#
	# Reading every absence as the second produced 202 images on one product: each pass
	# could not yet see the three it had just uploaded, concluded it owned nothing,
	# uploaded them again, and left the previous copies behind as the merchant's for ever.
	# Reading every absence as the first would be the opposite mistake -- an image the
	# merchant deleted would never come back, silently, and this app's whole claim is that
	# the shop shows what ERPNext holds.
	for file_url, entry in list(record.items()):
		if entry["id"] not in on_product and _settled(entry["at"]):
			record.pop(file_url)

	recorded = {file_url: entry["id"] for file_url, entry in record.items()}

	# The part of the record Shopify is showing right now. Everything destructive below is
	# limited to this; nothing below decides what to *upload* from it.
	live = {url: gid for url, gid in recorded.items() if gid in on_product}

	failures = []

	# Processing is asynchronous, so a FAILED image is only ever discovered on a later pass.
	# Taking it down and forgetting it is what lets a corrected file be uploaded again; the
	# reason is reported so a file Shopify will never accept does not just vanish quietly.
	failed = {url: gid for url, gid in live.items() if cstr(on_product[gid].get("status")) == "FAILED"}
	for url, gid in failed.items():
		reason = _readable(on_product[gid].get("mediaErrors") or []) or "Shopify gave no reason"
		failures.append(f"{subject}: Shopify could not process {url} -- {reason}")
		live.pop(url, None)
		recorded.pop(url, None)
		record.pop(url, None)

	# Merchant media counts against the ceiling too, so what is left is what the app may use.
	# Measured against the whole record, not just the visible part: media in flight is ours
	# and must not be counted as somebody else's.
	theirs = [gid for gid in on_product if gid not in recorded.values()]
	room = max(MAX_MEDIA_PER_PRODUCT - len(theirs), 0)
	wanted = _in_merchants_order(subject, store_doc, plan["order"])[:room]
	if len(plan["order"]) > room:
		failures.append(
			f"{subject}: {len(plan['order']) - room} image(s) left off -- the product is at "
			f"Shopify's limit of {MAX_MEDIA_PER_PRODUCT} media, {len(theirs)} of them added in Shopify."
		)

	# From `live` only: a media id Shopify is not showing cannot be deleted, and asking it
	# to be is how a perfectly good upload gets reported as a failure.
	to_delete = [gid for url, gid in live.items() if url not in wanted] + list(failed.values())
	if to_delete:
		result = client.execute(
			load_query("product_delete_media"),
			{"productId": link.product_gid, "mediaIds": to_delete},
			cost_hint=10,
		)
		payload = result.get("productDeleteMedia") or {}
		errors = payload.get("mediaUserErrors") or []
		if errors:
			failures.append(f"{subject}: Shopify refused to remove an image -- {_readable(errors)}")

		# Only what Shopify says it actually deleted. Forgetting a media id that is still on
		# the product is worse than leaving the record: the next sync sees media it has no
		# record of, reads it as the merchant's own, and will never delete it or count it
		# against the ceiling again.
		gone = set(payload.get("deletedMediaIds") or [])
		live = {url: gid for url, gid in live.items() if gid not in gone}
		recorded = {url: gid for url, gid in recorded.items() if gid not in gone}
		record = {url: entry for url, entry in record.items() if entry["id"] not in gone}

	sources = []
	for file_url in wanted:
		# Against the whole record, including media Shopify has not surfaced yet. A file
		# this app has already uploaded is never uploaded again, PROCESSING or not.
		if file_url in recorded or file_url in failed:
			# Not `failed`: Shopify has just told us it cannot process that exact file, and
			# sending it again in the same breath would only fail again. The record of it is
			# gone, so the next thing that touches the item tries once more -- which is what
			# makes a corrected file reach the shop without a permanently broken one being
			# re-uploaded on a loop.
			continue
		url = public_url(file_url, subject)
		if url:
			sources.append((file_url, url))

	from shopify_integration.outbound.content import desired_image_alts

	wanted_alts = desired_image_alts(frappe.get_cached_doc("Item", subject)) if store_doc.get(
		"sync_website_content"
	) else {}
	created = _create(client, link.product_gid, sources, subject, wanted_alts)
	stamp = cstr(now_datetime())
	for file_url, gid in created.items():
		record[file_url] = {"id": gid, "at": stamp}
	_record_owned(link.name, record)

	# Committed here, against the usual rule that a handler leaves committing to the drain.
	# Ownership has to outlive anything that can fail after this point: the two calls below
	# both can, and a rollback that takes the record with it leaves the images on Shopify
	# with nothing claiming them. They then read as the merchant's own for ever -- never
	# deleted, never replaced, and counted against the 250 ceiling.
	if created:
		frappe.db.commit()

	# Only what Shopify is known to be holding: what it was already showing, plus what it
	# has just confirmed creating. Anything still in flight is left for the next pass, so
	# neither call can be asked to reorder or attach a media id Shopify will not accept yet.
	usable = {**live, **created}
	_feature_the_main_image(client, link.product_gid, wanted, usable, on_product, created)
	ready = {gid for gid, node in on_product.items() if cstr(node.get("status")) == "READY"}
	uploaded = {file_url: entry["id"] for file_url, entry in record.items()}
	attached, waiting = _attach_to_variants(client, store_doc.name, link.product_gid, plan, uploaded, ready)
	failures += _apply_alt_text(client, store_doc, subject, link, usable, on_product)

	return {
		"added": len(created),
		"removed": len(to_delete),
		"variants": attached,
		"waiting": waiting,
		"failures": failures,
	}


def _feature_the_main_image(client, product_gid, wanted, owned, on_product, created) -> bool:
	"""Move ERPNext's main image to position 0, if it is not already there.

	Only that one move. The app's images are created in ERPNext's order, so they are already
	in it; reshuffling the rest would displace whatever arrangement the merchant made of
	their own photographs for the sake of nothing.
	"""
	if not wanted:
		return False
	featured = owned.get(wanted[0])
	if not featured:
		return False

	# A media id just created is at the end of the product's list, so it always needs moving.
	order = [gid for gid in on_product]
	if featured not in created.values() and order and order[0] == featured:
		return False

	result = client.execute(
		load_query("product_reorder_media"),
		{"id": product_gid, "moves": [{"id": featured, "newPosition": "0"}]},
		cost_hint=10,
	)
	errors = (result.get("productReorderMedia") or {}).get("mediaUserErrors") or []
	if errors:
		# Not fatal -- every image is on the product, one of them is in the wrong place --
		# but silence here is how the main photograph stays wrong for ever.
		frappe.logger("shopify_integration").warning(
			f"{product_gid}: could not feature the main image -- {_readable(errors)}"
		)
		return False
	return True


def _attach_to_variants(client, store, product_gid, plan, uploaded, ready) -> tuple[int, int]:
	"""Give each variant its first image, where it has none yet. Returns (attached, waiting).

	One each: Shopify holds a single media per variant, and refuses a second in the same call
	or a later one -- and one refusal attaches nothing for any variant in the call. Every
	image still goes on the product; only the first is the variant's own.

	Only once Shopify has processed it. A photo uploaded in this same pass never has been,
	nor has one from an earlier pass that the product is not showing yet; those count as
	waiting, and the queue tries the row again shortly.
	"""
	if not plan["by_variant"]:
		return 0, 0

	already = _variant_media(client, product_gid)
	variant_media = []
	waiting = 0
	for item_code, files in plan["by_variant"].items():
		variant_gid = frappe.db.get_value(
			"Shopify Item Link", {"store": store, "item_code": item_code}, "variant_gid"
		)
		if not variant_gid or already.get(variant_gid):
			continue
		# The first, not the first already on the product: one attached in its place would
		# hold the variant, and the first would never get there.
		first = uploaded.get(files[0])
		if not first:
			# Never uploaded -- not public, over the ceiling, or refused, each reported where
			# it happened. Waiting would not change it.
			continue
		if first in ready:
			variant_media.append({"variantId": variant_gid, "mediaIds": [first]})
		else:
			waiting += 1

	if not variant_media:
		return 0, waiting

	try:
		result = client.execute(
			load_query("product_variant_append_media"),
			{"productId": product_gid, "variantMedia": variant_media},
			cost_hint=10 + len(variant_media),
		)
	except ShopifyUserError as exc:
		if not _not_ready(exc):
			raise
		# Read as processed, refused as not: nothing in the call was attached, so all of it
		# waits for the next try.
		return 0, waiting + len(variant_media)
	errors = (result.get("productVariantAppendMedia") or {}).get("userErrors") or []
	if errors:
		raise MediaSyncError(f"attaching variant images failed -- {_readable(errors)}")
	return len(variant_media), waiting


def _not_ready(exc: ShopifyUserError) -> bool:
	"""Whether Shopify refused because it is still processing the media."""
	return any(cstr(error.get("code")) == "NON_READY_MEDIA" for error in exc.user_errors) or (
		"non-ready media" in cstr(exc).lower()
	)


# --------------------------------------------------------------------------------------
# The queue
# --------------------------------------------------------------------------------------


def push_media(store: str, rows: list[dict]) -> None:
	"""Queue handler for the ``media`` operation.

	One product per row, because a product's media is read and written whole and batching
	two of them would save nothing.
	"""
	store_doc = frappe.get_cached_doc("Shopify Store", store)
	if not store_doc.sync_item_images:
		return

	client = ShopifyClient.for_store(store)

	# Per row, so one product whose images Shopify will not take cannot fail the images of
	# every other product claimed alongside it.
	failures: dict[str, Exception] = {}
	for row in rows:
		item_code = cstr(row.get("ref_docname"))
		if not item_code or not frappe.db.exists("Item", item_code):
			continue
		try:
			outcome = sync_item_media(client, store_doc, item_code)
			reported = outcome.get("failures") or []
			waiting = outcome.get("waiting") or 0
			if reported:
				if waiting:
					reported.append(
						f"{waiting} colour photo(s) still being processed by Shopify were not "
						"attached; requeue this row once the problem above is fixed."
					)
				raise MediaSyncError("\n".join(reported))
			if waiting:
				raise MediaNotReady(
					f"{item_code}: {waiting} colour photo(s) still being processed by Shopify; "
					"they are attached on the next try."
				)
		except Exception as exc:
			failures[row["name"]] = exc

	if failures:
		# Everything that did work is already written. Raising afterwards is what puts the
		# reason somewhere a person will see it -- on the queue row, in plain words.
		frappe.db.commit()
		raise PartialFailure(failures)


def enqueue_media(store: str, item_code: str) -> str | None:
	"""Queue one product's images. Keyed on the product's item, so a template with twelve
	variants is one row however many of them changed at once."""
	from shopify_integration.sync.engine import enqueue_sync

	store_doc = frappe.get_cached_doc("Shopify Store", store)
	if not store_doc.sync_item_images:
		return None

	subject = product_subject(item_code)
	return enqueue_sync(
		store,
		"media",
		dedupe_key=f"media:{store}:{subject}",
		ref_doctype="Item",
		ref_docname=subject,
	)


def enqueue_for_item(item_code: str) -> int:
	"""Queue every store that sells this item. One indexed read when none do, which is the
	common case on a catalogue where most items were never published."""
	queued = 0
	subject = product_subject(item_code)

	# A template has no link of its own -- it has no Shopify variant to point at -- so its
	# children carry `template_item` instead. Looking only at item_code finds nothing for a
	# template, and the images staff attach to the template are the product's lead
	# photographs, so they were the ones that never shipped.
	stores = set(
		frappe.get_all(
			"Shopify Item Link", filters={"item_code": ["in", [item_code, subject]]}, pluck="store"
		)
	) | set(frappe.get_all("Shopify Item Link", filters={"template_item": subject}, pluck="store"))

	for store in stores:
		if enqueue_media(store, item_code):
			queued += 1
	return queued


def on_item_change(doc, method=None) -> None:
	"""doc_event on Item. Only when the Image field actually moved.

	Every other save -- a weight, a description, a reorder level -- must cost nothing here.
	"""
	from shopify_integration.catalogue.echo import is_echo

	if is_echo(doc) or doc.get("__islocal"):
		return
	if not doc.has_value_changed("image"):
		return
	enqueue_for_item(doc.name)


def on_file_change(doc, method=None) -> None:
	"""doc_event on File, for attachments added to or removed from an Item."""
	if cstr(doc.get("attached_to_doctype")) != "Item":
		return
	item_code = cstr(doc.get("attached_to_name"))
	if not item_code or not _is_image(cstr(doc.get("file_url"))):
		return
	if not frappe.db.exists("Item", item_code):
		return
	enqueue_for_item(item_code)


# --------------------------------------------------------------------------------------
# One-off repair
# --------------------------------------------------------------------------------------


def _stem(url: str) -> str:
	"""The filename behind a URL, without its query string or extension, lowercased."""
	path = urlparse(cstr(url)).path
	return Path(path).stem.lower()


#: Shopify will not hold two files under one name, so a re-upload of the same file lands as
#: `saree-red_a1b2c3.jpg` or `saree-red_2.jpg` beside the original `saree-red.jpg`. This is
#: what recognises the second as a copy of the first.
_SUFFIXED = re.compile(r"^(?P<stem>.+?)_[0-9a-f]{4,}$|^(?P<numbered>.+?)_\d{1,3}$", re.IGNORECASE)


def _original_stem(stem: str) -> str:
	match = _SUFFIXED.match(stem)
	if not match:
		return stem
	return match.group("stem") or match.group("numbered") or stem


def prune_duplicate_media(store: str, item_code: str, apply: bool = False) -> dict:
	"""Remove copies of this app's own images from one product. Dry run unless `apply`.

	Written for the 3 October fault, where a product finished with 202 media against three
	owned records: every pass re-uploaded the same three files because it could not yet see
	the ones it had just created, and each previous copy was left behind looking like the
	merchant's own photography -- never deleted, never replaced, counted against Shopify's
	ceiling of 250 for ever.

	The loop itself is fixed; this clears up after it. A media is only ever a candidate when
	its CDN filename is the app's own file under one of Shopify's duplicate suffixes, and
	the media actually recorded in `app_media` is always kept. Anything whose name this does
	not recognise is the merchant's and is not touched.

	Scoped to the single item asked for. There is no "every product" form on purpose: this
	deletes things, it was written in a hurry for one fault, and a typo must not be able to
	strip a catalogue.

	Run it with::

	    bench --site <site> execute shopify_integration.outbound.media.prune_duplicate_media \\
	        --kwargs "{'store': 'Lunar India', 'item_code': 'STOITEM202605581'}"

	and again with ``'apply': True`` once the list reads correctly.
	"""
	from shopify_integration.outbound.product import product_link_for

	store_doc = frappe.get_cached_doc("Shopify Store", store)
	subject = product_subject(item_code)
	link = product_link_for(store, subject)
	if not link or not link.product_gid:
		return {"error": f"{subject} has no Shopify product on {store}"}

	client = ShopifyClient.for_store(store)
	recorded = owned_media(link.name)
	keep = set(recorded.values())
	ours = {_original_stem(_stem(url)) for url in recorded}

	data = client.execute(load_query("product_media_files"), {"id": link.product_gid}, cost_hint=10)
	nodes = [n for n in (((data.get("product") or {}).get("media") or {}).get("nodes") or []) if n.get("id")]

	duplicates = []
	for node in nodes:
		if node["id"] in keep:
			continue
		stem = _stem((node.get("image") or {}).get("url"))
		if stem and _original_stem(stem) in ours:
			duplicates.append({"id": node["id"], "file": stem, "status": node.get("status")})

	report = {
		"product": link.product_gid,
		"item_code": subject,
		"media_on_product": len(nodes),
		"recorded_as_ours": len(recorded),
		"duplicates": duplicates,
		"applied": False,
	}
	if not duplicates or not apply:
		return report

	# In Shopify's own batches rather than one call of 199 ids, which it refuses.
	deleted = []
	ids = [d["id"] for d in duplicates]
	for start in range(0, len(ids), MAX_DELETE_PER_CALL):
		batch = ids[start : start + MAX_DELETE_PER_CALL]
		result = client.execute(
			load_query("product_delete_media"),
			{"productId": link.product_gid, "mediaIds": batch},
			cost_hint=10 + len(batch),
		)
		payload = result.get("productDeleteMedia") or {}
		errors = payload.get("mediaUserErrors") or []
		if errors:
			raise MediaSyncError(f"{subject}: Shopify refused to remove a copy -- {_readable(errors)}")
		deleted.extend(payload.get("deletedMediaIds") or [])

	frappe.db.commit()
	report["applied"] = True
	report["deleted"] = len(deleted)
	return report


def _apply_alt_text(
	client: ShopifyClient, store_doc, subject: str, link, usable: dict, on_product: dict
) -> list[str]:
	"""Alt text and storefront order, for media this app owns.

	Done here rather than from the product push because this is the only place that knows
	the media ids: the product update runs before the images have been uploaded, finds an
	empty ownership record, and would silently set alt text on nothing. The merchant's own
	photography is not in `usable` and keeps the alt text they wrote for it.
	"""
	from shopify_integration.outbound.content import desired_image_alts, desired_image_order

	if not store_doc.get("sync_website_content") or not usable:
		return []

	item = frappe.get_cached_doc("Item", subject)
	failures = []

	# Only READY media. Shopify refuses to update anything still processing -- "Non-ready
	# media cannot be updated" -- and an image uploaded moments ago never is. The alt text
	# for those went on at upload; this is for the ones whose text changed afterwards.
	ready = {
		file_url: media_id
		for file_url, media_id in usable.items()
		if cstr((on_product.get(media_id) or {}).get("status")) == "READY"
	}

	updates = [
		{"id": ready[file_url], "alt": alt}
		for file_url, alt in desired_image_alts(item).items()
		if file_url in ready and cstr((on_product.get(ready[file_url]) or {}).get("alt")) != alt
	]
	if updates:
		result = client.execute(
			load_query("product_update_media"),
			{"productId": link.product_gid, "media": updates},
			cost_hint=10 + len(updates),
		)
		errors = (result.get("productUpdateMedia") or {}).get("mediaUserErrors") or []
		failures += [f"{subject}: alt text -- {_readable([error])}" for error in errors]

	order = [ready[file_url] for file_url in desired_image_order(item) if file_url in ready]
	if order:
		result = client.execute(
			load_query("product_reorder_media"),
			{"id": link.product_gid, "moves": [
				{"id": media_id, "newPosition": str(index)} for index, media_id in enumerate(order)
			]},
			cost_hint=10,
		)
		errors = (result.get("productReorderMedia") or {}).get("mediaUserErrors") or []
		failures += [f"{subject}: image order -- {_readable([error])}" for error in errors]

	return failures


def _in_merchants_order(subject: str, store_doc, files: list[str]) -> list[str]:
	"""The images in the order the merchant asked for, where they have asked.

	Applied before uploading, because Shopify lists media in the order it was created and
	will not reorder anything still processing -- which, on the pass that creates them, is
	all of them. Ordering them here means the storefront is right the first time instead of
	waiting for a later sync that nothing would have asked for.

	Files with no position keep their existing place, after the ones that have one: the
	Image field first and then attachments oldest-first, which is what `media_plan` built.
	"""
	from shopify_integration.outbound.content import desired_image_order

	if not store_doc.get("sync_website_content"):
		return files

	try:
		positions = desired_image_order(frappe.get_cached_doc("Item", subject))
	except frappe.DoesNotExistError:
		return files
	if not positions:
		return files

	ranked = {file_url: rank for rank, file_url in enumerate(positions)}
	return sorted(files, key=lambda f: (ranked.get(f, len(ranked)), files.index(f)))
