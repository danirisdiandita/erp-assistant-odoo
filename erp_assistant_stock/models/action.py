from odoo import api, models


class ErpAssistantAction(models.Model):
    _inherit = "erp.assistant.action"

    @api.model
    def _dry_run(self, change):
        # Odoo texts the customer while validating a delivery; a rollback can't take that back.
        return super()._dry_run(change._replace(target=change.target.with_context(skip_sms=True)))
