import json
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.erp_assistant.models.agent import ErpAssistantAgent
from odoo.addons.erp_assistant.tests.common import chat_agent, run_tool

ACTIONS = {
    "test.post": {
        "model": "account.move",
        "label": "Post",
        "description": "Post a draft entry.",
        "states": ["draft"],
        "parameters": {"note": {"type": "string"}, "mode": {"type": "string", "enum": ["a", "b"]}},
        "method": "_action_test_post",
        "risk": "commit",
        "undo": "_undo_test_post",
    },
    "test.reset": {
        "model": "account.move",
        "label": "Reset",
        "description": "Reset a posted entry.",
        "states": ["posted"],
        "method": "_undo_test_post",
        "risk": "_risk_test_reset",
    },
}


@tagged("post_install", "-at_install")
class TestAct(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.Action = cls.env["erp.assistant.action"]
        cls.draft = cls.init_invoice("out_invoice", products=cls.product_a)

    def setUp(self):
        super().setUp()
        self.set_level("act")
        self.agent = chat_agent(self.env)
        cls = ErpAssistantAgent
        for name, value in {
            "_get_actions": lambda self: ACTIONS,
            "_action_test_post": lambda self, record, note=None, mode=None: record.action_post(),
            "_undo_test_post": lambda self, record, results=None: record.button_draft(),
            "_risk_test_reset": lambda self, record: "external",
        }.items():
            self.addCleanup(patch.stopall)
            patch.object(cls, name, value, create=True).start()

    def set_level(self, level):
        self.env["ir.config_parameter"].set_param("erp_assistant.app_access", json.dumps({"account": level}))

    def propose(self, tool, **arguments):
        result, is_error = run_tool(self.agent, tool, arguments)
        self.assertFalse(is_error, result)
        return self.Action.browse(json.loads(result)["action_id"])

    def refused(self, tool, **arguments):
        result, is_error = run_tool(self.agent, tool, arguments)
        self.assertTrue(is_error, result)
        return result

    def approve(self, action):
        # As in the chat, where approving is a later request that reads the change back from the database.
        self.env.flush_all()
        self.env.invalidate_all()
        card = self.Action.decide_action(action.id, True)
        self.assertEqual(card["state"], "done", card["error"])
        return card

    def post(self, **arguments):
        return self.propose("run_action", action="test.post", model="account.move", record_id=self.draft.id, **arguments)

    def test_action_runs_only_after_approval_and_can_be_undone(self):
        action = self.post()
        self.assertEqual((self.draft.state, action.state, action.risk), ("draft", "pending", "commit"))
        card = self.approve(action)
        self.assertEqual(self.draft.state, "posted")
        self.assertTrue(card["can_undo"])
        undo = self.propose("undo_change", action_id=action.id)
        self.assertEqual(self.draft.state, "posted")
        self.approve(undo)
        self.assertEqual((self.draft.state, action.state), ("draft", "undone"))

    def test_actions_need_the_act_level_and_a_declared_name(self):
        self.assertIn("Unknown action", self.refused(
            "run_action", action="action_post", model="account.move", record_id=self.draft.id))
        self.assertIn("does not apply", self.refused(
            "run_action", action="test.post", model="res.partner", record_id=self.partner_a.id))
        self.assertIn("needs posted", self.refused(
            "run_action", action="test.reset", model="account.move", record_id=self.draft.id))
        action = self.post()
        self.set_level("draft")
        self.assertIn("level act", self.refused(
            "run_action", action="test.post", model="account.move", record_id=self.draft.id))
        self.assertEqual(self.Action.decide_action(action.id, True)["state"], "failed")
        self.assertEqual(self.draft.state, "draft")

    def test_action_params_are_checked(self):
        for params in ({"x": 1}, {"note": 1}, {"mode": "c"}, ["note"]):
            with self.subTest(params=params):
                self.refused("run_action", action="test.post", model="account.move",
                             record_id=self.draft.id, params=params)
        self.post(params={"note": "x", "mode": "a"})

    def test_risk_can_depend_on_the_record(self):
        self.draft.action_post()
        action = self.propose("run_action", action="test.reset", model="account.move", record_id=self.draft.id)
        self.assertEqual(action._card()["risk"], "external")
        self.assertFalse(self.approve(action)["can_undo"])

    def test_dry_run_leaves_nothing_scheduled_for_the_commit(self):
        ran = []

        def post(agent, record, **params):
            agent.env.cr.postcommit.add(lambda: ran.append(1))

        with patch.object(ErpAssistantAgent, "_action_test_post", post):
            before = len(self.env.cr.postcommit._funcs)
            self.post()
        self.assertEqual(len(self.env.cr.postcommit._funcs), before)

    def test_delete_with_approval(self):
        partner = self.env["res.partner"].create({"name": "Duplicate"})
        action = self.propose("delete_record", model="res.partner", record_id=partner.id)
        self.assertTrue(partner.exists())
        self.assertEqual(action.risk, "external")
        card = self.approve(action)
        self.assertFalse(partner.exists())
        self.assertEqual((card["can_undo"], card["result"]["display_name"]), (False, "Duplicate"))
        self.set_level("draft")
        self.assertIn("level act", self.refused("delete_record", model="res.partner", record_id=self.partner_a.id))

    def test_delete_obeys_the_users_rights(self):
        user = new_test_user(self.env, login="act_plain", groups="base.group_user")
        self.agent = chat_agent(self.env(user=user))
        self.refused("delete_record", model="res.partner", record_id=self.partner_a.id)
        self.assertTrue(self.partner_a.exists())

    def test_undo_update_restores_values_and_lines(self):
        self.draft.ref = "Old"
        lines = self.draft.invoice_line_ids
        action = self.propose("update_record", model="account.move", record_id=self.draft.id, values={
            "ref": "New", "partner_id": self.partner_b.id,
            "invoice_line_ids": [{"product_id": self.product_b.id, "quantity": 1}],
        })
        self.approve(action)
        self.assertEqual((self.draft.ref, len(self.draft.invoice_line_ids)), ("New", len(lines) + 1))
        self.Action.undo_action(action.id)
        self.assertEqual((self.draft.ref, self.draft.partner_id, self.draft.invoice_line_ids),
                         ("Old", self.partner_a, lines))
        with self.assertRaises(UserError):
            self.Action.undo_action(action.id)

    def test_undo_refused_when_changed_since(self):
        action = self.propose("update_record", model="res.partner", record_id=self.partner_a.id, values={"phone": "1"})
        self.approve(action)
        self.partner_a.phone = "2"
        with self.assertRaisesRegex(UserError, "changed since"):
            self.Action.undo_action(action.id)
        self.assertEqual(self.partner_a.phone, "2")

    def test_approval_refused_when_the_card_is_out_of_date(self):
        action = self.post()
        self.draft.invoice_line_ids.quantity = 7
        card = self.Action.decide_action(action.id, True)
        self.assertEqual((card["state"], self.draft.state), ("failed", "draft"))
        self.assertIn("changed after it was proposed", card["error"])

    def test_only_the_owner_can_undo(self):
        action = self.propose("create_record", model="res.partner", values={"name": "Mine"})
        self.approve(action)
        other = new_test_user(self.env, login="act_other", groups="base.group_user,base.group_system")
        self.assertEqual(self.Action.with_user(other).browse(action.id).summary, "Test change")
        with self.assertRaises(AccessError):
            self.Action.with_user(other).undo_action(action.id)

    def test_plan_ticks_off_from_its_changes(self):
        result, _error = run_tool(self.agent, "propose_plan", {"title": "Bill it", "steps": ["Rename", "Post"]})
        plan = self.env["erp.assistant.plan"].browse(json.loads(result)["plan_id"])

        def states():
            return [step["state"] for step in plan._card()["steps"]]

        self.assertEqual(states(), ["todo", "todo"])
        self.refused("run_action", action="test.post", model="account.move", record_id=self.draft.id, plan_step=3)
        first = self.propose("update_record", model="account.move", record_id=self.draft.id,
                             values={"ref": "A"}, plan_step=1)
        self.assertEqual(states(), ["waiting", "todo"])
        self.approve(first)
        self.refused("update_record", model="account.move", record_id=self.draft.id, values={"ref": "B"}, plan_step=1)
        self.approve(self.post(plan_step=2))
        self.assertEqual(states(), ["done", "done"])

    def test_paused_assistant_writes_nothing(self):
        action = self.post()
        self.env["ir.config_parameter"].set_param("erp_assistant.provider", "manual")
        self.env["erp.assistant.connection"].set_paused(True)
        with self.assertRaisesRegex(UserError, "paused"):
            self.Action.decide_action(action.id, True)
        with self.assertRaisesRegex(UserError, "paused"):
            self.env["erp.assistant.conversation"].send_chat_message(False, "Hi")
        self.assertEqual((self.draft.state, action.state), ("draft", "pending"))
        self.env["erp.assistant.connection"].set_paused(False)
        self.approve(action)
