"""How ERPNext's catalogue words are spelt on the storefront.

The shop's colour values and item groups were typed by hand over years: MAHEROON, Bottel
Green, PLAZO SET, values with trailing spaces. They are corrected here, on the way out to
Shopify, and nowhere else. ERPNext keeps its own spelling -- the names are on stock ledgers,
barcodes and bills -- so nothing in ERPNext is ever renamed.

The other direction matters just as much. Shopify echoes every product back, carrying the
corrected words, and the inbound writer must recognise "Maroon" as the MAHEROON it already
has. Otherwise it adds a new colour value, or a new Item Group, for every product published.
`erpnext_attribute_value` and `same_option_value` are that recognition.

Only the colour attribute is corrected. Sizes (XL, 3XL), design numbers and every other
attribute go out exactly as typed.
"""

from __future__ import annotations

from frappe.utils import cstr

#: The one Item Attribute whose values are corrected. Everything else is sent as typed.
COLOUR_ATTRIBUTE = "Colour"

#: What Shopify shows for an attribute a variant does not have. Shopify needs every variant of
#: a product to name a value for every option; ERPNext lets one colour of a design carry a
#: Design Number while the others carry none. Sent to Shopify only, and recognised on the way
#: back as "not there" -- never written into ERPNext.
MISSING_OPTION_VALUE = "Standard"

#: Misspellings the shop has, keyed by `_key`. Anything not listed is trimmed and title-cased.
COLOURS = {
	"maheroon": "Maroon",
	"dark maharoon": "Dark Maroon",
	"dark purrle": "Dark Purple",
	"bottel green": "Bottle Green",
	"lemmon yellow": "Lemon Yellow",
	"light musturd": "Light Mustard",
	"chiku colour": "Chiku",
	"blue &grey": "Blue & Grey",
	"mof": "Mauve",
}

#: Item Group -> Shopify product type, keyed by `_key`. The store's smart collections match
#: on these, so "Saree" must stay exactly "Saree".
PRODUCT_TYPES = {
	"saree": "Saree",
	"one peice": "One Piece",
	"two peice": "Two Piece",
	"three peice": "Three Piece",
	"long one peice": "Long One Piece",
	"plazo set": "Palazzo Set",
	"sarara set": "Sharara Set",
	"lahanga odhna": "Lehenga Odhna",
	"co-ord set": "Co-ord Set",
	"paint set": "Pant Set",
}


def _key(value) -> str:
	"""Spaces collapsed and case folded: "DARK GREEN " and "Dark Green" are one key."""
	return " ".join(cstr(value).split()).casefold()


def title_case(value) -> str:
	"""Each space-separated word capitalised, the rest of it lowercased.

	Not `str.title()`, which capitalises after every hyphen and apostrophe: "Co-Ord", "Men'S".
	"""
	return " ".join(word[:1].upper() + word[1:].lower() for word in cstr(value).split())


def shopify_colour(value) -> str:
	return COLOURS.get(_key(value)) or title_case(value)


def shopify_option_value(attribute, value) -> str:
	"""What a variant's attribute value is called on Shopify."""
	if cstr(attribute).strip().casefold() == COLOUR_ATTRIBUTE.casefold():
		return shopify_colour(value)
	return cstr(value).strip()


def shopify_product_type(item_group) -> str:
	"""What an Item Group is called as a Shopify product type."""
	if not cstr(item_group).strip():
		return ""
	return PRODUCT_TYPES.get(_key(item_group)) or title_case(item_group)


def is_missing_option_value(value) -> bool:
	"""Whether a Shopify option value is the stand-in this app sends for "no value"."""
	return _key(value) == _key(MISSING_OPTION_VALUE)


def same_option_value(attribute, one, other) -> bool:
	"""Whether two values are the same option once both are spelt as Shopify spells them."""
	return _key(shopify_option_value(attribute, one)) == _key(shopify_option_value(attribute, other))


def erpnext_attribute_value(attribute, value, existing: list[str]) -> str | None:
	"""The ERPNext value that Shopify's `value` stands for, or None if there is none.

	An exact match wins. Otherwise the first, alphabetically, of the values that Shopify
	would spell the same way -- "Maroon" finds MAHEROON. Several can: the shop has both
	"Bottel Green" and "Bottle Green". Either is the same colour to a customer, and choosing
	one of them is still better than inventing a third.
	"""
	value = cstr(value).strip()
	if value in existing:
		return value
	matches = sorted(candidate for candidate in existing if same_option_value(attribute, candidate, value))
	return matches[0] if matches else None
