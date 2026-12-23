{
    "name": "ERP Assistant",
    "version": "17.0.2.5.0",
    "summary": "AI chat assistant that works inside Odoo",
    "description": """
Chat with an AI assistant that acts in Odoo through tools.
Supports Claude (Anthropic), OpenAI, OpenRouter, and mockup replies that need
no API key. Skill modules such as
erp_assistant_account add tools; this module holds the chat, the provider
connection and the tool registry.
""",
    "category": "Productivity",
    "author": "Norma Dani Risdiandita",
    "website": "https://github.com/danirisdiandita/erp-assistant-odoo",
    "license": "LGPL-3",
    "images": ["static/description/banner.png"],
    "depends": ["base", "base_setup"],
    "data": [
        "security/erp_assistant_security.xml",
        "security/ir.model.access.csv",
        "data/ir_cron.xml",
        "views/conversation_views.xml",
        "views/settings_action.xml",
        "views/res_config_settings_views.xml",
        "views/usage_views.xml",
        "views/audit_views.xml",
        "views/menus.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "erp_assistant/static/src/chat/**/*",
            "erp_assistant/static/src/settings/**/*",
        ],
        "web.qunit_suite_tests": ["erp_assistant/static/tests/**/*"],
    },
    "installable": True,
    "application": True,
}
