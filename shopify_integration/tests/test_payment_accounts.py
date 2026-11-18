"""Money lands in the account of the gateway that took it, and leaves from there.

Every payment used to go into the one Cash / Bank Account -- on the live store "Razorpay -
VCJ". A cash-on-delivery order, where the courier collects and pays the shop later, would
have been booked as Razorpay money, and the Razorpay account would never have matched
Razorpay's settlements again.
"""

from __future__ import annotations

import frappe
from frappe.utils import flt

from shopify_integration.inbound.order import _create_payment_entry, payment_account
from shopify_integration.inbound.refund import _reverse_payment, refund_account
from shopify_integration.tests.test_refund_reconciliation import SIDE, RefundCase

RAZORPAY = "01 Cards, UPI, NB, Wallets by Razorpay"
COD = "Cash on Delivery (COD)"


def money(amount):
	return {SIDE: {"amount": f"{amount:.2f}", "currencyCode": "INR"}}


class PaymentAccountCase(RefundCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.razorpay_account = cls.ensure_account("ZZ Razorpay Settlements")
		cls.cod_account = cls.ensure_account("ZZ COD Courier Clearing")
		frappe.db.commit()

	def test_the_three_accounts_really_are_three(self):
		"""Guard for the fixture itself: if any two coincide, the tests below prove nothing."""
		self.assertEqual(len({self.bank, self.razorpay_account, self.cod_account}), 3)

	def setUp(self):
		super().setUp()
		self.store_doc.set("payment_gateway_map", [])
		self.store_doc.append("payment_gateway_map", {"gateway": RAZORPAY, "account": self.razorpay_account})
		self.store_doc.append("payment_gateway_map", {"gateway": COD, "account": self.cod_account})

	def _unpaid_invoice(self, rate=4500):
		si = frappe.new_doc("Sales Invoice")
		si.customer, si.company, si.currency = self.customer, self.company, self.currency
		si.conversion_rate, si.debit_to = 1, self.receivable
		si.append("items", {"item_code": self.item, "qty": 1, "rate": rate})
		si.flags.ignore_mandatory = True
		si.insert(ignore_permissions=True)
		si.submit()
		return si

	def _order(self, gateway, status="PAID", total=4500, outstanding=0):
		return {
			"name": "#G1",
			"displayFinancialStatus": status,
			"paymentGatewayNames": [gateway],
			"totalPriceSet": money(total),
			"totalOutstandingSet": money(outstanding),
		}


class TestWhichAccount(PaymentAccountCase):
	def test_a_razorpay_order_goes_to_the_razorpay_account(self):
		self.assertEqual(payment_account(self.store_doc, [RAZORPAY])[0], self.razorpay_account)

	def test_a_cod_order_goes_to_the_cod_account(self):
		self.assertEqual(payment_account(self.store_doc, [COD])[0], self.cod_account)

	def test_the_name_is_matched_whatever_its_case_or_spacing(self):
		self.assertEqual(payment_account(self.store_doc, ["  cash on delivery (cod) "])[0], self.cod_account)

	def test_an_unmapped_gateway_falls_back_to_the_stores_account(self):
		self.assertEqual(payment_account(self.store_doc, ["Some New Gateway"])[0], self.bank)

	def test_a_mode_of_payment_comes_with_it(self):
		mode = frappe.db.get_value("Mode of Payment", {}, "name")
		if not mode:
			self.skipTest("no Mode of Payment on this site")
		self.store_doc.payment_gateway_map[1].mode_of_payment = mode
		self.assertEqual(payment_account(self.store_doc, [COD]), (self.cod_account, mode))


class TestTheReceipt(PaymentAccountCase):
	def tearDown(self):
		frappe.db.rollback()

	def test_razorpay_money_lands_in_the_razorpay_account(self):
		invoice = self._unpaid_invoice()
		entry = _create_payment_entry(self.store_doc, invoice, self._order(RAZORPAY), SIDE)
		self.assertEqual(frappe.db.get_value("Payment Entry", entry, "paid_to"), self.razorpay_account)

	def test_cod_money_lands_in_the_cod_account(self):
		invoice = self._unpaid_invoice()
		entry = _create_payment_entry(self.store_doc, invoice, self._order(COD), SIDE)
		self.assertEqual(frappe.db.get_value("Payment Entry", entry, "paid_to"), self.cod_account)

	def test_an_unpaid_cod_order_books_no_payment(self):
		"""The courier has not collected yet: Shopify says Pending, and nothing exists to book."""
		invoice = self._unpaid_invoice()
		entry = _create_payment_entry(
			self.store_doc, invoice, self._order(COD, status="PENDING", outstanding=4500), SIDE
		)
		self.assertIsNone(entry, "a COD payment was booked before the courier collected it")


class TestTheRefundLeavesFromWhereItCameIn(PaymentAccountCase):
	def tearDown(self):
		frappe.db.rollback()

	def _paid_through(self, gateway):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		invoice = self._unpaid_invoice()
		_create_payment_entry(self.store_doc, invoice, self._order(gateway), SIDE)
		note = make_return_doc("Sales Invoice", invoice.name)
		note.flags.ignore_mandatory = True
		note.insert(ignore_permissions=True)
		note.submit()
		return note

	def test_a_cod_refund_leaves_from_the_cod_account(self):
		note = self._paid_through(COD)
		payment = _reverse_payment(self.store_doc, note.name, self._refund(4500), SIDE)
		self.assertEqual(frappe.db.get_value("Payment Entry", payment, "paid_from"), self.cod_account)

	def test_a_razorpay_refund_leaves_from_the_razorpay_account(self):
		note = self._paid_through(RAZORPAY)
		payment = _reverse_payment(self.store_doc, note.name, self._refund(4500), SIDE)
		self.assertEqual(frappe.db.get_value("Payment Entry", payment, "paid_from"), self.razorpay_account)

	def test_with_no_receipt_to_go_by_the_refunds_own_gateway_decides(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		invoice = self._unpaid_invoice()
		note = make_return_doc("Sales Invoice", invoice.name)
		note.flags.ignore_mandatory = True
		note.insert(ignore_permissions=True)
		note.submit()

		refund = self._refund(4500)
		refund["transactions"]["nodes"][0]["gateway"] = COD
		self.assertEqual(refund_account(self.store_doc, note.name, refund)[0], self.cod_account)

	def test_the_refund_is_still_reconciled_from_its_own_account(self):
		"""Item 2 and item 3 together: the right account, and nothing left open."""
		from shopify_integration.inbound.refund import reconcile_refund

		note = self._paid_through(COD)
		payment = _reverse_payment(self.store_doc, note.name, self._refund(4500), SIDE)
		self.assertIsNone(reconcile_refund(payment, note.name))
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", note.name, "outstanding_amount")), 0)
