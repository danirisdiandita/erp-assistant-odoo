import difflib
import json
import math
import unicodedata

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.modules.module import get_manifest
from odoo.tools import html2plaintext, plaintext2html

# "act" adds the declared business actions, deleting, and editing records past draft.
ACCESS_LEVELS = ["off", "read", "draft", "act"]
DRAFT_STATES = frozenset({"draft", "new"})
APP_ACCESS_PARAM = "erp_assistant.app_access"
ACCESS_NOTE = "[App access] The user allowed the app {app} at level {level}. Continue the task."

# Plumbing modules: their models are never business data, and an app's
# dependency walk stops at them.
INFRA_MODULES = frozenset(
    {
        "base",
        "base_setup",
        "base_import",
        "web",
        "web_editor",
        "web_tour",
        "bus",
        "http_routing",
        "mail",
        "portal",
        "auth_signup",
        "digest",
        "onboarding",
        "iap",
        "phone_validation",
        "sms",
        "snailmail",
        "payment",
        "spreadsheet",
    }
)

# No setting can open these: credentials, users and rights, configuration,
# messaging and payment plumbing, and the assistant's own data.
DENIED_PREFIXES = (
    "ir.",
    "res.users",
    "res.groups",
    "res.config",
    "base",
    "bus.",
    "mail.",
    "discuss.",
    "digest.",
    "portal.",
    "auth",
    "iap.",
    "payment.",
    "sms.",
    "snailmail.",
    "onboarding.",
    "web_editor.",
    "web_tour.",
    "spreadsheet",
    "fetchmail.",
    "google",
    "erp.assistant.",
    "res.partner.bank",
)

# Master data every business app works with. Readable as soon as any app is
# enabled, at the highest level of any enabled app.
SHARED_MODELS = frozenset(
    {
        "res.partner",
        "res.partner.category",
        "res.country",
        "res.country.state",
        "res.currency",
        "uom.uom",
        "product.product",
        "product.template",
        "product.category",
    }
)

SECRET_WORDS = frozenset({"password", "passwd", "secret", "token", "key", "signature", "otp", "totp"})
UNSAFE_TYPES = frozenset({"binary", "properties", "properties_definition", "reference", "many2one_reference"})
RELATIONAL_TYPES = frozenset({"many2one", "one2many", "many2many"})

# Fields the ORM, the workflow or the user owns. Setting them could move a
# record out of draft, change who sees it, or schedule an action.
NEVER_WRITE = frozenset(
    {
        "id",
        "display_name",
        "state",
        "active",
        "company_id",
        "company_ids",
        "access_token",
        "create_uid",
        "create_date",
        "write_uid",
        "write_date",
        "auto_post",
        "auto_post_until",
        "is_move_sent",
    }
)
NEVER_WRITE_PREFIXES = ("message_", "activity_", "website_message", "signup_")
# Links that would reconcile, pay, reverse or send a record rather than draft it.
NEVER_WRITE_BY_MODEL = {
    "account.move": frozenset(
        {
            "posted_before",
            "send_and_print_values",
            "payment_id",
            "payment_ids",
            "statement_line_id",
            "statement_line_ids",
            "reversal_move_id",
            "tax_cash_basis_rec_id",
            "tax_cash_basis_created_move_ids",
            "restrict_mode_hash_table",
            "secure_sequence_number",
            "inalterable_hash",
            "auto_post_origin_id",
            "tax_cash_basis_origin_move_id",
        }
    ),
    "account.move.line": frozenset(
        {
            "matching_number",
            "full_reconcile_id",
            "reconciled",
            "blocked",
            "payment_id",
            "statement_line_id",
        }
    ),
}
WRITABLE_TYPES = frozenset(
    {
        "char",
        "text",
        "html",
        "integer",
        "float",
        "monetary",
        "boolean",
        "selection",
        "date",
        "datetime",
        "many2one",
        "many2many",
        "one2many",
    }
)

