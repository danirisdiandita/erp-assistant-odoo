from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .access import clean_text

MAX_STEPS = 20
TEXT_LIMIT = 200
# A step shows the state of the last change proposed for it.
STEP_STATES = {
    "pending": "waiting",
    "done": "done",
    "failed": "failed",
    "cancelled": "cancelled",
    "expired": "todo",
    "undone": "undone",
}


class ErpAssistantPlan(models.Model):
    """The steps the assistant announced for a job. Progress isn't stored: it is read
    from the changes that carry out each step, so the two can't disagree."""

    _name = "erp.assistant.plan"
    _description = "ERP Assistant Plan"

    conversation_id = fields.Many2one(
        "erp.assistant.conversation", required=True, readonly=True, index=True, ondelete="cascade"
    )
    title = fields.Char(required=True, readonly=True)
    steps = fields.Json(required=True, readonly=True, help="Step titles, in order.")
    action_ids = fields.One2many("erp.assistant.action", "plan_id")

    @api.model
    def _make(self, conversation_id, title, steps):
        conversation = self.env["erp.assistant.conversation"].browse(conversation_id).exists()
        if not conversation or conversation.user_id != self.env.user:
            raise UserError("A plan can only be made in the user's own chat.")
        if not isinstance(steps, list) or not 2 <= len(steps) <= MAX_STEPS:
            raise UserError(f"steps must be a list of 2 to {MAX_STEPS} short texts.")
        texts = [" ".join(clean_text(s, TEXT_LIMIT).split()) if isinstance(s, str) else "" for s in [title, *steps]]
        if not all(texts):
            raise UserError("The title and every step must be a short text.")
        return self.create({"conversation_id": conversation.id, "title": texts[0], "steps": texts[1:]})

    def _check_step(self, step):
        if not self:
            raise UserError("There is no plan in this chat. Call propose_plan first, or leave out plan_step.")
        if isinstance(step, bool) or not isinstance(step, int) or not 1 <= step <= len(self.steps):
            raise UserError(f"plan_step must be 1 to {len(self.steps)}.")
        done = self.action_ids.filtered(lambda a: a.plan_step == step and a.state == "done")
        if done:
            raise UserError(_("Step %s of the plan is already done.", step))

    def _card(self):
        self.ensure_one()
        last = {action.plan_step: action for action in self.action_ids.sorted("id")}
        return {
            "id": self.id,
            "title": self.title,
            "steps": [
                {
                    "title": title,
                    "state": STEP_STATES[last[index].state] if index in last else "todo",
                    "url": (last[index].result or {}).get("url") or False if index in last else False,
                }
                for index, title in enumerate(self.steps, start=1)
            ],
        }
