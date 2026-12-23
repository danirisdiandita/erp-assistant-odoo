import json

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.erp_assistant.models.access import APP_ACCESS_PARAM, clean_text


@tagged("post_install", "-at_install")
class TestAppAccessSettings(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.access = cls.env["erp.assistant.access"]
        cls.user = new_test_user(cls.env, login="access_user", groups="base.group_user")
        cls.env["ir.config_parameter"].set_param(APP_ACCESS_PARAM, False)

    def test_listing_hides_assistant_and_apps_without_models(self):
        modules = [app["module"] for app in self.access.get_app_access()]
        self.assertNotIn("erp_assistant", modules)
        self.assertNotIn("mail", modules)
        for app in self.access.get_app_access():
            self.assertEqual(app["level"], "off")
            self.assertGreater(app["models"], 0)

    def test_non_admin_cannot_read_or_save(self):
        with self.assertRaises(AccessError):
            self.access.with_user(self.user).get_app_access()
        with self.assertRaises(AccessError):
            self.access.with_user(self.user).save_app_access({})

    def test_save_rejects_unknown_app_and_level(self):
        with self.assertRaises(UserError):
            self.access.save_app_access({"mail": "read"})
        with self.assertRaises(UserError):
            self.access.save_app_access({"erp_assistant": "draft"})
        apps = self.access.get_app_access()
        if apps:
            with self.assertRaises(UserError):
                self.access.save_app_access({apps[0]["module"]: "post"})

    def test_no_apps_enabled_offers_only_tools_without_record_data(self):
        agent = self.env["erp.assistant.agent"].with_user(self.user)
        self.assertEqual([t["name"] for t in agent._get_tool_definitions()], ["ask_user", "find_apps", "get_context", "request_app_access"])
        result, is_error = agent._run_tool("search_records", {"model": "res.partner"})
        self.assertTrue(is_error)
        self.assertIn("request_app_access", result)

    def test_clean_text_strips_control_zero_width_and_bidi(self):
        self.assertEqual(clean_text("a\u200bb\u202ec\x00d\u2066e\tf\ng"), "abcde\tf\ng")
        self.assertEqual(clean_text("x" * 10, 4), "xxxx…")


@tagged("post_install", "-at_install")
class TestRecordSanitising(TransactionCase):
    """Domain and value cleaning, on base's res.partner so no app is needed."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.access = cls.env["erp.assistant.access"]

    def test_domain_accepts_prefix_notation(self):
        domain = ["|", ["name", "ilike", "deco"], "!", ["country_id.code", "in", ["BE", "FR"]]]
        self.assertEqual(
            self.access._clean_domain("res.partner", domain),
            ["|", ("name", "ilike", "deco"), "!", ("country_id.code", "in", ["BE", "FR"])],
        )

    def test_domain_rejections(self):
        bad = {
            "denied hop": [["user_ids.login", "=", "admin"]],
            "denied hop deeper": [["child_ids.user_ids.login", "=", "admin"]],
            "operator": [["name", "=?", "x"]],
            "sql-ish operator": [["name", "any", []]],
            "secret field": [["signup_token", "!=", False]],
            "unknown field": [["nope", "=", 1]],
            "dict value": [["name", "=", {"a": 1}]],
            "nested list": [["id", "in", [[1]]]],
            "shape": [["name", "="]],
            "logic op": ["^", ["name", "=", "x"]],
            "dangling or": ["|", ["name", "=", "x"]],
            "not a list": "name = x",
        }
        for label, domain in bad.items():
            with self.subTest(label), self.assertRaises(UserError):
                self.access._clean_domain("res.partner", domain)

    def test_order_validation(self):
        self.assertEqual(self.access._clean_order("res.partner", "name desc, id"), "name desc, id")
        for order in (
            "name; drop table",
            "display_name",
            "signup_token desc",
            "name sideways",
            "country_id.code",
        ):
            with self.subTest(order), self.assertRaises(UserError):
                self.access._clean_order("res.partner", order)

    def test_safe_fields_drop_secrets_binaries_and_denied_relations(self):
        safe = self.access._safe_fields("res.partner")
        for name in ("signup_token", "image_1920", "user_ids", "bank_ids", "message_ids", "create_uid"):
            self.assertNotIn(name, safe)
        self.assertIn("name", safe)
        self.assertIn("country_id", safe)

    def test_values_are_typed_and_cleaned(self):
        country = self.env.ref("base.be")
        values = self.access._clean_values(
            "res.partner",
            {
                "name": "Ac\u200bme\u202e Corp\x07",
                "comment": "<script>alert(1)</script>",
                "is_company": True,
                "country_id": country.id,
            },
            creating=True,
        )
        self.assertEqual(values["name"], "Acme Corp")
        self.assertNotIn("<script>", values["comment"])
        self.assertIn("&lt;script&gt;", values["comment"])
        self.assertEqual(values["country_id"], country.id)

    def test_value_rejections(self):
        bad = {
            "unknown field": {"nope": 1},
            "active": {"active": False},
            "company": {"company_id": self.env.company.id},
            "secret": {"signup_token": "x"},
            "bool for char": {"name": True},
            "bool for int": {"color": True},
            "too long": {"name": "x" * 2001},
            "missing record": {"country_id": 999999999},
            "id as string": {"country_id": "1"},
            "bad selection": {"type": "nope"},
            "bad date": {"date": "17/12/2026"},
            "too many lines": {"child_ids": [{"name": f"Kid {i}"} for i in range(51)]},
            "empty": {},
            "not an object": ["name"],
        }
        for label, values in bad.items():
            with self.subTest(label), self.assertRaises(UserError):
                self.access._clean_values("res.partner", values, creating=True)

    def test_unknown_field_error_lists_valid_names(self):
        with self.assertRaises(UserError) as caught:
            self.access._clean_values("res.partner", {"nmae": "x"}, creating=True)
        self.assertIn("Did you mean: name?", str(caught.exception))
        self.assertIn("describe_model", str(caught.exception))

    def test_param_stores_only_enabled_apps(self):
        apps = self.access.get_app_access()
        if not apps:
            self.skipTest("No installed app owns models the assistant could use.")
        module = apps[0]["module"]
        result = self.access.save_app_access({module: "read", **{a["module"]: "off" for a in apps[1:]}})
        stored = json.loads(self.env["ir.config_parameter"].get_param("erp_assistant.app_access"))
        self.assertEqual(stored, {module: "read"})
        self.assertEqual(next(a for a in result if a["module"] == module)["level"], "read")
