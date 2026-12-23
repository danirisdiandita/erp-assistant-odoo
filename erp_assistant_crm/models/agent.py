from odoo import _, api, models
from odoo.exceptions import UserError
from odoo.tools import format_amount

# What winning, losing or moving a lead changes. Odoo sets the probabilities and the
# closing date along with the stage.
OUTCOME_FIELDS = ["active", "stage_id", "probability", "automated_probability", "lost_reason_id", "date_closed"]


class ErpAssistantAgent(models.AbstractModel):
    _inherit = "erp.assistant.agent"

    @api.model
    def _get_actions(self):
        return {
            **super()._get_actions(),
            "crm.mark_won": {
                "model": "crm.lead",
                "label": _("Mark as won"),
                "description": "Mark an opportunity as won.",
                "method": "_action_crm_mark_won",
                "risk": "commit",
                "preview": "_preview_crm_mark_won",
                "restores": OUTCOME_FIELDS,
            },
            "crm.mark_lost": {
                "model": "crm.lead",
                "label": _("Mark as lost"),
                "description": (
                    "Mark a lead or opportunity as lost, which archives it. Ask the user for the reason if you "
                    "don't know it, and find its ID in crm.lost.reason."
                ),
                "parameters": {"lost_reason_id": {"type": "integer"}},
                "required": ["lost_reason_id"],
                "method": "_action_crm_mark_lost",
                "risk": "commit",
                "preview": "_preview_crm_mark_lost",
                "restores": OUTCOME_FIELDS,
            },
            "crm.move_stage": {
                "model": "crm.lead",
                "label": _("Move to another stage"),
                "description": "Move an opportunity to another pipeline stage (crm.stage).",
                "parameters": {"stage_id": {"type": "integer"}},
                "required": ["stage_id"],
                "method": "_action_crm_move_stage",
                "risk": "commit",
                "preview": "_preview_crm_move_stage",
                "restores": OUTCOME_FIELDS,
            },
            "crm.convert_lead": {
                "model": "crm.lead",
                "label": _("Convert to an opportunity"),
                "description": (
                    "Convert a lead (type lead) to an opportunity. Give partner_id to link an existing customer, "
                    "or create_customer to make one from the lead's contact details; look for an existing "
                    "customer first. With neither, the lead keeps the customer it has."
                ),
                "parameters": {"partner_id": {"type": "integer"}, "create_customer": {"type": "boolean"}},
                "method": "_action_crm_convert_lead",
                "risk": "commit",
                "preview": "_preview_crm_convert_lead",
            },
        }

    @api.model
    def _crm_rows(self, lead):
        customer = lead.partner_id.display_name or lead.partner_name or lead.contact_name
        rows = [(_("Customer"), customer)] if customer else []
        if lead.expected_revenue:
            amount = format_amount(self.env, lead.expected_revenue, lead.company_currency)
            rows.append((_("Expected revenue"), amount))
        return rows

    @api.model
    def _crm_check_open(self, lead):
        if not lead.active:
            raise UserError("It is archived or already lost. Restore it in Odoo first.")
        if lead.stage_id.is_won and lead.probability == 100:
            raise UserError("It is already won.")

    @api.model
    def _crm_check_opportunity(self, lead):
        self._crm_check_open(lead)
        if lead.type == "lead":
            raise UserError("It is still a lead. Convert it to an opportunity first with crm.convert_lead.")

    @api.model
    def _action_crm_mark_won(self, lead):
        self._crm_check_opportunity(lead)
        lead.action_set_won()

    @api.model
    def _preview_crm_mark_won(self, lead):
        return [*self._crm_rows(lead), (_("Current stage"), lead.stage_id.name or "")]

    @api.model
    def _crm_lost_reason(self, lost_reason_id):
        return self.env["erp.assistant.access"]._existing_ids("lost_reason_id", "crm.lost.reason", [lost_reason_id])

    @api.model
    def _action_crm_mark_lost(self, lead, lost_reason_id):
        self._crm_check_open(lead)
        lead.action_set_lost(lost_reason_id=self._crm_lost_reason(lost_reason_id).id)

    @api.model
    def _preview_crm_mark_lost(self, lead, lost_reason_id):
        return [*self._crm_rows(lead), (_("Lost reason"), self._crm_lost_reason(lost_reason_id).name)]

    @api.model
    def _crm_stage(self, lead, stage_id):
        stage = self.env["erp.assistant.access"]._existing_ids("stage_id", "crm.stage", [stage_id])
        if stage.team_ids and lead.team_id not in stage.team_ids:
            raise UserError(f"The stage {stage.name} belongs to another sales team.")
        if stage == lead.stage_id:
            raise UserError(f"It is already in the stage {stage.name}.")
        return stage

    @api.model
    def _action_crm_move_stage(self, lead, stage_id):
        if not lead.active:
            raise UserError("It is archived or lost. Restore it in Odoo first.")
        if lead.type == "lead":
            raise UserError("It is still a lead. Convert it to an opportunity first with crm.convert_lead.")
        lead.stage_id = self._crm_stage(lead, stage_id)

    @api.model
    def _preview_crm_move_stage(self, lead, stage_id):
        stage = self._crm_stage(lead, stage_id)
        return [
            *self._crm_rows(lead),
            (_("From stage"), lead.stage_id.name or ""),
            (_("To stage"), _("%s (marks it as won)", stage.name) if stage.is_won else stage.name),
        ]

    @api.model
    def _action_crm_convert_lead(self, lead, partner_id=None, create_customer=False):
        self._crm_check_open(lead)
        if lead.type != "lead":
            raise UserError("It is already an opportunity.")
        lead._handle_partner_assignment(
            force_partner_id=self._crm_customer(lead, partner_id, create_customer).id,
            create_missing=create_customer,
        )
        lead.convert_opportunity(lead.partner_id)

    @api.model
    def _crm_customer(self, lead, partner_id, create_customer):
        """The existing customer the opportunity gets, if any."""
        if create_customer and (partner_id or lead.partner_id):
            raise UserError("create_customer is only for a lead without a customer, and without partner_id.")
        if partner_id:
            return self.env["erp.assistant.access"]._existing_ids("partner_id", "res.partner", [partner_id])
        return lead.partner_id

    @api.model
    def _preview_crm_convert_lead(self, lead, partner_id=None, create_customer=False):
        customer = self._crm_customer(lead, partner_id, create_customer)
        if create_customer:
            names = [lead.partner_name, lead.contact_name] if lead.partner_name or lead.contact_name else [lead.name]
            value = _("New: %s", ", ".join(filter(None, [*names, lead.email_from, lead.phone])))
        else:
            value = customer.display_name or _("(none)")
        return [(_("Customer"), value)]
