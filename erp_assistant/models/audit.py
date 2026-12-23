from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class ErpAssistantAction(models.Model):
    """What the audit log shows of a change. Everything here is read from the stored change."""

    _inherit = "erp.assistant.action"
    _rec_name = "summary"

    record_name = fields.Char(compute="_compute_audit")
    preview_html = fields.Html("Details", compute="_compute_audit", sanitize=False)
    has_record = fields.Boolean(compute="_compute_audit")

    @api.depends("operation", "preview", "result", "state")
    def _compute_audit(self):
        for action in self:
            rows = action.preview or []
            # A change to an existing record previews the record's name first.
            existing = rows[0]["value"] if rows and action.operation != "create" else False
            action.record_name = (action.result or {}).get("display_name") or existing
            action.has_record = bool(action._audit_record_id())
            action.preview_html = Markup('<table class="table table-sm mb-0"><tbody>%s</tbody></table>') % Markup().join(
                Markup('<tr><th class="w-25">%s</th><td>%s</td></tr>') % (row["label"], row["value"]) for row in rows
            ) if rows else False

    def _audit_record_id(self):
        if self.result:
            return self.result.get("id")
        return self.record_id

    def action_open_record(self):
        self.ensure_one()
        url = (self.result or {}).get("url") or ""
        # The result of an action can be another record than the one it ran on.
        model = url.partition("&model=")[2].partition("&")[0] or self.model
        record = self.env[model].browse(self._audit_record_id()).exists() if model in self.env else None
        if not record:
            raise UserError(_("This record no longer exists."))
        return {
            "type": "ir.actions.act_window",
            "res_model": model,
            "res_id": record.id,
            "views": [(False, "form")],
        }
