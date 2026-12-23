from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from .common import chat_agent, run_tool


@tagged("post_install", "-at_install")
class TestAuditLog(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].set_param("erp_assistant.app_access", '{"account": "act", "contacts": "act"}')
        cls.user = new_test_user(cls.env, login="audit_user", groups="base.group_user,base.group_partner_manager")
        cls.admin = cls.env.ref("base.user_admin")
        cls.Log = cls.env["erp.assistant.action"].with_user(cls.admin)

    def change(self, tool, approve=True, **arguments):
        agent = chat_agent(self.env(user=self.user))
        result, is_error = run_tool(agent, tool, arguments)
        self.assertFalse(is_error, result)
        action = agent.env["erp.assistant.action"].search([("state", "=", "pending")], limit=1)
        if approve is not None:
            action.decide_action(action.id, approve)
        return self.Log.browse(action.id)

    def read_log(self, action):
        """What the list and form views load for an administrator."""
        spec = {}
        for view_id, view_type in self.env.ref("erp_assistant.audit_log_action").views:
            spec.update(self.Log.get_view(view_id, view_type)["models"])
        names = [name for name in spec["erp.assistant.action"] if name in self.Log._fields]
        return action.read(names)[0]

    def test_admin_reads_what_another_user_was_shown(self):
        action = self.change("create_record", model="res.partner", values={"name": "<b>Ana</b>", "phone": "123"})
        entry = self.read_log(action)
        self.assertEqual((entry["user_id"][0], entry["state"], entry["operation"]), (self.user.id, "done", "create"))
        self.assertEqual(entry["record_name"], action.result["display_name"])
        self.assertIn("<td>123</td>", entry["preview_html"])
        self.assertNotIn("<b>", entry["preview_html"])

    def test_entry_opens_its_record(self):
        action = self.change("create_record", model="res.partner", values={"name": "Ana"})
        opened = action.action_open_record()
        partner = self.env["res.partner"].browse(opened["res_id"])
        self.assertEqual((opened["res_model"], partner.name), ("res.partner", "Ana"))
        partner.unlink()
        with self.assertRaises(UserError):
            action.action_open_record()

    def test_cancelled_new_record_has_nothing_to_open(self):
        action = self.change("create_record", approve=False, model="res.partner", values={"name": "Ana"})
        self.assertEqual((action.state, action.record_name, action.has_record), ("cancelled", False, False))

    def test_changed_record_is_named_even_when_cancelled(self):
        partner = self.env["res.partner"].create({"name": "Ana"})
        action = self.change("update_record", approve=False, model="res.partner", record_id=partner.id, values={"phone": "1"})
        self.assertEqual((action.record_name, action.action_open_record()["res_id"]), ("Ana", partner.id))

    def test_log_is_read_only_and_users_see_only_their_own(self):
        action = self.change("create_record", model="res.partner", values={"name": "Ana"})
        for change in (lambda: action.write({"summary": "x"}), action.unlink, lambda: action.copy()):
            with self.assertRaises(AccessError):
                change()
        other = new_test_user(self.env, login="audit_other", groups="base.group_user")
        self.assertFalse(self.Log.with_user(other).search([]))
