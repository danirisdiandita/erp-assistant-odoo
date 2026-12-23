from odoo import models

TO_APPROVE_NOTE = " It is not confirmed yet: the order now waits for a purchase manager's approval."


class ErpAssistantAction(models.Model):
    _inherit = "erp.assistant.action"

    def _note(self):
        note = super()._note()
        waits = self.action_name == "purchase.confirm_order" and (self.result or {}).get("state") == "to approve"
        return note + TO_APPROVE_NOTE if waits and self.state == "done" else note
