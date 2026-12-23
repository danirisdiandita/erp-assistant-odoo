import textwrap

from odoo import _, api, models
from odoo.exceptions import UserError
from odoo.tools import float_is_zero, format_amount, formatLang, html2plaintext

from odoo.addons.erp_assistant.models.action import PREVIEW_LIMIT

MAX_LINES = 20


class ErpAssistantAgent(models.AbstractModel):
    _inherit = "erp.assistant.agent"

    @api.model
    def _get_actions(self):
        return {
            **super()._get_actions(),
            "purchase.confirm_order": {
                "model": "purchase.order",
                "label": _("Confirm the order"),
                "description": (
                    "Confirm a request for quotation into a purchase order. Above the company's approval "
                    "amount it only goes to 'to approve' and a purchase manager must approve it in Odoo."
                ),
                "states": ["draft", "sent"],
                "method": "_action_purchase_confirm_order",
                "risk": "commit",
                "preview": "_preview_purchase_confirm_order",
            },
            "purchase.email_order": {
                "model": "purchase.order",
                "label": _("Email it to the vendor"),
                "description": (
                    "Email the request for quotation, or the confirmed purchase order, to the vendor with its "
                    "PDF, using the company's email template."
                ),
                "states": ["draft", "sent", "purchase", "done"],
                "method": "_action_purchase_email_order",
                "risk": "external",
                "preview": "_preview_purchase_email_order",
                "dry_run": False,
            },
            "purchase.create_bill": {
                "model": "purchase.order",
                "label": _("Create the vendor bill"),
                "description": (
                    "Create a draft vendor bill for what the order still has to be billed: ordered or received "
                    "quantities, depending on each product. Needs the draft level on the Invoicing app."
                ),
                "states": ["purchase", "done"],
                "method": "_action_purchase_create_bill",
                "risk": "commit",
                "preview": "_preview_purchase_create_bill",
                "undo": "_undo_purchase_create_bill",
            },
            "purchase.cancel_order": {
                "model": "purchase.order",
                "label": _("Cancel the order"),
                "description": (
                    "Cancel a request for quotation or purchase order, and its receipts that are not done. "
                    "The vendor is not told."
                ),
                "states": ["draft", "sent", "to approve", "purchase"],
                "method": "_action_purchase_cancel_order",
                "risk": "commit",
                "preview": "_preview_purchase_order",
            },
        }

    @api.model
    def _purchase_rows(self, order, quantity_field):
        """The vendor and what is ordered or billed, line by line."""
        lines = order.order_line.filtered(lambda line: not line.display_type and line[quantity_field])
        rows = [(_("Vendor"), order.partner_id.display_name)]
        for line in lines[:MAX_LINES]:
            quantity = formatLang(self.env, line[quantity_field], dp="Product Unit")
            price = format_amount(self.env, line.price_unit, order.currency_id)
            rows.append(
                (line.product_id.display_name or line.name, f"{quantity} {line.product_uom_id.name} x {price}")
            )
        if len(lines) > MAX_LINES:
            rows.append((_("More lines"), str(len(lines) - MAX_LINES)))
        return rows

    @api.model
    def _preview_purchase_order(self, order):
        return self._purchase_rows(order, "product_qty")

    @api.model
    def _action_purchase_confirm_order(self, order):
        order.button_confirm()

    @api.model
    def _preview_purchase_confirm_order(self, order):
        outcome = _("Purchase order") if order._approval_allowed() else _("Waits for a purchase manager's approval")
        return [*self._preview_purchase_order(order), (_("Becomes"), outcome)]

    # ------------------------------------------------------------------ email

    @api.model
    def _purchase_mail_context(self, order):
        """The context Odoo's own Send button opens its email composer with."""
        # Sending has no dry run, so check now what it would only find out after the approval.
        order.check_access("write")
        if not order.partner_id.email:
            raise UserError(f"{order.partner_id.display_name} has no email address. Add it first.")
        return order.with_context(send_rfq=order.state in ("draft", "sent")).action_rfq_send()["context"]

    @api.model
    def _action_purchase_email_order(self, order):
        # The sender follows the order, as when sending from Odoo, to be told of replies.
        context = {**self._purchase_mail_context(order), "mail_create_nosubscribe": False}
        self.env["mail.compose.message"].with_context(**context).create({})._action_send_mail()

    @api.model
    def _preview_purchase_email_order(self, order):
        template = self.env["mail.template"].browse(self._purchase_mail_context(order)["default_template_id"])
        if not template:
            raise UserError("The email template for purchase orders was deleted. Send it from Odoo instead.")
        fields = ("subject", "body_html", "partner_to", "email_to", "email_cc")
        email = template._generate_template(order.ids, fields, recipients_allow_suggested=True)[order.id]
        partners = self.env["res.partner"].browse(email.get("partner_ids") or [])
        subtype = self.env["ir.model.data"]._xmlid_to_res_id("mail.mt_comment")
        followers = self.env["mail.followers"]._get_recipient_data(order, "comment", subtype)[order.id]
        others = self.env["res.partner"].browse(
            pid for pid, data in followers.items() if data["active"]
        ) - partners - self.env.user.partner_id
        recipients = [*partners.mapped("email_formatted"), email.get("email_to"), email.get("email_cc")]
        body = [
            part
            for line in html2plaintext(email["body_html"]).splitlines()
            for part in textwrap.wrap(line, PREVIEW_LIMIT)
        ]
        return [
            *((self.env._("To"), recipient) for recipient in recipients if recipient),
            *((self.env._("Also to follower"), name) for name in others.mapped("email_formatted")),
            (_("Subject"), email["subject"]),
            *((self.env._("Message") if index == 0 else "", line) for index, line in enumerate(body)),
            *((self.env._("Attachment"), f"{report.name} (PDF)") for report in template.report_template_ids),
            (_("Total"), format_amount(self.env, order.amount_total, order.currency_id)),
        ]

    # ------------------------------------------------------------------- bill

    @api.model
    def _action_purchase_create_bill(self, order):
        self.env["erp.assistant.access"]._check("account.move", "draft")
        precision = self.env["decimal.precision"].precision_get("Product Unit")
        if all(float_is_zero(line.qty_to_invoice, precision_digits=precision) for line in order.order_line):
            raise UserError(_("Nothing is left to bill on this order. Products billed on received quantities "
                              "must be received first."))
        before = order.invoice_ids
        order.action_create_invoice()
        return order.invoice_ids - before

    @api.model
    def _preview_purchase_create_bill(self, order):
        return self._purchase_rows(order, "qty_to_invoice")

    @api.model
    def _undo_purchase_create_bill(self, order, bills):
        if not bills or any(bill.state != "draft" or bill.write_date > bill.create_date for bill in bills):
            raise UserError(_("The bill was changed or removed since, so it can't be undone here."))
        # Cancelled, not deleted: buyers may create bills but not delete their lines. Odoo's Cancel
        # also reads the bill's payments, which takes Invoicing rights.
        if not self.env["account.payment"].has_access("read"):
            raise UserError(_("Only someone with Invoicing rights can cancel %s. Ask them to, in Odoo.",
                              ", ".join(bills.mapped("display_name"))))
        bills.button_cancel()

    @api.model
    def _action_purchase_cancel_order(self, order):
        order.button_cancel()
