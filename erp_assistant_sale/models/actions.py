from odoo import _, api, models
from odoo.exceptions import UserError
from odoo.tools import format_amount, formatLang


class ErpAssistantAgent(models.AbstractModel):
    """The sales actions run_action offers."""

    _inherit = "erp.assistant.agent"

    @api.model
    def _get_actions(self):
        return {
            **super()._get_actions(),
            # No undo: confirming moves the order date and starts deliveries, purchases or tasks.
            "sale.confirm_order": {
                "model": "sale.order",
                "label": _("Confirm order"),
                "description": "Confirm a quotation the customer accepted. To reverse it, use sale.cancel_order.",
                "states": ["draft", "sent"],
                "method": "_action_sale_confirm",
                "risk": "_risk_sale_confirm",
                "preview": "_preview_sale_confirm",
            },
            "sale.create_invoice": {
                "model": "sale.order",
                "label": _("Create invoice"),
                "description": (
                    "Make a DRAFT invoice from a confirmed order: everything ready to invoice, or a down payment "
                    "when one of the two parameters is given. Post it with account.post_invoice."
                ),
                "states": ["sale"],
                "parameters": {
                    "down_payment_percent": {"type": "number", "description": "Percentage of the order total"},
                    "down_payment_amount": {"type": "number", "description": "Fixed amount, taxes included"},
                },
                "method": "_action_sale_invoice",
                "risk": "draft",
                "preview": "_preview_sale_invoice",
                "undo": "_undo_sale_invoice",
            },
            "sale.send_quotation": {
                "model": "sale.order",
                "label": _("Send by email"),
                "description": "Email the quotation, or the confirmed order, to the customer with its PDF.",
                "states": ["draft", "sent", "sale"],
                "method": "_action_sale_send",
                "risk": "external",
                "preview": "_preview_sale_send",
                "dry_run": False,
            },
            "sale.cancel_order": {
                "model": "sale.order",
                "label": _("Cancel order"),
                "description": (
                    "Cancel a quotation or order, with its open deliveries and draft invoices. Posted invoices "
                    "stay. The customer is not told."
                ),
                "states": ["draft", "sent", "sale"],
                "method": "_action_sale_cancel",
                "risk": "commit",
                "preview": "_preview_sale_cancel",
            },
        }

    # -------------------------------------------------------------- confirm

    @api.model
    def _confirmation_template(self, order):
        """The email a quotation template sends by itself when its order is confirmed."""
        if "sale_order_template_id" in order._fields:
            return order.sale_order_template_id.mail_template_id
        return self.env["mail.template"]

    @api.model
    def _risk_sale_confirm(self, order):
        return "external" if self._confirmation_template(order) else "commit"

    @api.model
    def _preview_sale_confirm(self, order):
        rows = [(_("Customer"), order.partner_id.display_name)]
        template = self._confirmation_template(order)
        if template:
            rows.append((_("Email"), _("Confirming it also emails the customer.")))
            with self._rolled_back():
                rows += self._composer_rows(order, self._compose_email(order, template))
        return rows

    @api.model
    def _action_sale_confirm(self, order):
        order.action_confirm()
        self._expect_state(order, "sale")

    # -------------------------------------------------------------- invoice

    @api.model
    def _down_payment(self, order, down_payment_percent=None, down_payment_amount=None):
        """The invoicing wizard's values for a down payment, or none for a regular invoice."""
        if down_payment_percent is None and down_payment_amount is None:
            return {}
        if down_payment_percent is not None and down_payment_amount is not None:
            raise UserError(_("Give a percentage or an amount for the down payment, not both."))
        given = down_payment_amount if down_payment_percent is None else down_payment_percent
        given = self.env["erp.assistant.access"]._clean_value_float(_("Down payment"), {}, given, False)
        amount = given if down_payment_percent is None else order.amount_total * given / 100
        if order.currency_id.compare_amounts(amount, 0) <= 0:
            raise UserError(_("The down payment must be more than zero."))
        if order.currency_id.compare_amounts(amount, order.amount_to_invoice) > 0:
            raise UserError(_("Only %s is left to invoice on this order.",
                              format_amount(self.env, order.amount_to_invoice, order.currency_id)))
        if down_payment_percent is None:
            return {"advance_payment_method": "fixed", "fixed_amount": given}
        return {"advance_payment_method": "percentage", "amount": given}

    @api.model
    def _preview_sale_invoice(self, order, **params):
        values = self._down_payment(order, **params)
        kind = _("Everything ready to invoice")
        if "amount" in values:
            kind = _("Down payment of %s%%", formatLang(self.env, values["amount"]))
        elif values:
            kind = _("Down payment of %s", format_amount(self.env, values["fixed_amount"], order.currency_id))
        return [
            (_("Customer"), order.partner_invoice_id.display_name),
            (_("Invoice"), kind),
            (_("Order total"), format_amount(self.env, order.amount_total, order.currency_id)),
        ]

    @api.model
    def _action_sale_invoice(self, order, **params):
        # The invoice belongs to another app, which may be closed to the assistant.
        self.env["erp.assistant.access"]._check("account.move", "draft")
        before = order.invoice_ids
        wizard = order.env["sale.advance.payment.inv"].create({
            "sale_order_ids": order.ids, **self._down_payment(order, **params),
        })
        wizard.create_invoices()
        return order.invoice_ids - before

    @api.model
    def _undo_sale_invoice(self, order, invoices):
        self._undo_created_moves(order, invoices)
        # Odoo removes the down payment's order line with its invoice, but not the section above it.
        down_payments = order.order_line.filtered("is_downpayment")
        if all(line.display_type for line in down_payments):
            down_payments.unlink()

    # ------------------------------------------------------ send and cancel

    @api.model
    def _quotation_composer(self, order):
        # Not dry-run, so missing rights would only show after the user approved.
        order.check_access_rights("write")
        order.check_access_rule("write")
        composer = self._compose_email(
            order, self.env["mail.template"], **order.action_quotation_send()["context"])
        self._check_emails(composer.partner_ids)
        return composer

    @api.model
    def _preview_sale_send(self, order):
        with self._rolled_back():
            rows = self._composer_rows(order, self._quotation_composer(order))
        return [*rows, (_("Amount"), format_amount(self.env, order.amount_total, order.currency_id))]

    @api.model
    def _action_sale_send(self, order):
        self._quotation_composer(order).action_send_mail()

    @api.model
    def _preview_sale_cancel(self, order):
        rows = [(_("Customer"), order.partner_id.display_name)]
        drafts = order.invoice_ids.filtered(lambda move: move.state == "draft")
        if drafts:
            rows.append((_("Draft invoices cancelled"), ", ".join(drafts.mapped("display_name"))))
        return rows

    @api.model
    def _action_sale_cancel(self, order):
        # The wizard this skips only offers to email the customer.
        order.with_context(disable_cancel_warning=True).action_cancel()
        self._expect_state(order, "cancel")
