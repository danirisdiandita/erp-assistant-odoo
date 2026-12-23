from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.erp_assistant.tests.common import ActionCase


@tagged("post_install", "-at_install")
class TestCrmActions(ActionCase, TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(
            cls.env, login="crm_user", groups="sales_team.group_sale_salesman,base.group_partner_manager")
        cls.team = cls.env["crm.team"].create({"name": "Team", "member_ids": [cls.user.id]})
        cls.new, cls.talking, cls.won = cls.env["crm.stage"].create([
            {"name": name, "sequence": sequence, "is_won": name == "Won",
             "team_ids": [Command.link(cls.team.id)]}
            for sequence, name in enumerate(["New", "Talking", "Won"], start=1)
        ])
        cls.reason = cls.env["crm.lost.reason"].create({"name": "Too expensive"})
        cls.opportunity = cls.env["crm.lead"].create({
            "name": "Big deal", "type": "opportunity", "user_id": cls.user.id, "team_id": cls.team.id,
            "stage_id": cls.talking.id, "expected_revenue": 5000,
        })
        cls.opportunity.probability = 37
        cls.lead = cls.env["crm.lead"].create({
            "name": "Website form", "type": "lead", "user_id": cls.user.id, "team_id": cls.team.id,
            "contact_name": "Ann Lee", "email_from": "ann@example.com",
        })

    def setUp(self):
        super().setUp()
        self.act_as(self.user, crm="act")

    def outcome(self):
        lead = self.opportunity
        return lead.active, lead.stage_id, lead.probability, lead.lost_reason_id, lead.date_closed

    def test_won_and_undo(self):
        before = self.outcome()
        action = self.propose_action("crm.mark_won", self.opportunity)
        self.assertEqual(self.outcome(), before)
        self.assertTrue(self.approve(action)["can_undo"])
        self.assertEqual((self.opportunity.stage_id, self.opportunity.probability), (self.won, 100))
        self.assertIn("already won", self.refuse_action("crm.mark_won", self.opportunity))
        action.undo_action(action.id)
        self.assertEqual(self.outcome(), before)

    def test_lost_with_a_reason_and_undo(self):
        before = self.outcome()
        action = self.propose_action("crm.mark_lost", self.opportunity, lost_reason_id=self.reason.id)
        self.assertIn(("Lost reason", "Too expensive"), self.rows(action))
        self.approve(action)
        self.assertEqual((self.opportunity.active, self.opportunity.probability, self.opportunity.lost_reason_id),
                         (False, 0, self.reason))
        self.assertIn("already lost", self.refuse_action(
            "crm.mark_lost", self.opportunity, lost_reason_id=self.reason.id))
        self.approve(self.propose("undo_change", action_id=action.id))
        self.assertEqual(self.outcome(), before)

    def test_move_stage_and_undo(self):
        before = self.outcome()
        action = self.propose_action("crm.move_stage", self.opportunity, stage_id=self.new.id)
        self.assertEqual(self.rows(action)[-2:], [("From stage", "Talking"), ("To stage", "New")])
        self.approve(action)
        self.assertEqual(self.opportunity.stage_id, self.new)
        action.undo_action(action.id)
        self.assertEqual(self.outcome(), before)

    def test_undo_refused_once_the_lead_moved_on(self):
        action = self.propose_action("crm.move_stage", self.opportunity, stage_id=self.new.id)
        self.approve(action)
        self.opportunity.stage_id = self.won
        with self.assertRaisesRegex(UserError, "changed since"):
            action.undo_action(action.id)
        self.assertEqual(self.opportunity.stage_id, self.won)

    def test_move_stage_refusals(self):
        other = self.env["crm.stage"].create({
            "name": "Theirs", "team_ids": [Command.link(self.env["crm.team"].create({"name": "Other"}).id)]})
        for stage_id, message in (
            (other.id, "another sales team"), (self.talking.id, "already in"), (999999999, "no crm.stage"),
        ):
            self.assertIn(message, self.refuse_action("crm.move_stage", self.opportunity, stage_id=stage_id))

    def test_convert_creating_the_customer(self):
        for name in ("crm.mark_won", "crm.move_stage"):
            params = {"stage_id": self.new.id} if name == "crm.move_stage" else {}
            self.assertIn("still a lead", self.refuse_action(name, self.lead, **params))
        action = self.propose_action("crm.convert_lead", self.lead, create_customer=True)
        self.assertIn(("Customer", "New: Ann Lee, ann@example.com"), self.rows(action))
        self.assertFalse(self.env["res.partner"].search([("email", "=", "ann@example.com")]))
        self.approve(action)
        self.assertEqual((self.lead.type, self.lead.partner_id.name, self.lead.partner_id.email),
                         ("opportunity", "Ann Lee", "ann@example.com"))
        self.assertIn("already an opportunity", self.refuse_action("crm.convert_lead", self.lead))

    def test_convert_linking_or_keeping_the_customer(self):
        customer, kept = self.env["res.partner"].create([{"name": "Known"}, {"name": "Kept"}])
        self.run_action("crm.convert_lead", self.lead, partner_id=customer.id)
        self.assertEqual((self.lead.type, self.lead.partner_id), ("opportunity", customer))
        lead = self.lead.copy({"type": "lead", "partner_id": kept.id})
        self.assertIn("without a customer", self.refuse_action("crm.convert_lead", lead, create_customer=True))
        self.run_action("crm.convert_lead", lead)
        self.assertEqual((lead.type, lead.partner_id), ("opportunity", kept))

    def test_only_the_salesperson_can_act(self):
        for login, groups in (("crm_other", "sales_team.group_sale_salesman"), ("crm_none", "base.group_user")):
            self.act_as(new_test_user(self.env, login=login, groups=groups), crm="act")
            self.refuse_action("crm.mark_won", self.opportunity)
        self.assertEqual(self.opportunity.stage_id, self.talking)