DOMAIN_OPERATORS = frozenset(
    {
        "=",
        "!=",
        ">",
        ">=",
        "<",
        "<=",
        "like",
        "ilike",
        "not like",
        "not ilike",
        "in",
        "not in",
        "child_of",
        "=like",
        "=ilike",
    }
)
DOMAIN_ARITY = {"&": 2, "|": 2, "!": 1}
MAX_DOMAIN_TERMS = 30
MAX_LIST_VALUES = 200
MAX_TEXT_IN = 2000
MAX_LINES = 50
MAX_X2MANY_IDS = 100
NO_MAIL_CONTEXT = {
    "tracking_disable": True,
    "mail_create_nolog": True,
    "mail_notrack": True,
    "mail_create_nosubscribe": True,
    "mail_auto_subscribe_no_notify": True,
}


def clean_text(value, limit=None):
    """Drop control, zero-width and bidi characters; keep tabs and newlines."""
    text = "".join(ch for ch in str(value) if ch in "\t\n\r" or unicodedata.category(ch) not in ("Cc", "Cf"))
    if limit and len(text) > limit:
        return text[:limit] + "…"
    return text


def is_denied(model):
    """Models no setting can expose, by name alone."""
    return model.startswith(DENIED_PREFIXES)


def is_secret_name(name):
    parts = name.lower().split("_")
    return "api_key" in name.lower() or any(part in SECRET_WORDS for part in parts)


def _scalar(value):
    return value is None or isinstance(value, (str, bool, int, float))


