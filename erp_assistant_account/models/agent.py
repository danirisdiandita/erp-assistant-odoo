from odoo import api, models
from odoo.exceptions import UserError

from odoo.addons.erp_assistant.models.agent import PROPOSAL_DESCRIPTION, PROPOSAL_PARAMS

MAX_RESULTS = 20


class ErpAssistantAgent(models.AbstractModel):
    _inherit = "erp.assistant.agent"

    @api.model
    def _get_tools(self):
        return super()._get_tools() + [
            {
                "name": "search_partners",
                "description": (
                    "Search customers/contacts by name, email or tax ID. "
                    "Returns up to `limit` matches with their IDs."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Part of the name, email or tax ID"},
                        "limit": {"type": "integer", "description": f"Max results, 1-{MAX_RESULTS}. Default 10."},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                "method": "_tool_search_partners",
                "access": ("account", "read"),
            },
            {
                "name": "create_partner",
                "description": (
                    "Propose creating a new customer. Only use after search_partners found no match "
                    "and the user confirmed the details."
                ) + PROPOSAL_DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "email": {"type": "string"},
                        "phone": {"type": "string"},
                        "is_company": {"type": "boolean", "description": "True for a company. Default true."},
                        **PROPOSAL_PARAMS,
                    },
                    "required": ["name", "summary"],
                    "additionalProperties": False,
                },
                "method": "_tool_create_partner",
                "access": ("account", "draft"),
            },
            {
                "name": "search_products",
                "description": "Search sellable products by name or internal reference. Returns IDs and sale prices.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Part of the product name or reference"},
                        "limit": {"type": "integer", "description": f"Max results, 1-{MAX_RESULTS}. Default 10."},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                "method": "_tool_search_products",
                "access": ("account", "read"),
            },
            {
                "name": "create_invoice",
                "description": (
                    "Propose a DRAFT customer invoice. Each line needs a product_id (from "
                    "search_products) or a description with a price_unit. Without price_unit "
                    "the product's sale price is used. Taxes come from the product."
                ) + PROPOSAL_DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "partner_id": {"type": "integer", "description": "Customer ID from search_partners"},
                        "lines": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "product_id": {"type": "integer"},
                                    "description": {"type": "string"},
                                    "quantity": {"type": "number", "description": "Default 1"},
                                    "price_unit": {"type": "number"},
                                },
                                "additionalProperties": False,
                            },
                        },
                        "invoice_date": {"type": "string", "description": "YYYY-MM-DD. Leave out to set it on confirmation."},
                        "reference": {"type": "string", "description": "Customer reference, e.g. a PO number"},
                        "payment_term_id": {
                            "type": "integer", "description": "Payment terms ID. Leave out for the customer's usual terms.",
                        },
                        "currency_id": {
                            "type": "integer", "description": "Currency ID. Leave out for the company's currency.",
                        },
                        "note": {"type": "string", "description": "Note printed at the bottom of the invoice"},
                        **PROPOSAL_PARAMS,
                    },
                    "required": ["partner_id", "lines", "summary"],
                    "additionalProperties": False,
                },
                "method": "_tool_create_invoice",
                "access": ("account", "draft"),
            },
        ]

    # ------------------------------------------------------------------ tools

    @api.model
    def _clamp_limit(self, limit):
        return max(1, min(int(limit), MAX_RESULTS))

    @api.model
    def _tool_search_partners(self, query, limit=10):
        partners = self.env["res.partner"].search(
            ["|", "|", ("name", "ilike", query), ("email", "ilike", query), ("vat", "ilike", query)],
            limit=self._clamp_limit(limit),
        )
        return [
            {
                "id": p.id,
                "name": p.display_name,
                "email": p.email or None,
                "vat": p.vat or None,
                "is_company": p.is_company,
            }
            for p in partners
        ]

    @api.model
    def _tool_create_partner(self, name, summary, email=None, phone=None, is_company=True, **labels):
        values = {"name": name, "is_company": bool(is_company)}
        if email:
            values["email"] = email
        if phone:
            values["phone"] = phone
        return self.env["erp.assistant.action"]._propose("create", "res.partner", values, summary, **labels)

    @api.model
    def _tool_search_products(self, query, limit=10):
        products = self.env["product.product"].search(
            [("sale_ok", "=", True), "|", ("name", "ilike", query), ("default_code", "ilike", query)],
            limit=self._clamp_limit(limit),
        )
        return [
            {
                "id": p.id,
                "name": p.display_name,
                "reference": p.default_code or None,
                "sale_price": p.lst_price,
                "unit": p.uom_id.name,
            }
            for p in products
        ]

    @api.model
    def _tool_create_invoice(
        self, partner_id, lines, summary, invoice_date=None, reference=None, payment_term_id=None,
        currency_id=None, note=None, **labels,
    ):
        partner = self.env["res.partner"].browse(int(partner_id)).exists()
        if not partner:
            raise UserError(f"No customer with ID {partner_id}. Use search_partners first.")
        if not lines:
            raise UserError("An invoice needs at least one line.")
        line_values = []
        for index, line in enumerate(lines, start=1):
            vals = {}
            if line.get("product_id"):
                product = self.env["product.product"].browse(int(line["product_id"])).exists()
                if not product:
                    raise UserError(f"Line {index}: no product with ID {line['product_id']}.")
                vals["product_id"] = product.id
            elif not line.get("description"):
                raise UserError(f"Line {index}: give a product_id or a description.")
            elif line.get("price_unit") is None:
                raise UserError(f"Line {index}: a line without a product needs a price_unit.")
            if line.get("description"):
                vals["name"] = line["description"]
            vals["quantity"] = float(line.get("quantity") or 1)
            if line.get("price_unit") is not None:
                vals["price_unit"] = float(line["price_unit"])
            line_values.append(vals)
        values = {"move_type": "out_invoice", "partner_id": partner.id, "invoice_line_ids": line_values}
        if invoice_date:
            values["invoice_date"] = invoice_date
        if reference:
            values["ref"] = reference
        if payment_term_id:
            values["invoice_payment_term_id"] = payment_term_id
        if currency_id:
            values["currency_id"] = currency_id
        if note:
            values["narration"] = note
        return self.env["erp.assistant.action"]._propose("create", "account.move", values, summary, **labels)
