import json
import logging
from collections import namedtuple
from datetime import timedelta

from odoo import Command, _, _lt, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import format_amount, format_datetime, formatLang, html2plaintext

from .access import DRAFT_STATES, NO_MAIL_CONTEXT, clean_text
from .agent import CONVERSATION_KEY

_logger = logging.getLogger(__name__)

EXPIRY = timedelta(hours=24)
SUMMARY_LIMIT = 300
LABEL_LIMIT = 40
PREVIEW_LIMIT = 200
RESULT_TEXT_LIMIT = 300

# Context markers that only server code can hold: an RPC context is JSON, so it
# can never carry these objects. They gate who may create and decide actions.
_PROPOSING = object()
_DECIDING = object()
DECIDED_FIELDS = frozenset({"state", "result", "error", "decided_at", "undo"})

# A checked change: the operation, the record it is about (empty for a create), its
# cleaned values or parameters, its risk, and the catalogue spec (for an undo, the
# action being undone).
Change = namedtuple("Change", "operation target values risk spec", defaults=[None])

# Set by our code, never by the model. It decides what the card warns about.
RISKS = {
    "draft": "Easily undone",
    "commit": "Commits the business",
    "external": "Leaves Odoo or can't be undone",
}

STATES = [
    ("pending", "Waiting for approval"),
    ("done", "Done"),
    ("cancelled", "Cancelled"),
    ("expired", "Expired"),
    ("failed", "Failed"),
    ("undone", "Undone"),
]
# What the model reads on its next turn about each outcome.
NOTES = {
    "done": "[Approval] The user approved: {summary}. Result: {display_name} {url}",
    "cancelled": "[Approval] The user cancelled: {summary}. Nothing was changed.",
    "expired": "[Approval] The user did not decide in time, so this expired: {summary}. Nothing was changed.",
    "failed": "[Approval] The user approved: {summary}. It failed, nothing was changed: {error}",
    "undone": "[Approval] The user undid: {summary}.",
}
CHANGED_SINCE = _lt(
    "Something on this card changed after it was proposed, so nothing was done. Ask for it again to see it as it is now."
)
PROPOSAL_NOTE = (
    "Nothing has been written yet. The change happens only if the user clicks the approve "
    "button on the card shown in the chat. Do not say it is done: tell the user what you "
    "proposed and that they can approve or cancel it below."
)


def clean_line(value, limit):
    """One line of cleaned text, at most ``limit`` characters."""
    return " ".join(clean_text(value or "").split())[:limit].strip()


