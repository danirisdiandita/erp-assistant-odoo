import textwrap

from odoo import _, api, models
from odoo.exceptions import UserError
from odoo.tools import format_date, html2plaintext, plaintext2html

from odoo.addons.erp_assistant.models.access import MAX_TEXT_IN, clean_text
from odoo.addons.erp_assistant.models.action import PREVIEW_LIMIT

ACTIVITIES_LIMIT = 50
NOTE_LIMIT = 300


class ErpAssistantAgent(models.AbstractModel):
    _inherit = "erp.assistant.agent"

    @api.model
    def _get_actions(self):
        return {
            **super()._get_actions(),
            "mail.post_note": {
                "mixin": "mail.thread",
                "label": _("Post an internal note"),
                "description": "Post an internal note on the record. Customers never see it. Plain text.",
                "parameters": {"body": {"type": "string"}},
                "required": ["body"],
                "method": "_action_mail_post_note",
                "risk": "commit",
                "preview": "_preview_mail_post_note",
            },
            "mail.send_email": {
                "mixin": "mail.thread",
                "label": _("Send an email"),
                "description": (
                    "Email the record's customer or vendor; on a contact, that contact. The text is sent exactly "
                    "as written, in plain text, without a signature or attachment, so write the whole email. To "
                    "send a document itself, use its own action when there is one."
                ),
                "parameters": {"subject": {"type": "string"}, "body": {"type": "string"}},
                "required": ["subject", "body"],
                "method": "_action_mail_send_email",
                "risk": "external",
                "preview": "_preview_mail_send_email",
                "dry_run": False,
            },
            "mail.schedule_activity": {
                "mixin": "mail.activity.mixin",
                "label": _("Schedule an activity"),
                "description": "Plan a to-do, call, meeting or other follow-up on the record.",
                "parameters": {
                    "activity_type": {"type": "string", "description": "e.g. To-Do, Call, Email. Default To-Do"},
                    "date_deadline": {"type": "string", "description": "YYYY-MM-DD"},
                    "summary": {"type": "string"},
                    "note": {"type": "string", "description": "Plain text"},
                    "assignee": {"type": "string", "description": "A user's name or login. Default: the current user"},
                },
                "required": ["date_deadline", "summary"],
                "method": "_action_mail_schedule_activity",
                "risk": "commit",
                "preview": "_preview_mail_schedule_activity",
            },
            "mail.complete_activity": {
                "mixin": "mail.activity.mixin",
                "label": _("Mark an activity as done"),
                "description": "Mark one activity of the record as done. Get its ID from list_activities.",
                "parameters": {"activity_id": {"type": "integer"}, "feedback": {"type": "string"}},
                "required": ["activity_id"],
                "method": "_action_mail_complete_activity",
                "risk": "commit",
                "preview": "_preview_mail_complete_activity",
            },
        }

    @api.model
    def _get_tools(self):
        return super()._get_tools() + [
            {
                "name": "list_activities",
                "description": (
                    "List open activities (to-dos, calls, follow-ups), earliest deadline first: those of one "
                    "record, or without model and record_id those assigned to the current user."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"model": {"type": "string"}, "record_id": {"type": "integer"}},
                    "additionalProperties": False,
                },
                "method": "_tool_list_activities",
                "access": (None, "read"),
            },
        ]

    @api.model
    def _tool_list_activities(self, model=None, record_id=None):
        access = self.env["erp.assistant.access"]
        if (model is None) != (record_id is None):
            raise UserError("Give both model and record_id, or neither.")
        if model is None:
            allowed = list(access._allowed_models())
            domain = [("user_id", "=", self.env.uid), ("res_model", "in", allowed)]
        else:
            access._check(model, "read")
            record = access._existing_ids("record_id", model, [record_id])
            domain = [("res_model", "=", model), ("res_id", "=", record.id)]
        activities = self.env["mail.activity"].search(domain, limit=ACTIVITIES_LIMIT, order="date_deadline, id")
        return {"activities": [
            {
                "activity_id": activity.id,
                "type": clean_text(activity.activity_type_id.name or ""),
                "summary": clean_text(activity.summary or "", NOTE_LIMIT),
                "note": clean_text(html2plaintext(activity.note or ""), NOTE_LIMIT),
                "date_deadline": activity.date_deadline,
                "assignee": clean_text(activity.user_id.name or ""),
                "model": activity.res_model,
                "record_id": activity.res_id,
                "record": clean_text(activity.res_name or "", NOTE_LIMIT),
                "url": f"/web#id={activity.res_id}&model={activity.res_model}&view_type=form",
            }
            for activity in activities
        ]}

    # ------------------------------------------------------------------- text

    # The approval card and the message are both made from the output of these, so
    # what is sent is what was approved.

    @api.model
    def _mail_line(self, name, text):
        text = " ".join(text.split())
        if not text or len(text) > PREVIEW_LIMIT:
            raise UserError(f"{name} must be 1 to {PREVIEW_LIMIT} characters.")
        return text

    @api.model
    def _mail_body(self, name, text):
        if len(text) > MAX_TEXT_IN:
            raise UserError(f"{name} may have at most {MAX_TEXT_IN} characters.")
        text = "\n".join(" ".join(line.split()) for line in text.splitlines()).strip()
        if not text:
            raise UserError(f"{name} must not be empty.")
        return text

    @api.model
    def _mail_text_rows(self, label, text):
        """The whole text as preview rows, which hold one short line each."""
        lines = [part for line in text.splitlines() for part in textwrap.wrap(line, PREVIEW_LIMIT) or [""]]
        return [(label if index == 0 else "", line) for index, line in enumerate(lines)]

    # --------------------------------------------------------------- messages

    @api.model
    def _action_mail_post_note(self, record, body):
        record.message_post(
            body=plaintext2html(self._mail_body("body", body)), message_type="comment", subtype_xmlid="mail.mt_note",
        )

    @api.model
    def _preview_mail_post_note(self, record, body):
        return self._mail_text_rows(_("Note"), self._mail_body("body", body))

    @api.model
    def _mail_recipients(self, record):
        # Sending has no dry run, so check now what it would only find out after the approval.
        record.check_access_rights(record._mail_post_access)
        record.check_access_rule(record._mail_post_access)
        partners = record._mail_get_partners()[record.id]
        if not partners:
            raise UserError("This record has no customer to email. Link one first.")
        without = partners.filtered(lambda partner: not partner.email)
        if without:
            raise UserError(f"No email address for {', '.join(without.mapped('display_name'))}. Add it first.")
        return partners

    @api.model
    def _action_mail_send_email(self, record, subject, body):
        partners = self._mail_recipients(record)
        # The sender follows the record, as when sending from Odoo, to be told of replies.
        record.with_context(mail_create_nosubscribe=False).message_post(
            body=plaintext2html(self._mail_body("body", body)),
            subject=self._mail_line("subject", subject),
            partner_ids=partners.ids,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
            email_add_signature=False,
            notify_author=self.env.user.partner_id in partners,
        )

    @api.model
    def _preview_mail_send_email(self, record, subject, body):
        partners = self._mail_recipients(record)
        rows = [(_("To"), partner.email_formatted) for partner in partners]
        subtype = self.env["ir.model.data"]._xmlid_to_res_id("mail.mt_comment")
        followers = self.env["mail.followers"]._get_recipient_data(record, "comment", subtype)[record.id]
        others = self.env["res.partner"].browse(
            pid for pid, data in followers.items() if data["active"]
        ) - partners - self.env.user.partner_id
        # Odoo sends a public message to the record's followers as well.
        rows += [(_("Also to follower"), name) for name in others.mapped("email_formatted")]
        return [
            *rows,
            (_("Subject"), self._mail_line("subject", subject)),
            *self._mail_text_rows(_("Message"), self._mail_body("body", body)),
        ]

    # -------------------------------------------------------------- activities

    @api.model
    def _mail_find(self, label, records, name, keys=("name",)):
        """The one record called ``name``: an exact match, else the only partial one."""
        name = name.strip().lower()
        found = records.filtered(lambda r: any(name == r[key].lower() for key in keys))
        found = found or records.filtered(lambda r: name in r.name.lower())
        if len(found) != 1:
            names = ", ".join(sorted((found or records).mapped("name"))[:20])
            raise UserError(f"{label} must be one of: {names}")
        return found

    @api.model
    def _mail_activity_values(self, record, date_deadline, summary, activity_type=None, note=None, assignee=None):
        if activity_type:
            types = self.env["mail.activity.type"].search([("res_model", "in", (False, record._name))])
            kind = self._mail_find("activity_type", types, activity_type)
        else:
            kind = record._default_activity_type()
        user = self.env.user
        if assignee:
            users = self.env["res.users"].search([("share", "=", False)])
            user = self._mail_find("assignee", users, assignee, keys=("name", "login"))
        deadline = self.env["erp.assistant.access"]._clean_value_date("date_deadline", {}, date_deadline, False)
        if not deadline:
            raise UserError("date_deadline must be a date as YYYY-MM-DD.")
        return {
            "activity_type_id": kind.id,
            "date_deadline": deadline,
            "summary": self._mail_line("summary", summary),
            "note": plaintext2html(self._mail_body("note", note)) if note else "",
            "user_id": user.id,
        }

    @api.model
    def _action_mail_schedule_activity(self, record, **params):
        record.activity_schedule(automated=False, **self._mail_activity_values(record, **params))

    @api.model
    def _preview_mail_schedule_activity(self, record, **params):
        values = self._mail_activity_values(record, **params)
        kind = self.env["mail.activity.type"].browse(values["activity_type_id"])
        note = params.get("note")
        # Without a note Odoo fills in the type's own.
        note = self._mail_body("note", note) if note else html2plaintext(kind.default_note or "")
        return [
            (_("Type"), kind.name),
            (_("Due"), format_date(self.env, values["date_deadline"])),
            (_("Assigned to"), self.env["res.users"].browse(values["user_id"]).name),
            (_("Summary"), values["summary"]),
            *self._mail_text_rows(_("Note"), note),
        ]

    @api.model
    def _mail_activity(self, record, activity_id):
        activity = record.activity_ids.filtered(lambda a: a.id == activity_id)
        if not activity:
            raise UserError(f"The record has no open activity with ID {activity_id}. Call list_activities.")
        return activity

    @api.model
    def _action_mail_complete_activity(self, record, activity_id, feedback=None):
        self._mail_activity(record, activity_id).action_feedback(
            feedback=self._mail_body("feedback", feedback) if feedback else False
        )

    @api.model
    def _preview_mail_complete_activity(self, record, activity_id, feedback=None):
        activity = self._mail_activity(record, activity_id)
        rows = [
            (_("Activity"), " - ".join(filter(None, [activity.activity_type_id.name, activity.summary]))),
            (_("Due"), format_date(self.env, activity.date_deadline)),
            (_("Assigned to"), activity.user_id.name),
        ]
        if activity.chaining_type == "trigger":
            rows.append((_("Next activity"), activity.activity_type_id.triggered_next_type_id.name))
        return rows + self._mail_text_rows(_("Feedback"), self._mail_body("feedback", feedback) if feedback else "")