class ErpAssistantAccess(models.AbstractModel):
    """Which models and fields the assistant may touch, and how values from the model are cleaned.

    Admins choose per installed app: off, read, or draft. The hard deny list
    and the field rules apply whatever the setting says.
    """

    _name = "erp.assistant.access"
    _description = "ERP Assistant App Access"

    # ------------------------------------------------------------- settings

    @api.model
    def get_app_access(self):
        self._check_admin()
        levels = self._app_levels()
        labels = {
            module.name: module.shortdesc
            for module in self.env["ir.module.module"].search([("name", "in", self._installed_apps())])
        }
        apps = []
        for module in self._installed_apps():
            owned = self._app_models(module)
            if owned:
                apps.append(
                    {
                        "module": module,
                        "name": labels.get(module) or module,
                        "level": levels.get(module, "off"),
                        "models": len(owned),
                    }
                )
        return sorted(apps, key=lambda app: app["name"].lower())

    @api.model
    def save_app_access(self, mapping):
        self._check_admin()
        if not isinstance(mapping, dict):
            raise UserError(_("App access must be a mapping of app to level."))
        listed = {app["module"] for app in self.get_app_access()}
        for module, level in mapping.items():
            if module not in listed:
                raise UserError(_("Unknown app: %s", module))
            if level not in ACCESS_LEVELS:
                raise UserError(_("Unknown access level %(level)s for %(app)s.", level=level, app=module))
        stored = {module: level for module, level in sorted(mapping.items()) if level != "off"}
        self.env["ir.config_parameter"].sudo().set_param(APP_ACCESS_PARAM, json.dumps(stored))
        return self.get_app_access()

    @api.model
    def allow_app(self, module, level, conversation_id=False):
        """Raise one app to ``level``, from an App access card in the chat; never lowers it.

        With ``conversation_id`` the chat gets a note of it, so the assistant can continue.
        """
        self._check_admin()
        if level not in ACCESS_LEVELS[1:]:
            raise UserError(_("Unknown access level %s.", level))
        levels = self._app_levels()
        if ACCESS_LEVELS.index(levels.get(module, "off")) < ACCESS_LEVELS.index(level):
            # An app without models of its own can be stored but not saved again.
            kept = {app: kept for app, kept in levels.items() if self._app_models(app)}
            self.save_app_access({**kept, module: level})
        allowed = self._app_levels().get(module, "off")
        if conversation_id:
            conversation = self.env["erp.assistant.conversation"].browse(
                conversation_id if isinstance(conversation_id, int) else []
            ).exists()
            if not conversation:
                raise UserError(_("This chat no longer exists."))
            conversation.check_access_rule("write")
            conversation._add_message("action", content=ACCESS_NOTE.format(app=module, level=allowed))
        return allowed

    @api.model
    def _model_apps(self, model):
        """The installed apps whose setting opens ``model``."""
        return [app for app in self._installed_apps() if model in self._app_models(app)]

    def _check_admin(self):
        if not self.env.is_system():
            raise AccessError(_("Only administrators can change what the assistant may use."))

    @api.model
    def _app_levels(self):
        """{app module: level} for installed apps that are not off."""
        # Every chat user's tools depend on this setting, but system parameters
        # are admin-only. Only this one parameter is read.
        raw = self.env["ir.config_parameter"].sudo().get_param(APP_ACCESS_PARAM) or "{}"
        try:
            stored = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(stored, dict):
            return {}
        installed = set(self._installed_apps())
        return {
            module: level
            for module, level in stored.items()
            if module in installed and level in ACCESS_LEVELS and level != "off"
        }

    # --------------------------------------------------------------- models

    # Module data comes from the loaded registry and manifests, not from
    # ir.module.module: users without technical rights must get the same answer.

    @api.model
    def _installed_apps(self):
        return sorted(
            name
            for name in self.env.registry._init_modules
            if get_manifest(name).get("application") and not name.startswith("erp_assistant")
        )

    @api.model
    def _app_modules(self, app):
        """The app plus the installed non-application, non-plumbing modules it depends on."""
        installed = self.env.registry._init_modules
        owned, todo = set(), [app]
        while todo:
            name = todo.pop()
            if name in owned:
                continue
            owned.add(name)
            todo.extend(
                dep
                for dep in get_manifest(name).get("depends", [])
                if dep in installed and dep not in INFRA_MODULES and not get_manifest(dep).get("application")
            )
        return owned

    @api.model
    def _app_models(self, app):
        modules = self._app_modules(app)
        return {
            name
            for name, model in self.env.registry.items()
            if model._original_module in modules and self._is_open(name)
        }

    @api.model
    def _is_open(self, model):
        """Whether a setting may expose ``model`` at all."""
        if model not in self.env or is_denied(model):
            return False
        cls = self.env[model]
        return not (cls._abstract or cls._transient)

    @api.model
    def _allowed_models(self):
        """{model: level} the assistant may use under the current settings."""
        levels = self._app_levels()
        allowed = {}
        for app, level in levels.items():
            for model in self._app_models(app):
                if ACCESS_LEVELS.index(level) > ACCESS_LEVELS.index(allowed.get(model, "off")):
                    allowed[model] = level
        top = max(levels.values(), key=ACCESS_LEVELS.index, default="off")
        if top != "off":
            allowed.update({model: top for model in SHARED_MODELS if self._is_open(model)})
        return allowed

    @api.model
    def _check(self, model, level):
        allowed = self._allowed_models().get(model, "off") if isinstance(model, str) else "off"
        if ACCESS_LEVELS.index(allowed) >= ACCESS_LEVELS.index(level):
            return self.env[model]
        apps = self._model_apps(model) if isinstance(model, str) and self._is_open(model) else []
        if allowed == "read":
            message = _("The assistant may only read %(model)s, not create or edit drafts.", model=model)
        elif allowed == "draft":
            message = _("The assistant may only draft %(model)s, not act on it.", model=model)
        else:
            message = _("The assistant may not use %(model)s.", model=model)
        if apps:
            message += " " + _(
                "It belongs to the app %(apps)s: call request_app_access with that app and level %(level)s.",
                apps=", ".join(apps), level=level,
            )
        else:
            message += " " + _("No App access setting can allow it.")
        raise UserError(message)

    @api.model
    def _can_act(self, model):
        return self._allowed_models().get(model) == "act"

    @api.model
    def _check_creatable(self, model):
        """Raise unless the assistant may create ``model`` records and they start as drafts,
        or its app allows actions.

        A related state (an order line's, a payment's) follows its parent, which must
        be a draft: ``_apply`` refuses a created record that is not one.
        """
        records = self._check(model, "draft")
        state = records._fields.get("state")
        if self._can_act(model):
            return records
        if state and not state.related and records.default_get(["state"]).get("state") not in DRAFT_STATES:
            raise UserError(
                _("%s records do not start as drafts, so the assistant cannot create them.", model)
            )
        return records

    @api.model
    def _check_draft_parent(self, model, name, record_id):
        """A new line may only be attached to a parent that is still a draft."""
        field = self.env[model]._fields[name]
        parent_model = self.env[field.comodel_name]
        is_line_of = any(
            f.type == "one2many" and f.comodel_name == model and f.inverse_name == name
            for f in parent_model._fields.values()
        )
        if is_line_of and "state" in parent_model._fields and not self._can_act(field.comodel_name):
            parent = parent_model.browse(record_id)
            if parent.state not in DRAFT_STATES:
                raise UserError(
                    _(
                        "%(parent)s is not a draft, so the assistant cannot add to it.",
                        parent=clean_text(parent.display_name or "", 100),
                    )
                )

    # --------------------------------------------------------------- fields

    @api.model
    def _safe_fields(self, model):
        """{name: fields_get info} the assistant may see on ``model``.

        fields_get runs as the current user, so fields guarded by groups the
        user lacks are already gone.
        """
        info = self.env[model].fields_get(
            attributes=["type", "string", "required", "readonly", "relation", "selection", "store"]
        )
        return {
            name: attrs
            for name, attrs in info.items()
            if not is_secret_name(name)
            and attrs["type"] not in UNSAFE_TYPES
            and not (attrs["type"] in RELATIONAL_TYPES and not self._is_relation_open(attrs.get("relation")))
        }

    @api.model
    def _is_relation_open(self, comodel):
        return bool(comodel) and comodel in self.env and not is_denied(comodel)

    @api.model
    def _writable_fields(self, model, creating=False):
        """Safe fields the assistant may set. A read-only plain stored field (such as
        an invoice's move_type) can still be given when creating, like a form default."""
        cls_fields = self.env[model]._fields
        never = NEVER_WRITE | NEVER_WRITE_BY_MODEL.get(model, frozenset())
        return {
            name: attrs
            for name, attrs in self._safe_fields(model).items()
            if attrs["type"] in WRITABLE_TYPES
            and not cls_fields[name].related
            and (
                not attrs.get("readonly")
                or (creating and cls_fields[name].store and not cls_fields[name].compute)
            )
            and name not in never
            and not name.startswith(NEVER_WRITE_PREFIXES)
        }

    @api.model
    def _field_path(self, model, path, stored=False):
        """Validate a dotted path; every hop must be a safe field. Returns the last field's info."""
        if not isinstance(path, str) or not path:
            raise UserError(_("A field name must be a non-empty string."))
        parts = path.split(".")
        if len(parts) > 4:
            raise UserError(_("Field paths may have at most 4 parts: %s", path))
        current = model
        for index, name in enumerate(parts):
            safe = self._safe_fields(current)
            if name not in safe:
                raise UserError(
                    _(
                        "%(model)s has no field %(field)s the assistant can use. Call describe_model to see "
                        "its fields.",
                        model=current,
                        field=name,
                    )
                )
            attrs = safe[name]
            if index < len(parts) - 1:
                if attrs["type"] not in RELATIONAL_TYPES:
                    raise UserError(_("%(field)s on %(model)s is not a relation.", field=name, model=current))
                current = attrs["relation"]
        if stored and not attrs.get("store"):
            raise UserError(
                _("%(field)s on %(model)s is not stored, so it cannot be used here.", field=path, model=model)
            )
        return attrs

    # --------------------------------------------------------------- domain

    @api.model
    def _clean_domain(self, model, domain):
        """Parse a model-written domain into an Odoo domain, or raise UserError."""
        if domain is None:
            return []
        if not isinstance(domain, list):
            raise UserError(_("domain must be a list."))
        if len(domain) > MAX_DOMAIN_TERMS:
            raise UserError(_("domain may have at most %s terms.", MAX_DOMAIN_TERMS))
        clean = []
        for term in domain:
            if isinstance(term, str):
                if term not in DOMAIN_ARITY:
                    raise UserError(_("Unknown domain operator %s. Use '&', '|' or '!'.", term))
                clean.append(term)
                continue
            if not (isinstance(term, list) and len(term) == 3):
                raise UserError(_("Each domain condition must be [field, operator, value]."))
            path, operator, value = term
            if operator not in DOMAIN_OPERATORS:
                raise UserError(
                    _(
                        "Operator %(op)s is not allowed. Use one of: %(ops)s",
                        op=operator,
                        ops=", ".join(sorted(DOMAIN_OPERATORS)),
                    )
                )
            self._field_path(model, path)
            clean.append((path, operator, self._clean_domain_value(value)))
        # Prefix notation, read right to left; leftover expressions are ANDed.
        depth = 0
        for term in reversed(clean):
            arity = DOMAIN_ARITY.get(term) if isinstance(term, str) else 0
            if depth < arity:
                raise UserError(_("The domain is not valid prefix notation."))
            depth += 1 - (arity or 0)
        return clean

    @api.model
    def _clean_domain_value(self, value):
        if isinstance(value, list):
            if len(value) > MAX_LIST_VALUES or not all(_scalar(v) for v in value):
                raise UserError(_("A domain list value must hold at most %s plain values.", MAX_LIST_VALUES))
            return [clean_text(v, MAX_TEXT_IN) if isinstance(v, str) else v for v in value]
        if not _scalar(value):
            raise UserError(_("A domain value must be a string, number, boolean, null or a list of those."))
        return clean_text(value, MAX_TEXT_IN) if isinstance(value, str) else value

    @api.model
    def _clean_order(self, model, order):
        if not order:
            return None
        if not isinstance(order, str):
            raise UserError(_("order must be a string such as 'date desc'."))
        clean = []
        for part in order.split(",")[:3]:
            words = part.split()
            if not words or len(words) > 2 or (len(words) == 2 and words[1].lower() not in ("asc", "desc")):
                raise UserError(_("order must look like 'field asc' or 'field desc'."))
            self._field_path(model, words[0], stored=True)
            if "." in words[0]:
                raise UserError(_("order cannot follow relations."))
            clean.append(" ".join([words[0], words[1].lower()] if len(words) == 2 else words))
        return ", ".join(clean)

    # --------------------------------------------------------------- output

    @api.model
    def _read_records(self, records, field_names, text_limit):
        """Read ``records`` as plain, size-capped JSON data with control characters removed."""
        safe = self._safe_fields(records._name)
        names = [name for name in field_names if name in safe]
        rows = records.read(names) if names else [{"id": rec.id} for rec in records]
        result = []
        for rec, row in zip(records, rows):
            out = {"id": rec.id, "display_name": clean_text(rec.display_name or "", text_limit)}
            for name in names:
                out[name] = self._output_value(safe[name]["type"], row[name], text_limit)
            out["url"] = f"/web#id={rec.id}&model={records._name}&view_type=form"
            result.append(out)
        return result

    @api.model
    def _output_value(self, ftype, value, text_limit):
        if ftype == "many2one":
            return {"id": value[0], "name": clean_text(value[1] or "", text_limit)} if value else None
        if ftype in ("one2many", "many2many"):
            return {"ids": value[:20], "count": len(value)}
        if ftype == "html":
            return clean_text(html2plaintext(value or ""), text_limit) if value else ""
        if isinstance(value, str):
            return clean_text(value, text_limit)
        if ftype == "date" and value:
            return fields.Date.to_string(value)
        if ftype == "datetime" and value:
            return fields.Datetime.to_string(value)
        return value

    # --------------------------------------------------------------- values

    @api.model
    def _clean_values(self, model, values, creating=False, nested=False):
        """Turn model-written ``values`` into ORM create/write values for ``model``, or raise UserError."""
        if not isinstance(values, dict) or not values:
            raise UserError(_("values must be a non-empty object of field names to values."))
        writable = self._writable_fields(model, creating=creating)
        if nested:
            # The parent record sets the link back to itself.
            inverse = {f.inverse_name for f in self.env[model]._fields.values() if f.type == "one2many"}
            writable = {name: attrs for name, attrs in writable.items() if name not in inverse}
        clean = {}
        for name, value in values.items():
            if name not in writable:
                if name in self.env[model]._fields:
                    raise UserError(
                        _("The assistant cannot set %(field)s on %(model)s.", field=name, model=model)
                    )
                close = difflib.get_close_matches(str(name), writable, n=3)
                hint = _(" Did you mean: %s?", ", ".join(close)) if close else ""
                raise UserError(
                    _(
                        "%(model)s has no field %(field)s.%(hint)s Call describe_model for the fields it can set.",
                        model=model,
                        field=name,
                        hint=hint,
                    )
                )
            clean[name] = self._clean_value(model, name, writable[name], value, nested)
            if writable[name]["type"] == "many2one" and clean[name]:
                self._check_draft_parent(model, name, clean[name])
        return clean

    @api.model
    def _clean_value(self, model, name, attrs, value, nested):
        ftype = attrs["type"]
        label = f"{model}.{name}"
        if value is None or (value is False and ftype not in ("boolean", "one2many", "many2many")):
            if attrs.get("required"):
                raise UserError(_("%s is required and cannot be empty.", label))
            return False
        cleaner = getattr(self, f"_clean_value_{ftype}", None)
        if cleaner is None:
            raise UserError(_("The assistant cannot set %(field)s (type %(type)s).", field=label, type=ftype))
        return cleaner(label, attrs, value, nested)

    def _clean_value_char(self, label, attrs, value, nested):
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise UserError(_("%s must be text.", label))
        text = clean_text(value)
        if len(text) > MAX_TEXT_IN:
            raise UserError(_("%(field)s is longer than %(max)s characters.", field=label, max=MAX_TEXT_IN))
        return text

    _clean_value_text = _clean_value_char

    def _clean_value_html(self, label, attrs, value, nested):
        # Text from the model is never stored as markup: escape it, then wrap in paragraphs.
        return plaintext2html(self._clean_value_char(label, attrs, value, nested))

    def _clean_value_integer(self, label, attrs, value, nested):
        if isinstance(value, bool) or not isinstance(value, int):
            raise UserError(_("%s must be a whole number.", label))
        return value

    def _clean_value_float(self, label, attrs, value, nested):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise UserError(_("%s must be a number.", label))
        return value

    _clean_value_monetary = _clean_value_float

    def _clean_value_boolean(self, label, attrs, value, nested):
        if not isinstance(value, bool):
            raise UserError(_("%s must be true or false.", label))
        return value

    def _clean_value_selection(self, label, attrs, value, nested):
        keys = [key for key, _label in attrs.get("selection") or []]
        if value not in keys:
            raise UserError(
                _("%(field)s must be one of: %(keys)s", field=label, keys=", ".join(map(str, keys)))
            )
        return value

    def _clean_value_date(self, label, attrs, value, nested):
        if not isinstance(value, str):
            raise UserError(_("%s must be a date as YYYY-MM-DD.", label))
        try:
            return fields.Date.to_string(fields.Date.to_date(value))
        except ValueError:
            raise UserError(_("%s must be a date as YYYY-MM-DD.", label)) from None

    def _clean_value_datetime(self, label, attrs, value, nested):
        if not isinstance(value, str):
            raise UserError(_("%s must be a date and time as YYYY-MM-DD HH:MM:SS (UTC).", label))
        try:
            return fields.Datetime.to_string(fields.Datetime.to_datetime(value))
        except ValueError:
            raise UserError(_("%s must be a date and time as YYYY-MM-DD HH:MM:SS (UTC).", label)) from None

    def _clean_value_many2one(self, label, attrs, value, nested):
        return self._existing_ids(label, attrs["relation"], [value]).id

    def _clean_value_many2many(self, label, attrs, value, nested):
        if not isinstance(value, list) or len(value) > MAX_X2MANY_IDS:
            raise UserError(
                _("%(field)s must be a list of at most %(max)s IDs.", field=label, max=MAX_X2MANY_IDS)
            )
        return [Command.set(self._existing_ids(label, attrs["relation"], value).ids)]

    def _clean_value_one2many(self, label, attrs, value, nested):
        if nested:
            raise UserError(_("%s: lines inside lines are not supported.", label))
        if not isinstance(value, list) or not value or len(value) > MAX_LINES:
            raise UserError(
                _("%(field)s must be a list of 1 to %(max)s line objects.", field=label, max=MAX_LINES)
            )
        self._check_creatable(attrs["relation"])
        return [
            Command.create(self._clean_values(attrs["relation"], line, creating=True, nested=True))
            for line in value
        ]

    @api.model
    def _existing_ids(self, label, comodel, ids):
        if not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids):
            raise UserError(_("%s needs record IDs (whole numbers). Look the records up first.", label))
        records = self.env[comodel].browse(ids).exists()
        missing = sorted(set(ids) - set(records.ids))
        if missing:
            raise UserError(
                _(
                    "%(field)s: no %(model)s with ID %(ids)s. Look the record up first.",
                    field=label,
                    model=comodel,
                    ids=", ".join(map(str, missing)),
                )
            )
        records.check_access_rights("read")
        records.check_access_rule("read")
        return records
