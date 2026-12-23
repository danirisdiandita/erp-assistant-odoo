from odoo import _, api, models
from odoo.exceptions import UserError

CUSTOMER_OPTIONS = 8
TERM_OPTIONS = 8


class ErpAssistantAgent(models.AbstractModel):
    _inherit = "erp.assistant.agent"

    @api.model
    def _get_forms(self):
        return {
            **super()._get_forms(),
            "customer_invoice": {
                "title": _("New customer invoice"),
                "use": "for every new customer invoice that isn't made from a sales order",
                "creates": ("account.move", {"move_type": "out_invoice"}),
                "access": ("account", "draft"),
                "answers": {
                    "customer": "name",
                    "lines": "one per line, like 5 x Desk at 150",
                    "invoice_date": "a date",
                    "payment_terms": "name",
                    "currency": "code",
                    "reference": "the customer's own, such as a PO number",
                    "note": "printed on the invoice",
                    "next_step": "draft, confirm or email",
                },
                "method": "_form_customer_invoice",
            },
        }

    @api.model
    def _form_customer_invoice(self, known):
        # The options are the user's own to see. The model gets only what the user picks.
        if not self.env["account.move"].check_access_rights("create", raise_exception=False):
            raise UserError(
                "This user's Odoo account may not create invoices, so don't ask for the details. Tell them an "
                "administrator can give them the Billing right for Invoicing in Settings, Users."
            )
        company = self.env.company
        questions = [
            {
                "key": "customer", "label": _("Customer"), "type": "choice", "required": True, "allow_other": True,
                "options": [
                    {"id": partner.id, "label": partner.display_name, "hint": partner.city or partner.email or ""}
                    for partner in self._invoice_customers(known.get("customer"))
                ],
            },
            {
                "key": "lines", "label": _("What do you want to invoice?"), "type": "long_text", "required": True,
                "help": _("One item per line, such as: 5 x Office Desk at 150. "
                          "Without a price, the product's sale price is used."),
            },
            {
                "key": "invoice_date", "label": _("Invoice date"), "type": "choice", "allow_other": True,
                "options": [{"label": _("The day it is confirmed")}, {"label": _("Today")}],
                "answer": known.get("invoice_date") or _("The day it is confirmed"),
            },
            {
                "key": "payment_terms", "label": _("Payment terms"), "type": "choice", "allow_other": True,
                "options": [{"label": _("The customer's usual terms")}] + [
                    {"id": term.id, "label": term.display_name}
                    for term in self.env["account.payment.term"].search(
                        [("company_id", "in", (False, company.id))], limit=TERM_OPTIONS)
                ],
                "answer": known.get("payment_terms") or _("The customer's usual terms"),
            },
        ]
        currencies = self.env["res.currency"].search([], limit=TERM_OPTIONS)
        own = company.currency_id.name
        # A currency the user named is always shown, so it can't get lost.
        named = str(known.get("currency") or own).strip().upper() != own
        if named or len(currencies) > 1 and self.env.user.has_group("base.group_multi_currency"):
            questions.append({
                "key": "currency", "label": _("Currency"), "type": "choice", "allow_other": True,
                "options": [{"id": currency.id, "label": currency.name} for currency in company.currency_id | currencies],
                "answer": known.get("currency") or own,
            })
        next_steps = {
            "draft": {"label": _("Keep it as a draft"), "level": "draft"},
            "confirm": {"label": _("Confirm it"), "level": "act"},
            "email": {"label": _("Confirm it and email it to the customer"), "level": "act"},
        }
        next_step = next_steps.get(str(known.get("next_step")).strip().lower(), next_steps["draft"])
        return questions + [
            {"key": "reference", "label": _("Customer reference"), "type": "text",
             "help": _("Such as their purchase order number.")},
            {"key": "note", "label": _("Note on the invoice"), "type": "long_text"},
            {"key": "next_step", "label": _("When the invoice is ready"), "type": "choice", "required": True,
             "options": list(next_steps.values()), "answer": next_step["label"]},
        ]

    @api.model
    def _invoice_customers(self, name):
        """Customers called ``name``, then those invoiced most recently."""
        partners = self.env["res.partner"]
        if isinstance(name, str) and name.strip():
            partners = partners.search(
                [("name", "ilike", name.strip()), ("parent_id", "=", False)], limit=CUSTOMER_OPTIONS)
        recent = self.env["account.move"]._read_group(
            [("move_type", "=", "out_invoice"), ("partner_id.active", "=", True),
             ("company_id", "=", self.env.company.id)],
            ["partner_id"], order="id:max desc", limit=CUSTOMER_OPTIONS,
        )
        for (partner,) in recent:
            partners |= partner
        return partners[:CUSTOMER_OPTIONS]
