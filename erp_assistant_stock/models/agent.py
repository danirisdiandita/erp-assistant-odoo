import math

from odoo import _, api, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, formatLang

MAX_PRODUCTS = 50
MAX_ROWS = 20
OPEN_STATES = ["waiting", "confirmed", "assigned"]


class ErpAssistantAgent(models.AbstractModel):
    _inherit = "erp.assistant.agent"

    @api.model
    def _get_actions(self):
        return {
            **super()._get_actions(),
            "stock.check_availability": {
                "model": "stock.picking",
                "label": _("Check availability"),
                "description": "Reserve the stock a transfer needs. Also confirms (marks as to do) a draft transfer.",
                "states": ["draft", "waiting", "confirmed", "assigned"],
                "method": "_action_stock_check_availability",
                "risk": "commit",
                "preview": "_preview_stock_check_availability",
            },
            "stock.validate_transfer": {
                "model": "stock.picking",
                "label": _("Validate the transfer"),
                "description": (
                    "Validate a receipt, delivery or internal transfer: the goods have moved. Leave out quantities "
                    "to move everything. Otherwise list the stock.move IDs and quantities that moved; moves you "
                    "leave out count as not moved. When less than planned moved, ask the user whether to keep "
                    "the rest as a backorder or drop it, and set create_backorder. Run "
                    "stock.check_availability first on a draft or when stock is not reserved."
                ),
                "states": OPEN_STATES,
                "parameters": {
                    "quantities": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"move_id": {"type": "integer"}, "quantity": {"type": "number"}},
                            "required": ["move_id", "quantity"],
                        },
                    },
                    "create_backorder": {"type": "boolean"},
                },
                "method": "_action_stock_validate_transfer",
                "risk": "external",
                "preview": "_preview_stock_validate_transfer",
            },
            "stock.cancel_transfer": {
                "model": "stock.picking",
                "label": _("Cancel the transfer"),
                "description": "Cancel a transfer that is not done and release its reserved stock.",
                "states": ["draft", *OPEN_STATES],
                "method": "_action_stock_cancel_transfer",
                "risk": "commit",
                "preview": "_preview_stock_transfer",
            },
        }

    @api.model
    def _get_tools(self):
        return super()._get_tools() + [
            {
                "name": "get_stock_levels",
                "description": (
                    "On-hand, free (not reserved), incoming, outgoing and forecasted quantity of products in each "
                    "warehouse. Find the product IDs with search_records on product.product first."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "product_ids": {"type": "array", "items": {"type": "integer"}, "maxItems": MAX_PRODUCTS},
                        "warehouse_id": {"type": "integer", "description": "Only this warehouse. Default: all."},
                    },
                    "required": ["product_ids"],
                    "additionalProperties": False,
                },
                "method": "_tool_get_stock_levels",
                "access": ("stock", "read"),
            },
        ]

    @api.model
    def _tool_get_stock_levels(self, product_ids, warehouse_id=None):
        access = self.env["erp.assistant.access"]
        if not isinstance(product_ids, list) or not 1 <= len(product_ids) <= MAX_PRODUCTS:
            raise UserError(f"product_ids must be a list of 1 to {MAX_PRODUCTS} product.product IDs.")
        products = access._existing_ids("product_ids", "product.product", product_ids)
        if warehouse_id is None:
            warehouses = self.env["stock.warehouse"].search([("company_id", "in", self.env.companies.ids)])
        else:
            warehouses = access._existing_ids("warehouse_id", "stock.warehouse", [warehouse_id])
        return {"levels": [
            {
                "product_id": product.id,
                "product": product.display_name,
                "unit": product.uom_id.name,
                "warehouse_id": warehouse.id,
                "warehouse": warehouse.name,
                "on_hand": product.qty_available,
                "free": product.free_qty,
                "incoming": product.incoming_qty,
                "outgoing": product.outgoing_qty,
                "forecasted": product.virtual_available,
            }
            for warehouse in warehouses
            for product in products.with_context(warehouse_id=warehouse.id)
        ]}

    # -------------------------------------------------------------- transfers

    @api.model
    def _stock_open_moves(self, picking):
        return picking.move_ids.filtered(lambda move: move.state not in ("done", "cancel"))

    @api.model
    def _stock_quantity(self, move, quantity):
        return f"{formatLang(self.env, quantity, dp='Product Unit of Measure')} {move.product_uom.name}"

    @api.model
    def _stock_rows(self, picking, describe):
        moves = self._stock_open_moves(picking)
        rows = [(_("Contact"), picking.partner_id.display_name)] if picking.partner_id else []
        rows.append((_("Route"), f"{picking.location_id.display_name} > {picking.location_dest_id.display_name}"))
        rows += [(move.product_id.display_name, describe(move)) for move in moves[:MAX_ROWS]]
        if len(moves) > MAX_ROWS:
            rows.append((_("More products"), str(len(moves) - MAX_ROWS)))
        return rows

    @api.model
    def _preview_stock_transfer(self, picking):
        return self._stock_rows(picking, lambda move: self._stock_quantity(move, move.product_uom_qty))

    @api.model
    def _action_stock_check_availability(self, picking):
        picking.action_assign()

    @api.model
    def _preview_stock_check_availability(self, picking):
        def describe(move):
            needed = self._stock_quantity(move, move.product_uom_qty)
            if move._should_bypass_reservation():
                return needed
            free = move.product_id.uom_id._compute_quantity(move.availability, move.product_uom)
            return _("%(needed)s needed, %(reserved)s reserved, %(free)s more free",
                     needed=needed, reserved=self._stock_quantity(move, move.quantity),
                     free=self._stock_quantity(move, min(free, move.product_uom_qty - move.quantity)))

        return self._stock_rows(picking, describe)

    @api.model
    def _action_stock_cancel_transfer(self, picking):
        picking.action_cancel()

    @api.model
    def _stock_compare(self, move, quantity, other):
        return float_compare(quantity, other, precision_rounding=move.product_uom.rounding)

    @api.model
    def _stock_moved(self, picking, quantities):
        """{move: quantity} to validate, or raise what the user has to settle first."""
        moves = self._stock_open_moves(picking)
        if quantities is None:
            for move in moves:
                if not move._should_bypass_reservation() and self._stock_compare(
                    move, move.quantity, move.product_uom_qty
                ) < 0:
                    raise UserError(
                        f"Only {self._stock_quantity(move, move.quantity)} of "
                        f"{self._stock_quantity(move, move.product_uom_qty)} {move.product_id.display_name} is "
                        "reserved. Run stock.check_availability, or pass the quantities that moved."
                    )
            return {move: move.product_uom_qty for move in moves}
        moved = dict.fromkeys(moves, 0.0)
        for row in quantities:
            if not isinstance(row, dict) or set(row) != {"move_id", "quantity"}:
                raise UserError("Each entry of quantities must be {move_id, quantity}.")
            move, quantity = moves.filtered(lambda m: m.id == row["move_id"]), row["quantity"]
            if not move:
                raise UserError(f"The transfer has no open move with ID {row['move_id']}. Look up its stock.move records.")
            if isinstance(quantity, bool) or not isinstance(quantity, (int, float)) or not (
                math.isfinite(quantity) and quantity >= 0
            ):
                raise UserError("quantity must be a number, zero or more.")
            moved[move] = quantity
        return moved

    @api.model
    def _stock_plan(self, picking, quantities, create_backorder):
        """Check the whole validation: the quantities, and whether a rest becomes a backorder."""
        moved = self._stock_moved(picking, quantities)
        if not any(moved.values()):
            raise UserError("There is nothing to validate: no quantity moved.")
        for move, quantity in moved.items():
            if move.has_tracking != "none" and quantity and len(move.move_line_ids) > 1 and self._stock_compare(
                move, quantity, move.quantity
            ) < 0:
                raise UserError(
                    f"{move.product_id.display_name} is tracked by lot or serial number, so the user must pick which "
                    "ones moved on the transfer in Odoo."
                )
        rest = any(self._stock_compare(move, quantity, move.product_uom_qty) < 0 for move, quantity in moved.items())
        policy = picking.picking_type_id.create_backorder
        if not rest:
            return moved, None
        if policy == "ask" and create_backorder is None:
            raise UserError("Less than planned moved. Ask the user whether to keep the rest as a backorder, then set "
                            "create_backorder.")
        if policy != "ask" and create_backorder not in (None, policy == "always"):
            raise UserError(f"{picking.picking_type_id.name} transfers {policy} create a backorder.")
        return moved, create_backorder if policy == "ask" else policy == "always"

    @api.model
    def _action_stock_validate_transfer(self, picking, quantities=None, create_backorder=None):
        moved, backorder = self._stock_plan(picking, quantities, create_backorder)
        for move, quantity in moved.items():
            if quantity and self._stock_compare(move, quantity, move.quantity):
                move.quantity = quantity
            move.picked = bool(quantity)
        if not self._stock_texts_customer(picking):
            # Before the first text message Odoo asks whether to send any. Nobody agreed yet.
            picking = picking.with_context(skip_sms=True)
        result = picking.button_validate()
        if isinstance(result, dict) and result.get("res_model") == "stock.backorder.confirmation":
            wizard = self.env["stock.backorder.confirmation"].with_context(**result["context"]).create({})
            wizard.process() if backorder else wizard.process_cancel_backorder()
        if picking.state != "done":
            raise UserError("Odoo needs more input to validate this transfer. The user must do it in Odoo.")

    @api.model
    def _stock_texts_customer(self, picking):
        company, partner = picking.company_id, picking.partner_id
        return (
            "has_received_warning_stock_sms" in company._fields
            and picking.picking_type_id.code == "outgoing"
            and company.stock_move_sms_validation
            and company.has_received_warning_stock_sms
            and bool(partner.mobile or partner.phone)
        )

    @api.model
    def _preview_stock_validate_transfer(self, picking, quantities=None, create_backorder=None):
        moved, backorder = self._stock_plan(picking, quantities, create_backorder)

        def describe(move):
            text = _("%(moved)s of %(planned)s", moved=self._stock_quantity(move, moved[move]),
                     planned=self._stock_quantity(move, move.product_uom_qty))
            if not move._should_bypass_reservation() and self._stock_compare(move, moved[move], move.quantity) > 0:
                text += _(" (only %s reserved)", self._stock_quantity(move, move.quantity))
            return text

        rows = self._stock_rows(picking, describe)
        if backorder is not None:
            rows.append((_("The rest"), _("Kept as a backorder") if backorder else _("Dropped, no backorder")))
        if picking.picking_type_id.code == "outgoing" and picking.partner_id:
            if picking.company_id.stock_move_email_validation:
                rows.append((_("Emails the customer"), picking.partner_id.email or picking.partner_id.display_name))
            if self._stock_texts_customer(picking):
                rows.append((_("Texts the customer"), picking.partner_id.mobile or picking.partner_id.phone))
        return rows
