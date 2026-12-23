from odoo import models


class MailThread(models.AbstractModel):
    _inherit = "mail.thread"

    def _notify_thread_by_web_push(self, message, recipients_data, msg_vals=False, **kwargs):
        # A push leaves at once, unlike an email, so rolling back a dry run would not stop it.
        if self.env.context.get("erp_assistant_dry_run"):
            return None
        return super()._notify_thread_by_web_push(message, recipients_data, msg_vals=msg_vals, **kwargs)