class ErpAssistantAction(models.Model):
    """A write the assistant proposed. Nothing is written until the user approves it.

    The proposed values are stored as the model sent them and are cleaned and
    checked again, as the deciding user, when the change is executed.
    """

    _name = "erp.assistant.action"
    _description = "ERP Assistant Proposed Change"
    _order = "id"

    conversation_id = fields.Many2one(
        # Kept without its chat when the chat is deleted: this table is the audit log.
        "erp.assistant.conversation", readonly=True, index=True, ondelete="set null"
    )
    user_id = fields.Many2one(
        "res.users", required=True, readonly=True, index=True, ondelete="cascade",
        default=lambda self: self.env.user,
    )
    company_id = fields.Many2one(
        "res.company", required=True, readonly=True, default=lambda self: self.env.company
    )
    operation = fields.Selection([("create", "Create"), ("update", "Update"), ("delete", "Delete"), ("action", "Action"), ("undo", "Undo")],
        required=True, readonly=True,
    )
    action_name = fields.Char(readonly=True, help="The catalogue action, for the action operation.")
    undo_of_id = fields.Many2one("erp.assistant.action", readonly=True, ondelete="set null")
    risk = fields.Selection(list(RISKS.items()), required=True, default="draft", readonly=True)
    plan_id = fields.Many2one("erp.assistant.plan", readonly=True, index=True, ondelete="set null")
    plan_step = fields.Integer(readonly=True, help="1-based step of the plan this change carries out.")
    model = fields.Char(required=True, readonly=True)
    record_id = fields.Integer(readonly=True)
    values = fields.Json(readonly=True)
    summary = fields.Text(readonly=True)
    approve_label = fields.Char(readonly=True)
    cancel_label = fields.Char(readonly=True)
    preview = fields.Json(readonly=True, help="[{label, value}] rows describing exactly what will be written.")
    state = fields.Selection(STATES, required=True, default="pending", readonly=True, index=True)
    result = fields.Json(readonly=True, help="{id, display_name, url, state} of the written record.")
    undo = fields.Json(readonly=True, help="What reversing the change needs; empty when it can't be undone.")
    error = fields.Text(readonly=True)
    decided_at = fields.Datetime(readonly=True)
    ai_model = fields.Char("AI model", readonly=True, help="The model that proposed the change.")

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.context.get("erp_assistant_action") is not _PROPOSING:
            raise AccessError(_("Only the assistant can propose changes."))
        return super().create(vals_list)

    def write(self, vals):
        if self.env.context.get("erp_assistant_action") is not _DECIDING or set(vals) - DECIDED_FIELDS:
            raise AccessError(_("A proposed change cannot be edited."))
        return super().write(vals)

    # ---------------------------------------------------------------- propose

    @api.model
    def _propose(
        self, operation, model, values, summary, record_id=None, action_name=None, undo_of=None,
        plan_step=None, approve_label=None, cancel_label=None,
    ):
        """Check and dry-run a change, then store it as pending. Called by the write tools."""
        conversation = self.env["erp.assistant.conversation"].browse(self.env.context.get(CONVERSATION_KEY))
        if not conversation.exists() or conversation.user_id != self.env.user:
            raise UserError("Changes can only be proposed from the user's own chat.")
        if self.search_count([("conversation_id", "=", conversation.id), ("state", "=", "pending")]):
            raise UserError(
                "A proposed change is already waiting for the user's decision in this chat. Wait for "
                "the user to approve or cancel it before proposing another."
            )
        form = conversation._missing_form(model, values) if operation == "create" else None
        if form:
            raise UserError(
                f"The user must see the {form} form first. Call ask_user with form \"{form}\" and put what you "
                "already know in known. Propose this again once the user has answered."
            )
        if conversation._pending_form():
            raise UserError("The user is still answering your form. Propose nothing in the same turn as ask_user.")
        summary = clean_line(summary, SUMMARY_LIMIT) if isinstance(summary, str) else ""
        if not summary:
            raise UserError("summary must describe the change in one short sentence.")
        plan = self.env["erp.assistant.plan"]
        if plan_step is not None:
            plan = conversation._current_plan()
            plan._check_step(plan_step)
        checked = self._in_user_locale()
        change = checked._prepare(operation, model, record_id, values, action_name, undo_of)
        preview = checked._preview(change) + checked._dry_run(change)
        action = self.with_context(erp_assistant_action=_PROPOSING).create({
            "conversation_id": conversation.id,
            "user_id": self.env.uid,
            "company_id": self.env.company.id,
            "operation": operation,
            "model": change.target._name,
            "record_id": change.target.id,
            "values": values,
            "action_name": action_name,
            "undo_of_id": undo_of.id if undo_of else False,
            "risk": change.risk,
            "plan_id": plan.id,
            "plan_step": plan_step or 0,
            "summary": summary,
            "ai_model": conversation.message_ids.filtered(lambda m: m.role == "assistant")[-1:].model,
            "approve_label": clean_line(approve_label if isinstance(approve_label, str) else "", LABEL_LIMIT),
            "cancel_label": clean_line(cancel_label if isinstance(cancel_label, str) else "", LABEL_LIMIT),
            "preview": preview,
        })
        return {"status": "awaiting_approval", "action_id": action.id, "summary": summary, "note": PROPOSAL_NOTE}

    def _in_user_locale(self):
        """The preview is compared again on approval, so it can't depend on where it is built."""
        return self.with_context(lang=self.env.user.lang, tz=self.env.user.tz)

    # Each operation has a _prepare_<operation> (check access and state, clean the
    # values, return a Change) and an _apply_<operation> (write it, return the record
    # and what undoing it needs, or None when it can't be undone).

    @api.model
    def _prepare(self, operation, model, record_id, values, action_name=None, undo_of=None):
        if operation == "undo":
            return self._prepare_undo(undo_of)
        if operation == "action":
            return self._prepare_action(model, record_id, values, action_name)
        return getattr(self, f"_prepare_{operation}")(model, record_id, values)

    @api.model
    def _target(self, records, record_id):
        if isinstance(record_id, bool) or not isinstance(record_id, int):
            raise UserError("record_id must be a record ID.")
        record = records.browse(record_id).exists()
        if not record:
            raise UserError(f"No {records._name} with ID {record_id}. Look the record up first.")
        record.check_access_rule("read")
        return record

    @api.model
    def _prepare_create(self, model, record_id, values):
        access = self.env["erp.assistant.access"]
        target = access._check_creatable(model)
        return Change("create", target, access._clean_values(model, values, creating=True), "draft")

    @api.model
    def _prepare_update(self, model, record_id, values):
        access = self.env["erp.assistant.access"]
        records = access._check(model, "draft")
        if access._can_act(model):
            record = self._target(records, record_id)
            risk = "draft" if "state" in records._fields and record.state in DRAFT_STATES else "commit"
            return Change("update", record, access._clean_values(model, values), risk)
        if "state" not in records._fields:
            raise UserError(
                f"{model} has no draft state. The assistant can only edit drafts, unless its app allows "
                "actions: call request_app_access with level act."
            )
        record = self._target(records, record_id)
        if record.state not in DRAFT_STATES:
            raise UserError(
                f"{clean_text(record.display_name or '', 100)} is not a draft (state: {record.state}). "
                "Editing it needs the app's actions: call request_app_access with level act."
            )
        return Change("update", record, access._clean_values(model, values), "draft")

    @api.model
    def _prepare_delete(self, model, record_id, values):
        records = self.env["erp.assistant.access"]._check(model, "act")
        return Change("delete", self._target(records, record_id), {}, "external")

    @api.model
    def _prepare_action(self, model, record_id, values, action_name):
        catalogue = self.env["erp.assistant.agent"]._available_actions()
        spec = catalogue.get(action_name)
        if not spec:
            raise UserError(f"Unknown action {action_name}. Use one listed in the run_action tool.")
        records = self.env["erp.assistant.access"]._check(model, "act")
        if not self.env["erp.assistant.agent"]._action_applies(spec, model):
            raise UserError(f"{action_name} does not apply to {model}.")
        record = self._target(records, record_id)
        states = spec.get("states")
        if states and record.state not in states:
            raise UserError(
                f"{clean_text(record.display_name or '', 100)} is in state {record.state}; "
                f"{action_name} needs {' or '.join(states)}."
            )
        params = self.env["erp.assistant.agent"]._clean_params(spec, values)
        risk = spec["risk"]
        if risk not in RISKS:
            risk = getattr(self.env["erp.assistant.agent"], risk)(record, **params)
        return Change("action", record, params, risk, spec)

    @api.model
    def _prepare_undo(self, undo_of):
        if not undo_of or undo_of.user_id != self.env.user:
            raise UserError("No such change by this user. Call list_changes first.")
        undo_of._check_undoable()
        return Change("undo", undo_of._undo_target(), {}, "commit", undo_of)

    @api.model
    def _apply(self, change):
        """The one place that writes a proposed change. Returns ``(record, undo)``."""
        change = change._replace(target=change.target.with_context(**NO_MAIL_CONTEXT))
        return getattr(self, f"_apply_{change.operation}")(change)

    @api.model
    def _apply_create(self, change):
        record = change.target.create(change.values)
        draft = "state" not in record._fields or record.state in DRAFT_STATES
        if not draft and not self.env["erp.assistant.access"]._can_act(record._name):
            raise UserError(f"The change would move {record._name} out of draft, so it was not saved.")
        self.env.flush_all()
        return record, {"written": str(record.write_date)} if draft else None

    @api.model
    def _apply_update(self, change):
        record, names = change.target, list(change.values)
        state = record.state if "state" in record._fields else None
        before = self._snapshot(record, names)
        record.write(change.values)
        if state is not None and record.state != state:
            raise UserError(f"The change would move {record._name} out of {state}, so it was not saved.")
        self.env.flush_all()
        return record, {"before": before, "after": self._snapshot(record, names)}

    @api.model
    def _apply_delete(self, change):
        change.target.unlink()
        self.env.flush_all()
        return change.target.browse(), None

    @api.model
    def _apply_action(self, change):
        record, spec = change.target, change.spec
        agent = self.env["erp.assistant.agent"]
        before = self._snapshot(record, spec["restores"]) if "restores" in spec else None
        result = getattr(agent, spec["method"])(record, **change.values)
        result = result if isinstance(result, models.BaseModel) and result else record
        self.env.flush_all()
        undo = None
        if before is not None:
            undo = {"before": before, "after": self._snapshot(record, spec["restores"])}
        elif spec.get("undo") and change.risk != "external":
            undo = {"state": record.state if "state" in record._fields else None,
                    "result_model": result._name, "result_ids": result.ids}
        return result, undo

    @api.model
    def _apply_undo(self, change):
        original, record = change.spec, change.target
        undo = original.undo
        if original.operation == "create":
            record.unlink()
            record = record.browse()
        elif "before" in undo:
            values = {}
            for name, before in undo["before"].items():
                field = record._fields[name]
                if field.type == "one2many":
                    added = record[name].filtered(lambda line: line.id not in before)
                    values[name] = [Command.delete(line.id) for line in added]
                else:
                    values[name] = [Command.set(before)] if field.type == "many2many" else before
            record.write(values)
        else:
            agent = self.env["erp.assistant.agent"]
            spec = agent._get_actions()[original.action_name]
            results = self.env[undo["result_model"]].browse(undo["result_ids"]).exists()
            getattr(agent, spec["undo"])(record, results.with_context(**NO_MAIL_CONTEXT))
        self.env.flush_all()
        return record, None

    @api.model
    def _snapshot(self, record, names):
        """The JSON values of ``names``: relations as IDs, the rest as ``write`` takes them."""
        snapshot = {}
        for name in names:
            field, value = record._fields[name], record[name]
            if field.type in ("one2many", "many2many"):
                value = sorted(value.ids)
            elif field.type == "many2one":
                value = value.id
            snapshot[name] = value
        return json.loads(json.dumps(snapshot, default=str))

    @api.model
    def _dry_run(self, change):
        """Write inside a savepoint and roll it back, so errors reach the model now.
        Returns preview rows only the written record can tell, such as its total.

        An action whose spec says ``dry_run: False`` calls something a rollback can't
        take back (a mail server, a payment provider), so it is only previewed."""
        if change.operation == "action" and not change.spec.get("dry_run", True):
            return []
        change = change._replace(target=change.target.with_context(erp_assistant_dry_run=True))
        self = self.with_context(erp_assistant_dry_run=True)
        callbacks = [(queue, list(queue._funcs), dict(queue.data))
                     for queue in (self.env.cr.precommit, self.env.cr.postcommit)]
        try:
            with self.env.cr.savepoint() as savepoint:
                record, _undo = self._apply(change)
                rows = self._result_rows(change, record)
                savepoint.close(rollback=True)
        finally:
            # What the rolled-back write scheduled for the commit must not run.
            for queue, funcs, data in callbacks:
                queue._funcs.clear()
                queue._funcs.extend(funcs)
                queue.data.clear()
                queue.data.update(data)
        return rows

    @api.model
    def _result_rows(self, change, record):
        return [] if change.operation in ("delete", "undo") else self._preview_totals(record)

    def _run_approved(self):
        """Write this change if it is still exactly what its card shows. Returns ``(result, undo)``."""
        this = self._in_user_locale().with_company(self.company_id)
        change = this._prepare(
            self.operation, self.model, self.record_id, self.values, self.action_name, self.undo_of_id
        )
        # The card's last rows come from the dry run, which needs the written record.
        rows = this._preview(change)
        if change.risk != self.risk or rows != self.preview[:len(rows)]:
            raise UserError(str(CHANGED_SINCE))
        name = change.target.display_name if change.target else ""
        record, undo = this._apply(change)
        dry_run = self.operation != "action" or change.spec.get("dry_run", True)
        if dry_run and rows + this._result_rows(change, record) != self.preview:
            raise UserError(str(CHANGED_SINCE))
        if self.undo_of_id:
            self.undo_of_id._mark_undone()
        if record:
            return self._result(record), undo
        return {"id": False, "display_name": clean_text(name or "", RESULT_TEXT_LIMIT), "url": ""}, undo

    # ------------------------------------------------------------------- undo

    def _undo_target(self):
        return self.env[self.model].browse((self.result or {}).get("id") if self.operation == "create" else self.record_id)

    def _check_undoable(self):
        """Raise unless this change was made, can be reversed, and nothing changed since."""
        self.ensure_one()
        if self.state != "done" or not self.undo:
            raise UserError(_("This change can't be undone."))
        self.env["erp.assistant.access"]._check(self.model, "draft" if self.risk == "draft" else "act")
        record = self._undo_target().exists()
        if not record:
            raise UserError(_("The record no longer exists, so there is nothing to undo."))
        if self.operation == "create":
            same = str(record.write_date) == self.undo["written"]
        elif "after" in self.undo:
            same = self._snapshot(record, list(self.undo["after"])) == self.undo["after"]
        else:
            same = "state" not in record._fields or record.state == self.undo["state"]
        if not same:
            raise UserError(_("%s was changed since, so undoing this could lose that work.", record.display_name))

    @api.model
    def undo_action(self, action_id):
        """Reverse one of the current user's changes, from its card. The click is the approval."""
        action = self._own(action_id)
        self.env["erp.assistant.connection"]._check_not_paused()
        change = self._prepare("undo", None, None, None, undo_of=action)
        with self.env.cr.savepoint():
            self._apply(change)
        action._mark_undone()
        if action.conversation_id:
            action.conversation_id._add_message("action", action_id=action.id, content=action._note())
        return action._card()

    def _mark_undone(self):
        self.with_context(erp_assistant_action=_DECIDING).write({"state": "undone"})

    @api.model
    def _own(self, action_id):
        action = self.browse(action_id).exists() if isinstance(action_id, int) else self.browse()
        if not action:
            raise UserError(_("This proposed change no longer exists."))
        action.check_access_rule("read")
        if action.user_id != self.env.user:
            raise AccessError(_("Only the person the change was proposed to can decide it."))
        return action

    # ---------------------------------------------------------------- preview

    @api.model
    def _preview(self, change):
        rows = []
        if change.target:
            # Odoo caches the name even when a field it shows (a move's ref) has changed.
            change.target.invalidate_recordset(["display_name"])
            rows.append({"label": _("Record"), "value": clean_line(change.target.display_name, PREVIEW_LIMIT)})
        if change.operation == "action":
            rows.append({"label": _("Action"), "value": change.spec["label"]})
            if change.spec.get("preview"):
                agent = self.env["erp.assistant.agent"]
                rows += [{"label": label, "value": clean_line(value, PREVIEW_LIMIT)}
                         for label, value in getattr(agent, change.spec["preview"])(change.target, **change.values)]
        elif change.operation == "undo":
            rows.append({"label": _("Undo"), "value": change.spec.summary})
        elif change.operation == "delete":
            rows += self._preview_totals(change.target)
        else:
            rows += self._preview_rows(change.target._name, change.values)
        return rows

    @api.model
    def _preview_rows(self, model, clean):
        info = self.env[model].fields_get(list(clean), ["string", "type", "relation", "selection"])
        rows = []
        # In the model's order: the stored values come back from the database in another one.
        for name in filter(clean.__contains__, self.env[model]._fields):
            attrs, value = info[name], clean[name]
            if attrs["type"] == "one2many":
                for index, (_command, _id, line) in enumerate(value or [], start=1):
                    parts = [f"{row['label']}: {row['value']}" for row in self._preview_rows(attrs["relation"], line)]
                    rows.append({
                        "label": f"{attrs['string']} {index}",
                        "value": clean_line(", ".join(parts), PREVIEW_LIMIT),
                    })
            else:
                rows.append({"label": attrs["string"], "value": self._preview_value(attrs, value)})
        return rows

    @api.model
    def _preview_value(self, attrs, value):
        ftype = attrs["type"]
        if ftype == "boolean":
            text = _("Yes") if value else _("No")
        elif value is False or value is None:
            text = ""
        elif ftype == "many2one":
            text = self.env[attrs["relation"]].browse(value).display_name
        elif ftype == "many2many":
            ids = value[0][2] if value else []
            text = ", ".join(self.env[attrs["relation"]].browse(ids).mapped("display_name"))
        elif ftype == "selection":
            text = dict(attrs.get("selection") or []).get(value, value)
        elif ftype == "html":
            text = html2plaintext(value)
        elif ftype == "datetime":
            # Stored in UTC: the user must approve the time on their own clock.
            text = f"{format_datetime(self.env, value)} ({self.env.user.tz or 'UTC'})"
        elif ftype in ("float", "monetary"):
            text = formatLang(self.env, value)
        else:
            text = str(value)
        return clean_line(text, PREVIEW_LIMIT) or _("(empty)")

    @api.model
    def _preview_totals(self, record):
        field = record._fields.get("amount_total")
        if not field or field.type != "monetary":
            return []
        if "amount_total" not in self.env["erp.assistant.access"]._safe_fields(record._name):
            return []
        currency = record[field.get_currency_field(record)]
        return [{
            "label": field._description_string(self.env),
            "value": clean_line(format_amount(self.env, record.amount_total, currency), PREVIEW_LIMIT),
        }]

    # ----------------------------------------------------------------- decide

    @api.model
    def decide_action(self, action_id, approved):
        """Approve (True) or cancel (False) one of the current user's pending changes.

        Deciding an action that is no longer pending returns it unchanged, so a
        second click never writes twice.
        """
        if not isinstance(approved, bool):
            raise UserError(_("The decision must be true or false."))
        action = self._own(action_id)
        if approved:
            self.env["erp.assistant.connection"]._check_not_paused()
        if action.state == "pending":
            if action.create_date < fields.Datetime.now() - EXPIRY:
                action._close("expired")
            else:
                action._close("done" if approved else "cancelled")
        return action._card()

    def _close(self, state):
        """Move a pending action to ``state``, run it when approved, and tell the chat."""
        self.ensure_one()
        decide = self.with_context(erp_assistant_action=_DECIDING)
        # Written and flushed first: a concurrent decision on the same row now
        # fails with a serialization error and is retried, finding it decided.
        decide.write({"state": state, "decided_at": fields.Datetime.now()})
        self.env.flush_all()
        if state == "done":
            try:
                with self.env.cr.savepoint():
                    result, undo = self._run_approved()
                decide.write({"result": result, "undo": undo or False})
            except UserError as e:  # includes AccessError and ValidationError
                decide.write({"state": "failed", "error": str(e)})
            except Exception:
                _logger.exception("ERP Assistant action %s failed", self.id)
                decide.write({"state": "failed", "error": _("The change failed with an internal error.")})
        self.conversation_id._add_message("action", action_id=self.id, content=self._note())

    @api.model
    def _result(self, record):
        record = record[:1]
        result = {
            "id": record.id,
            "display_name": clean_text(record.display_name or "", RESULT_TEXT_LIMIT),
            "url": f"/web#id={record.id}&model={record._name}&view_type=form",
        }
        if "state" in record._fields:
            result["state"] = record.state
        return result

    def _note(self):
        result = self.result or {}
        if self.state == "done" and self.operation == "delete":
            return f"[Approval] The user approved: {self.summary}. It was deleted."
        return NOTES[self.state].format(
            summary=self.summary,
            display_name=result.get("display_name", ""),
            url=result.get("url", ""),
            error=self.error or "",
        )

    def _card(self):
        """What the chat screen shows for this action."""
        return {
            "id": self.id,
            "state": self.state,
            "operation": self.operation,
            "risk": self.risk,
            "can_undo": self.state == "done" and bool(self.undo),
            "summary": self.summary,
            "approve_label": self.approve_label or _("Approve and execute"),
            "cancel_label": self.cancel_label or _("Cancel"),
            "preview": self.preview or [],
            "result": self.result or False,
            "error": self.error or False,
        }
