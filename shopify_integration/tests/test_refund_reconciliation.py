"""A website refund must leave nothing open on the customer.

The refund payment used to be booked on account -- a Pay with no reference row -- because
ERPNext will not allocate one against a credit note when it is made. Both then stayed open:
the credit note at a negative outstanding, the payment with an unallocated amount, until an
accountant ran Payment Reconciliation by hand for every website refund. Outstanding and
ageing reports were wrong until then.

Built in the company's own currency, not on the order fixtures: those assume a USD company,
and on a site whose first company is INR they fail before reaching anything under test.
"""

from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from shopify_integration.inbound.refund import _reverse_payment, reconcile_refund

SIDE = "shopMoney"


class RefundCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from shopify_integration.tests.test_integration import SECRET_A, ensure_company, make_store

		cls.store = make_store("Test Store A", "test-a.myshopify.com", SECRET_A)
		cls.company = ensure_company()
		cls.currency = frappe.get_cached_value("Company", cls.company, "default_currency")
		cls.receivable = frappe.get_cached_value("Company", cls.company, "default_receivable_account")
		# A named account of its own, never "the first bank account": other tests here create
		# bank accounts too, and once one of those sorts first the store's default silently
		# becomes it -- which is how a COD test passed with the COD fix taken out.
		cls.bank = cls.ensure_account("ZZ Shopify Store Default")
		frappe.db.set_value("Shopify Store", cls.store, "cash_bank_account", cls.bank)
		cls.customer = cls._customer()
		cls.item = cls._item()
		frappe.db.commit()

	@classmethod
	def ensure_account(cls, account_name: str) -> str:
		"""A leaf Bank account by this exact name, under the company's cash or bank group."""
		existing = frappe.db.get_value(
			"Account", {"account_name": account_name, "company": cls.company}, "name"
		)
		if existing:
			return existing
		parent = (
			frappe.db.get_value(
				"Account", {"company": cls.company, "account_type": "Cash", "is_group": 0}, "parent_account"
			)
			or frappe.db.get_value(
				"Account", {"company": cls.company, "account_type": "Bank", "is_group": 1}, "name"
			)
			or frappe.db.get_value(
				"Account", {"company": cls.company, "root_type": "Asset", "is_group": 1}, "name"
			)
		)
		doc = frappe.new_doc("Account")
		doc.account_name, doc.company, doc.parent_account = account_name, cls.company, parent
		doc.account_type = "Bank"
		doc.insert(ignore_permissions=True)
		return doc.name

	@classmethod
	def _customer(cls):
		name = "ZZ Refund Reconcile Customer"
		if not frappe.db.exists("Customer", name):
			doc = frappe.new_doc("Customer")
			doc.customer_name = name
			doc.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
			doc.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
			doc.insert(ignore_permissions=True)
		return name

	@classmethod
	def _item(cls):
		from shopify_integration.tests.test_integration import with_hsn

		code = "ZZ-REFUND-RECON"
		if frappe.db.exists("Item", code):
			return code
		doc = frappe.new_doc("Item")
		doc.item_code, doc.item_name = code, code
		doc.item_group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		doc.stock_uom, doc.is_stock_item = "Nos", 0
		with_hsn(doc)
		doc.flags.ignore_mandatory = True
		doc.insert(ignore_permissions=True)
		# `.name`, not the code: on a site that names items by series they differ.
		return doc.name

	def setUp(self):
		self.store_doc = frappe.get_doc("Shopify Store", self.store)

	def tearDown(self):
		frappe.db.rollback()

	def _paid_invoice(self, qty=2, rate=4500, inclusive_tax=None):
		"""An invoice paid in full, as a website order is by the time it is refunded."""
		si = frappe.new_doc("Sales Invoice")
		si.customer, si.company, si.currency = self.customer, self.company, self.currency
		si.conversion_rate, si.debit_to = 1, self.receivable
		si.set_posting_time = 1
		si.append("items", {"item_code": self.item, "qty": qty, "rate": rate})
		if inclusive_tax:
			account = frappe.db.get_value(
				"Account", {"company": self.company, "account_type": "Tax", "is_group": 0}
			)
			if not account:
				self.skipTest("this company has no tax account to put a tax-inclusive line on")
			si.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": account,
					"description": "Tax included in price",
					"rate": inclusive_tax,
					"included_in_print_rate": 1,
				},
			)
		si.flags.ignore_mandatory = True
		si.insert(ignore_permissions=True)
		si.submit()

		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		received = get_payment_entry("Sales Invoice", si.name)
		received.paid_to = self.bank
		received.reference_no, received.reference_date = "SHOPIFY-PAID", si.posting_date
		received.insert(ignore_permissions=True)
		received.submit()
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount")), 0)
		return si

	def _credit_note(self, invoice, qty=None):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		note = make_return_doc("Sales Invoice", invoice.name)
		if qty is not None:
			for row in note.items:
				row.qty = -abs(qty)
		note.flags.ignore_mandatory = True
		note.insert(ignore_permissions=True)
		note.submit()
		return note

	def _refund(self, amount):
		"""What Shopify sends, reduced to what `_reverse_payment` reads."""
		return {
			"id": "gid://shopify/Refund/recon",
			"order": {"name": "#R1", "test": False},
			"transactions": {
				"nodes": [
					{
						"kind": "REFUND",
						"status": "SUCCESS",
						"amountSet": {SIDE: {"amount": f"{amount:.2f}", "currencyCode": self.currency}},
					}
				]
			},
		}

	def _refund_and_reconcile(self, note, amount):
		payment = _reverse_payment(self.store_doc, note.name, self._refund(amount), SIDE)
		self.assertTrue(payment, "no refund payment was booked")
		return payment, reconcile_refund(payment, note.name)

	def _ledger_balance(self, voucher_type, voucher_no):
		"""What every outstanding and ageing report sees for this voucher.

		Read from the Payment Ledger, not from the document. ERPNext links a credit note to a
		payment through a Journal Entry and never edits the Payment Entry itself, so its
		stored `unallocated_amount` keeps the original figure whether or not it is settled --
		exactly as it does when an accountant reconciles the pair by hand.
		"""
		return flt(
			frappe.db.sql(
				"""SELECT IFNULL(SUM(amount), 0) FROM `tabPayment Ledger Entry`
				   WHERE against_voucher_type = %s AND against_voucher_no = %s AND delinked = 0""",
				(voucher_type, voucher_no),
			)[0][0]
		)

	def _still_open(self, note, payment):
		"""What Payment Reconciliation itself would still offer an accountant."""
		recon = frappe.get_doc(
			{
				"doctype": "Payment Reconciliation",
				"company": self.company,
				"party_type": "Customer",
				"party": self.customer,
				"receivable_payable_account": self.receivable,
			}
		)
		recon.get_unreconciled_entries()
		open_ = {(r.reference_type, r.reference_name) for r in recon.payments}
		open_ |= {(r.invoice_type, r.invoice_number) for r in recon.invoices}
		return {("Sales Invoice", note.name), ("Payment Entry", payment)} & open_

	def assert_nothing_open(self, note, payment):
		self.assertEqual(
			flt(frappe.db.get_value("Sales Invoice", note.name, "outstanding_amount")),
			0,
			"the credit note is still open on the customer",
		)
		self.assertEqual(
			self._ledger_balance("Payment Entry", payment),
			0,
			"the refund payment is still open in the payment ledger",
		)
		self.assertEqual(
			self._still_open(note, payment),
			set(),
			"Payment Reconciliation still has these for an accountant to do by hand",
		)


