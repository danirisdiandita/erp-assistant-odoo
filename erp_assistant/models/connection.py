import json
import math

from odoo import _, api, models
from odoo.exceptions import AccessError, UserError

from ..providers import PROVIDERS, resolve_api_key

# Providers an admin can connect with an API key, and whether each needs a model ID.
MODEL_REQUIRED = {"openrouter": True, "anthropic": False, "openai": True}
AUDIENCE_PARAM = "erp_assistant.audience"
PAUSED_PARAM = "erp_assistant.paused"
# Who may chat with the connected AI. "Only me" is "members" with one user.
AUDIENCE_MODES = ("everyone", "members")
EVERYONE = {"mode": "everyone", "user_ids": []}
# Token limits (0: no limit) and USD per million tokens (0: unknown), each stored as
# the system parameter erp_assistant.<part>.<name>. Enforced in erp.assistant.usage.
BUDGET = {
    "limits": {"user_daily_tokens": int, "company_monthly_tokens": int},
    "prices": {"input": float, "output": float},
}


class ErpAssistantConnection(models.AbstractModel):
    """Whether an AI provider is connected, and connecting one with an API key.

    The status sent to the browser never contains an API key or any part of one.
    """

    _name = "erp.assistant.connection"
    _description = "ERP Assistant AI Connection"

    @api.model
    def get_status(self):
        # Every chat user needs the status, but provider settings are system
        # parameters only admins may read. Only the provider name leaves this method.
        params = self.env["ir.config_parameter"].sudo()
        provider = params.get_param("erp_assistant.provider") or False
        connected = provider == "manual" or bool(
            resolve_api_key(provider, params.get_param(f"erp_assistant.{provider}_api_key"))
        )
        return {
            "connected": connected,
            "can_use": connected and self._may_use(),
            "paused": self._is_paused(),
            "provider": provider,
            "provider_label": dict(PROVIDERS).get(provider, False),
            "can_configure": self.env.is_system(),
        }

    def _is_paused(self):
        return self.env["ir.config_parameter"].sudo().get_param(PAUSED_PARAM) == "1"

    def _check_not_paused(self):
        if self._is_paused():
            raise UserError(_("An administrator paused the assistant. Nothing was changed."))

    @api.model
    def set_paused(self, paused):
        """The kill switch: while paused no reply runs and no change is written."""
        self._check_admin()
        self.env["ir.config_parameter"].sudo().set_param(PAUSED_PARAM, "1" if paused else False)
        return self.get_status()

    def _audience(self):
        # Unset means everyone, as before the setting existed.
        try:
            audience = json.loads(self.env["ir.config_parameter"].sudo().get_param(AUDIENCE_PARAM) or "null")
        except ValueError:
            audience = None
        if not isinstance(audience, dict) or audience.get("mode") not in AUDIENCE_MODES:
            return dict(EVERYONE)
        user_ids = audience.get("user_ids")
        return {"mode": audience["mode"], "user_ids": [i for i in user_ids if isinstance(i, int)]
                if isinstance(user_ids, list) else []}

    def _may_use(self):
        audience = self._audience()
        return audience["mode"] == "everyone" or self.env.uid in audience["user_ids"]

    @api.model
    def get_settings(self):
        """Current provider and model for the AI settings dialog.

        ``has_key`` says per provider whether a key is stored or set in the
        server environment, so the dialog can offer to keep it. Never the key itself.
        """
        self._check_admin()
        params = self.env["ir.config_parameter"].sudo()
        return {
            "provider": params.get_param("erp_assistant.provider") or False,
            "model": params.get_param("erp_assistant.model") or "",
            "audience": self._audience(),
            "has_key": {
                provider: bool(resolve_api_key(provider, params.get_param(f"erp_assistant.{provider}_api_key")))
                for provider in MODEL_REQUIRED
            },
            "limits": self._budget("limits"),
            "prices": self._budget("prices"),
        }

    @api.model
    def _budget(self, part):
        """The ``limits`` or ``prices`` in force."""
        # Chat users are held to them but may not read system parameters.
        params = self.env["ir.config_parameter"].sudo()
        values = {}
        for name, number in BUDGET[part].items():
            try:
                values[name] = number(params.get_param(f"erp_assistant.{part}.{name}") or 0)
            except ValueError:
                values[name] = number(0)
        return values

    @api.model
    def save_settings(self, values):
        """Save the settings page in one transaction. ``values`` holds only the parts
        that changed: ``connection`` ``{provider, api_key, model}`` (see ``save_api_key``),
        ``audience`` ``{mode, user_ids}`` (see ``AUDIENCE_MODES``), ``limits`` and
        ``prices`` (see ``BUDGET``) and ``app_access`` ``{module: level}``
        (see ``erp.assistant.access.save_app_access``)."""
        self._check_admin()
        if not isinstance(values, dict):
            raise UserError(_("Nothing to save."))
        audience = self._clean_audience(values["audience"]) if "audience" in values else None
        budget = {part: self._clean_budget(part, values[part]) for part in BUDGET if part in values}
        if "connection" in values:
            connection = values["connection"] if isinstance(values["connection"], dict) else {}
            self.save_api_key(connection.get("provider"), connection.get("api_key"), connection.get("model"))
        if audience is not None:
            self.env["ir.config_parameter"].sudo().set_param(AUDIENCE_PARAM, json.dumps(audience))
        for part, numbers in budget.items():
            for name, number in numbers.items():
                self.env["ir.config_parameter"].sudo().set_param(f"erp_assistant.{part}.{name}", number)
        if "app_access" in values:
            self.env["erp.assistant.access"].save_app_access(values["app_access"])
        return self.get_status()

    @api.model
    def save_api_key(self, provider, api_key, model=False):
        """Connect ``provider``. An empty ``api_key`` keeps the key already stored or set in the environment."""
        self._check_admin()
        if provider not in MODEL_REQUIRED:
            raise UserError(_("Unknown AI provider: %s", provider))
        api_key = (api_key or "").strip()
        model = (model or "").strip()
        params = self.env["ir.config_parameter"].sudo()
        if not api_key and not resolve_api_key(provider, params.get_param(f"erp_assistant.{provider}_api_key")):
            raise UserError(_("Enter an API key."))
        if MODEL_REQUIRED[provider] and not model:
            raise UserError(_("Enter a model ID."))
        params.set_param("erp_assistant.provider", provider)
        if api_key:
            params.set_param(f"erp_assistant.{provider}_api_key", api_key)
        # An empty model is removed, so the Claude adapter uses its default model.
        params.set_param("erp_assistant.model", model or False)
        return self.get_status()

    def _clean_budget(self, part, numbers):
        if not isinstance(numbers, dict) or set(numbers) - set(BUDGET[part]):
            raise UserError(_("Nothing to save."))
        for name, number in numbers.items():
            allowed = int if BUDGET[part][name] is int else (int, float)
            if isinstance(number, bool) or not isinstance(number, allowed) or not 0 <= number < math.inf:
                raise UserError(
                    _("A token limit must be a whole number, 0 or more.") if part == "limits"
                    else _("A price must be a number, 0 or more.")
                )
        return numbers

    def _clean_audience(self, audience):
        mode = audience.get("mode") if isinstance(audience, dict) else None
        if mode not in AUDIENCE_MODES:
            raise UserError(_("Choose who can use the AI."))
        if mode == "everyone":
            return dict(EVERYONE)
        ids = audience.get("user_ids")
        ids = [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else []
        users = self.env["res.users"].search([("id", "in", ids), ("share", "=", False)])
        if not users:
            raise UserError(_("Choose at least one person who can use the AI."))
        return {"mode": "members", "user_ids": sorted(users.ids)}

    def _check_admin(self):
        if not self.env.is_system():
            raise AccessError(_("Only administrators can change the AI provider."))
