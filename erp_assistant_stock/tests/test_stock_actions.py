from unittest.mock import patch

from odoo import Command
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.erp_assistant.tests.common import ActionCase
from odoo.addons.stock.models.stock_picking import StockPicking


@tagged("post_install", "-at_install")
class TestStockActions(ActionCase, TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, login="stock_user", groups="stock.group_stock_user")
        cls.warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = "manual"
        cls.product, cls.other = cls.env["product.product"].create([
            {"name": name, "is_storable": True} for name in ("Chair", "Desk")])
        cls.customer = cls.env["res.partner"].create({"name": "Customer", "phone": "+1 555 0100"})

    def setUp(self):
        super().setUp()
        self.act_as(self.user, stock="act")

    def add_stock(self, product, quantity):
        self.env["stock.quant"]._update_available_quantity(product, self.warehouse.lot_stock_id, quantity)

    def transfer(self, picking_type, *lines):
        source = picking_type.default_location_src_id or self.env.ref("stock.stock_location_suppliers")
        dest = picking_type.default_location_dest_id or self.env.ref("stock.stock_location_customers")
        return self.env["stock.picking"].create({
            "picking_type_id": picking_type.id, "partner_id": self.customer.id,
            "location_id": source.id, "location_dest_id": dest.id,
            "move_ids": [Command.create({
                "product_id": product.id, "product_uom_qty": quantity,
                "location_id": source.id, "location_dest_id": dest.id,
            }) for product, quantity in lines],
        })

    def delivery(self, *lines):
        picking = self.transfer(self.warehouse.out_type_id, *lines)
        picking.action_confirm()
        return picking

    def test_check_availability_then_validate_everything(self):
        self.add_stock(self.product, 5)
        picking = self.transfer(self.warehouse.out_type_id, (self.product, 5))
        self.assertIn("is in state draft", self.refuse_action("stock.validate_transfer", picking))
        action = self.propose_action("stock.check_availability", picking)
        self.assertIn(("Chair", "5.00 Units needed, 0.00 Units reserved, 5.00 Units more free"), self.rows(action))
        self.approve(action)
        self.assertEqual((picking.state, picking.move_ids.quantity), ("assigned", 5))
        action = self.propose_action("stock.validate_transfer", picking)
        self.assertEqual(action.risk, "external")
        self.assertIn(("Chair", "5.00 Units of 5.00 Units"), self.rows(action))
        self.assertFalse(self.approve(action)["can_undo"])
        self.assertEqual((picking.state, self.product.qty_available), ("done", 0))
        self.assertIn("is in state done", self.refuse_action("stock.validate_transfer", picking))
        self.assertIn("is in state done", self.refuse_action("stock.cancel_transfer", picking))

    def test_validating_everything_needs_reserved_stock(self):
        self.add_stock(self.product, 3)
        picking = self.delivery((self.product, 5))
        picking.action_assign()
        self.assertIn("Only 3.00 Units of 5.00 Units Chair", self.refuse_action("stock.validate_transfer", picking))

    def partial(self, create_backorder):
        self.add_stock(self.product, 5)
        self.add_stock(self.other, 2)
        picking = self.delivery((self.product, 5), (self.other, 2))
        picking.action_assign()
        quantities = [{"move_id": picking.move_ids[0].id, "quantity": 3}]
        self.assertIn("create_backorder", self.refuse_action(
            "stock.validate_transfer", picking, quantities=quantities))
        action = self.propose_action(
            "stock.validate_transfer", picking, quantities=quantities, create_backorder=create_backorder)
        self.assertEqual(self.rows(action)[-3:-1],
                         [("Chair", "3.00 Units of 5.00 Units"), ("Desk", "0.00 Units of 2.00 Units")])
        self.assertEqual(picking.state, "assigned")
        self.approve(action)
        self.assertEqual((picking.state, self.product.qty_available, self.other.qty_available), ("done", 2, 2))
        return picking, self.env["stock.picking"].search([("backorder_id", "=", picking.id)])

    def test_partial_with_a_backorder(self):
        _picking, backorder = self.partial(True)
        self.assertEqual(
            {move.product_id: move.product_uom_qty for move in backorder.move_ids}, {self.product: 2, self.other: 2})

    def test_partial_without_a_backorder(self):
        picking, backorder = self.partial(False)
        self.assertFalse(backorder)
        self.assertEqual(picking.move_ids.filtered(lambda m: m.state == "done").product_id, self.product)

    def test_backorder_policy_of_the_operation_type_wins(self):
        self.warehouse.in_type_id.create_backorder = "always"
        picking = self.transfer(self.warehouse.in_type_id, (self.product, 5))
        picking.action_confirm()
        quantities = [{"move_id": picking.move_ids.id, "quantity": 1}]
        self.assertIn("always create a backorder", self.refuse_action(
            "stock.validate_transfer", picking, quantities=quantities, create_backorder=False))
        self.run_action("stock.validate_transfer", picking, quantities=quantities)
        self.assertEqual(self.env["stock.picking"].search([("backorder_id", "=", picking.id)]).move_ids.product_uom_qty, 4)

    def test_quantities_are_checked(self):
        picking = self.transfer(self.warehouse.in_type_id, (self.product, 5))
        picking.action_confirm()
        move = picking.move_ids.id
        for quantities in ([{"move_id": 999999999, "quantity": 1}], [{"move_id": move, "quantity": -1}],
                           [{"move_id": move, "quantity": 0}], [{"move_id": move}], ["x"], []):
            with self.subTest(quantities=quantities):
                self.refuse_action("stock.validate_transfer", picking, quantities=quantities, create_backorder=True)

    def test_missing_lots_are_refused(self):
        self.product.tracking = "lot"
        picking = self.transfer(self.warehouse.in_type_id, (self.product, 5))
        picking.action_confirm()
        self.assertIn("Lot/Serial number for products Chair", self.refuse_action("stock.validate_transfer", picking))
        picking.move_line_ids.lot_name = "LOT1"
        self.run_action("stock.validate_transfer", picking)
        self.assertEqual(picking.state, "done")

    def test_which_serials_moved_is_the_users_choice(self):
        self.product.tracking = "serial"
        lots = self.env["stock.lot"].create([
            {"name": name, "product_id": self.product.id, "company_id": self.env.company.id} for name in ("S1", "S2")])
        for lot in lots:
            self.env["stock.quant"]._update_available_quantity(
                self.product, self.warehouse.lot_stock_id, 1, lot_id=lot)
        picking = self.delivery((self.product, 2))
        picking.action_assign()
        self.assertIn("pick which", self.refuse_action(
            "stock.validate_transfer", picking, create_backorder=True,
            quantities=[{"move_id": picking.move_ids.id, "quantity": 1}]))
        self.run_action("stock.validate_transfer", picking)
        self.assertEqual(picking.state, "done")

    def test_customer_is_texted_only_on_approval_and_once_the_company_agreed(self):
        company = self.env.company
        if "has_received_warning_stock_sms" not in company._fields:
            self.skipTest("stock_sms is not installed")
        self.add_stock(self.product, 2)
        validate, skipped = StockPicking.button_validate, []

        def spy(picking):
            skipped.append(bool(picking.env.context.get("skip_sms")))
            return validate(picking)

        for agreed, expected in ((False, [True, True]), (True, [True, False])):
            company.write({
                "stock_text_confirmation": True, "stock_confirmation_type": "sms",
                "has_received_warning_stock_sms": agreed,
            })
            picking = self.delivery((self.product, 1))
            picking.action_assign()
            skipped.clear()
            with patch.object(StockPicking, "button_validate", spy):
                action = self.propose_action("stock.validate_transfer", picking)
                self.assertEqual("Texts the customer" in dict(self.rows(action)), agreed)
                self.approve(action)
            self.assertEqual(skipped, expected)

    def test_cancel(self):
        self.add_stock(self.product, 5)
        picking = self.delivery((self.product, 5))
        picking.action_assign()
        self.run_action("stock.cancel_transfer", picking)
        self.assertEqual((picking.state, self.product.free_qty), ("cancel", 5))

    def test_stock_levels_per_warehouse(self):
        second = self.env["stock.warehouse"].create({"name": "Second", "code": "SEC"})
        self.add_stock(self.product, 7)
        self.env["stock.quant"]._update_available_quantity(self.product, second.lot_stock_id, 2)
        self.delivery((self.product, 3)).action_assign()
        self.act_as(self.user, stock="read")
        levels = {level["warehouse_id"]: level for level in self.call(
            "get_stock_levels", product_ids=self.product.ids)["levels"]}
        first = levels[self.warehouse.id]
        self.assertEqual((first["on_hand"], first["free"], first["outgoing"], first["forecasted"]), (7, 4, 3, 4))
        self.assertEqual(levels[second.id]["on_hand"], 2)
        only = self.call("get_stock_levels", product_ids=self.product.ids, warehouse_id=second.id)["levels"]
        self.assertEqual([level["warehouse_id"] for level in only], second.ids)
        self.refused("get_stock_levels", product_ids=[999999999])

    def test_needs_inventory_rights(self):
        self.add_stock(self.product, 5)
        picking = self.delivery((self.product, 5))
        picking.action_assign()
        self.act_as(new_test_user(self.env, login="stock_none", groups="base.group_user"), stock="act")
        for name in ("stock.check_availability", "stock.validate_transfer", "stock.cancel_transfer"):
            self.refuse_action(name, picking)
        self.assertEqual(picking.state, "assigned")