class TestEveryRefundIsLinked(RefundCase):
	def test_a_full_refund(self):
		invoice = self._paid_invoice(qty=2, rate=4500)
		note = self._credit_note(invoice)
		payment, warning = self._refund_and_reconcile(note, 9000)

		self.assertIsNone(warning, warning)
		self.assert_nothing_open(note, payment)

	def test_a_partial_refund(self):
		"""One of two returned: a 4,500 credit note against a 9,000 invoice."""
		invoice = self._paid_invoice(qty=2, rate=4500)
		note = self._credit_note(invoice, qty=1)
		payment, warning = self._refund_and_reconcile(note, 4500)

		self.assertIsNone(warning, warning)
		self.assert_nothing_open(note, payment)

	def test_a_tax_inclusive_refund(self):
		"""The tax sits inside the price, so the credit note and the refund are the same 4,500."""
		invoice = self._paid_invoice(qty=1, rate=4500, inclusive_tax=5)
		self.assertEqual(flt(invoice.grand_total), 4500, "the tax should be inside the price")
		note = self._credit_note(invoice)
		payment, warning = self._refund_and_reconcile(note, 4500)

		self.assertIsNone(warning, warning)
		self.assert_nothing_open(note, payment)

	def test_the_two_are_linked_the_way_erpnext_links_them(self):
		"""A Credit Note journal between the pair -- what Payment Reconciliation itself writes."""
		invoice = self._paid_invoice(qty=1, rate=2000)
		note = self._credit_note(invoice)
		payment, _warning = self._refund_and_reconcile(note, 2000)

		links = frappe.db.sql(
			"""SELECT je.voucher_type, jea.reference_type, jea.reference_name
			   FROM `tabJournal Entry Account` jea
			   JOIN `tabJournal Entry` je ON je.name = jea.parent
			   WHERE je.docstatus = 1 AND jea.reference_name IN (%s, %s)""",
			(payment, note.name),
			as_dict=True,
		)
		self.assertEqual({row.voucher_type for row in links}, {"Credit Note"})
		self.assertEqual(
			{(row.reference_type, row.reference_name) for row in links},
			{("Payment Entry", payment), ("Sales Invoice", note.name)},
		)

	def test_a_refund_smaller_than_the_credit_note_leaves_only_the_difference(self):
		"""A 5,000 refund settled as 2,000 to the card: 3,000 is still genuinely owed."""
		invoice = self._paid_invoice(qty=1, rate=5000)
		note = self._credit_note(invoice)
		payment, warning = self._refund_and_reconcile(note, 2000)

		self.assertIsNone(warning, warning)
		self.assertEqual(self._ledger_balance("Payment Entry", payment), 0)
		self.assertEqual(
			flt(frappe.db.get_value("Sales Invoice", note.name, "outstanding_amount")),
			-3000,
			"the part not paid back is still owed to the customer, and must stay visible",
		)


class TestARefusalIsReportedNotRaised(RefundCase):
	def test_a_failure_names_both_documents_and_keeps_the_refund(self):
		"""The refund is booked correctly either way; a reconciliation that fails must not
		take the credit note and the payment down with it."""
		invoice = self._paid_invoice(qty=1, rate=3000)
		note = self._credit_note(invoice)
		payment = _reverse_payment(self.store_doc, note.name, self._refund(3000), SIDE)

		from unittest.mock import patch

		from erpnext.accounts.doctype.payment_reconciliation.payment_reconciliation import (
			PaymentReconciliation,
		)

		with patch.object(PaymentReconciliation, "reconcile", side_effect=frappe.ValidationError("nope")):
			warning = reconcile_refund(payment, note.name)

		self.assertIn(payment, warning)
		self.assertIn(note.name, warning)
		self.assertEqual(frappe.db.get_value("Payment Entry", payment, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Sales Invoice", note.name, "docstatus"), 1)
