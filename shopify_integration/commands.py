"""Bench commands.

Operational commands an administrator runs deliberately, from a terminal.
"""

from __future__ import annotations

import json

import click
import frappe
from frappe.commands import get_site, pass_context


@click.command("shopify-reconcile")
@click.option("--store", help="One store, or omit for every enabled store.")
@pass_context
def shopify_reconcile(context, store):
	"""Run the drift check now instead of waiting for tonight."""
	from shopify_integration.sync import reconcile

	site = get_site(context)
	frappe.init(site=site)
	frappe.connect()
	try:
		result = reconcile.reconcile_store(store) if store else reconcile.reconcile_all_stores()
		click.echo(json.dumps(result, indent=2, default=str))
	finally:
		frappe.destroy()


@click.command("shopify-set-piece-weights")
@click.option("--store", required=True, help="The Shopify Store to weigh, by name.")
@click.option(
	"--apply",
	is_flag=True,
	help="Write the weights. Without it nothing is changed: the pieces are only read and counted.",
)
@pass_context
def shopify_set_piece_weights(context, store, apply):
	"""Give every piece on Shopify 1 kg, for shipping by the piece. Only the weight is sent;
	a piece that already has a weight is left alone. Run it once without --apply first."""
	from shopify_integration.outbound.piece_weight import set_piece_weights

	site = get_site(context)
	frappe.init(site=site)
	frappe.connect()
	try:
		if not frappe.db.exists("Shopify Store", store):
			raise click.ClickException(f"No Shopify Store called {store!r} on {site}.")
		result = set_piece_weights(store, apply=apply)
		counts = result["counts"]
		click.echo(
			f"{store}: {result['pieces']} pieces linked. "
			+ (
				f"done {counts['done']}, skipped {counts['skipped']}, failed {counts['failed']}."
				if apply
				else f"DRY RUN, nothing written: {counts['to_set']} would get 1 kg, "
				f"skipped {counts['skipped']} (already weighed), failed {counts['failed']}."
			)
		)
		for entry in result["skipped"]:
			click.echo(f"  skipped {entry['item_code']}: already {entry['weight']}")
		for entry in result["failed"]:
			click.echo(f"  failed {entry['item_code']}: {entry['reason']}")
	finally:
		frappe.destroy()


commands = [
	shopify_reconcile,
	shopify_set_piece_weights,
]
