from odoo import _, api, fields, models


class ErpAssistantAction(models.Model):
    _inherit = "erp.assistant.action"

    @api.model
    def _prepare(self, operation, *args, **kwargs):
        change = super()._prepare(operation, *args, **kwargs)
        return change._replace(risk="external") if self._emailed_attendees(change) else change

    @api.model
    def _preview(self, change):
        rows = super()._preview(change)
        attendees = self._emailed_attendees(change)
        if attendees:
            rows.append({"label": _("Emails attendees"), "value": ", ".join(attendees.mapped("email_formatted"))})
        return rows

    @api.model
    def _emailed_attendees(self, change):
        """The attendees Odoo emails by itself when this change books or moves a meeting."""
        nobody = self.env["res.partner"]
        if change.target._name != "calendar.event" or change.operation not in ("create", "update"):
            return nobody
        start = change.values.get("start") or change.target.start
        if not start or fields.Datetime.to_datetime(start) < fields.Datetime.now():
            return nobody
        current = attendees = change.target.partner_ids
        if "partner_ids" in change.values:
            attendees = nobody.browse(change.values["partner_ids"][0][2])
        emailed = attendees if "start" in change.values else attendees - current
        return (emailed - self.env.user.partner_id).filtered("email")
