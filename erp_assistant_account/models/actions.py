from contextlib import contextmanager

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_amount, format_date


class ErpAssistantAgent(models.AbstractModel):
    """The accounting actions run_action offers."""

    _inherit = "erp.assistant.agent"

    @api.model
    def _get_actions(self):
        return {
            **super()._get_actions(),
            "account.post_invoice": {
                "model": "account.move",
                "label": _("Post"),
                "description": "Post a draft invoice, bill, credit note or journal entry. It gets its number.",
                "states": ["draft"],
                "method": "_action_account_post",
                "risk": "_risk_account_post",
                "preview": "_preview_account_post",
                "undo": "_undo_account_post",
            },
            "account.reset_to_draft": {
                "model": "account.move",
                "label": _("Reset to draft"),
                "description": "Set a posted or cancelled entry back to draft, to correct it. Unlinks its payments.",
                "states": ["posted", "cancel"],
                "method": "_action_account_reset",
                "risk": "commit",
                "preview": "_preview_account_reset",
            },
            "account.send_invoice": {
                "model": "account.move",
                "label": _("Send by email"),
                "description": "Email a posted customer invoice or credit note to the customer, with its PDF.",
                "states": ["posted"],
                "method": "_action_account_send",
                "risk": "external",
                "preview": "_preview_account_send",
                "dry_run": False,
            },
            "account.register_payment": {
                "model": "account.move",
                "label": _("Register payment"),
                "description": (
                    "Record that a posted invoice or bill was paid, in full or in part. It moves no money. Ask "
                    "which bank or cash journal received or sent it, unless there is only one."
                ),
                "states": ["posted"],
                "parameters": {
                    "journal_id": {"type": "integer", "description": "A bank or cash account.journal"},
                    "amount": {
                        "type": "number",
                        "description": "In the invoice's currency. Default: everything still due.",
                    },
                    "date": {"type": "string", "description": "Payment date, YYYY-MM-DD. Default today."},
                },
                "required": ["journal_id"],
                "method": "_action_account_pay",
                "risk": "external",
                "preview": "_preview_account_pay",
            },
            "account.create_credit_note": {
                "model": "account.move",
                "label": _("Create credit note"),
                "description": (
                    "Make a DRAFT credit note that reverses a posted invoice or bill in full. Posting it with "
                    "account.post_invoice settles the original."
                ),
                "states": ["posted"],
                "parameters": {"reason": {"type": "string", "description": "Shown on the credit note"}},
                "method": "_action_account_credit_note",
                "risk": "draft",
                "preview": "_preview_account_credit_note",
                "undo": "_undo_created_moves",
            },
            "account.cancel_draft": {
                "model": "account.move",
                "label": _("Cancel draft"),
                "description": "Cancel a draft invoice, bill or entry. It is kept, marked as cancelled.",
                "states": ["draft"],
                "method": "_action_account_cancel",
                "risk": "commit",
                "preview": "_preview_account_move",
                "undo": "_undo_account_cancel",
            },
        }

    # ------------------------------------------------------- shared helpers

    @contextmanager
    def _rolled_back(self):
        """Lets a preview read what a wizard would do and leave nothing behind."""
        with self.env.cr.savepoint() as savepoint:
            yield
            savepoint.close(rollback=True)

    @api.model
    def _expect_state(self, record, state):
        """Odoo's buttons may open a wizard instead of doing the job. That must not pass for done."""
        if record.state != state:
            raise UserError(_("Odoo needs more input for %s. Do this step in Odoo.", record.display_name))

    @api.model
    def _check_emails(self, partners):
        if not partners:
            raise UserError(_("There is nobody to send this email to."))
        missing = partners.filtered(lambda partner: not partner.email)
        if missing:
            raise UserError(_(
                "%s has no email address. Add one to the contact first.", ", ".join(missing.mapped("display_name"))
            ))

    @api.model
    def _email_rows(self, record, partners, subject, attachment_names):
        """Who gets the email, followers included, its subject and what is attached."""
        subtype = self.env.ref("mail.mt_comment")
        recipients = self.env["mail.followers"]._get_recipient_data(record, "comment", subtype.id, partners.ids)
        copies = self.env["res.partner"].browse([
            pid for pid, data in recipients[record.id].items()
            if data["active"] and data["notif"] == "email" and pid not in partners.ids
            and pid != self.env.user.partner_id.id
        ])
        rows = [(_("To"), ", ".join(partner.email_formatted or partner.display_name for partner in partners))]
        if copies:
            rows.append((_("Also to followers"), ", ".join(p.email_formatted or p.display_name for p in copies)))
        return rows + [
            (_("Subject"), subject),
            (_("Attached"), ", ".join(attachment_names) or _("Nothing")),
        ]

    @api.model
    def _compose_email(self, record, template, **context):
        """Odoo's email composer for ``record``, filled in from ``template``."""
        return self.env["mail.compose.message"].with_context(**{
            "default_model": record._name,
            "default_res_ids": record.ids,
            "default_template_id": template.id,
            "default_composition_mode": "comment",
            **context,
        }).create({})

    @api.model
    def _composer_rows(self, record, composer):
        return self._email_rows(record, composer.partner_ids, composer.subject, composer.attachment_ids.mapped("name"))

    @api.model
    def _undo_created_moves(self, _record, moves):
        if any(move.state != "draft" or move.write_date != move.create_date for move in moves):
            raise UserError(_("%s was changed since, so undoing this could lose that work.",
                              ", ".join(moves.mapped("display_name"))))
        moves.unlink()

    # ----------------------------------------------------------------- post

    @api.model
    def _preview_account_move(self, move):
        # The dry run adds the total.
        return [(_("Partner"), move.partner_id.display_name)] if move.partner_id else []

    @api.model
    def _account_post_warnings(self, move):
        """What posting ``move`` does that can't be taken back, one text each."""
        # Each of these fields belongs to a module that may not be installed.
        warnings = []
        journal = move.journal_id
        if journal.restrict_mode_hash_table:
            warnings.append(_("The journal %s is locked: a posted entry can never be changed.", journal.display_name))
        if "edi_format_ids" in journal._fields:
            sent_as = journal.edi_format_ids.filtered(
                lambda edi: edi._needs_web_services() and edi._get_move_applicability(move))
            if sent_as:
                warnings.append(_("Sends an e-invoice: %s", ", ".join(sent_as.mapped("name"))))
        if "email_template_id" in self.env["product.template"]._fields and move.move_type == "out_invoice":
            if move.invoice_line_ids.product_id.filtered("email_template_id"):
                warnings.append(_("Emails the customer about the products on it."))
        return warnings

    @api.model
    def _risk_account_post(self, move):
        # Posting such a bill answers its supplier over Peppol at once, so even a dry run would.
        if "peppol_can_send_response" in move._fields and move.peppol_can_send_response:
            raise UserError(_("Posting this bill tells the supplier over Peppol that it is approved. Post it in Odoo."))
        return "external" if self._account_post_warnings(move) else "commit"

    @api.model
    def _preview_account_post(self, move):
        rows = self._preview_account_move(move)
        if move.is_invoice(include_receipts=True):
            date = move.invoice_date or (move.is_sale_document(include_receipts=True) and fields.Date.context_today(self))
            rows.append((_("Date"), format_date(self.env, date) if date else _("Missing")))
        return rows + [(_("Can't be undone"), text) for text in self._account_post_warnings(move)]

    @api.model
    def _action_account_post(self, move):
        move.action_post()
        self._expect_state(move, "posted")

    @api.model
    def _undo_account_post(self, move, _results):
        if move.line_ids.matched_debit_ids or move.line_ids.matched_credit_ids:
            raise UserError(_("%s has payments or credit notes linked to it, so posting it can't be undone.", move.name))
        if move.is_move_sent:
            raise UserError(_("%s was already sent, so posting it can't be undone.", move.name))
        self._action_account_reset(move)

    # ------------------------------------------------------ reset and cancel

    @api.model
    def _preview_account_reset(self, move):
        rows = self._preview_account_move(move)
        paid = move.amount_total - move.amount_residual
        if move.state == "posted" and move.is_invoice(include_receipts=True) and not move.currency_id.is_zero(paid):
            rows.append((_("Payments unlinked"), format_amount(self.env, paid, move.currency_id)))
        return rows

    @api.model
    def _action_account_reset(self, move):
        move.button_draft()
        self._expect_state(move, "draft")

    @api.model
    def _action_account_cancel(self, move):
        move.button_cancel()
        self._expect_state(move, "cancel")

    @api.model
    def _undo_account_cancel(self, move, _results):
        self._action_account_reset(move)

    # ----------------------------------------------------------------- send

    @api.model
    def _invoice_send_wizard(self, move):
        action = move.action_send_and_print()
        Wizard = self.env["account.move.send"].with_context(**action["context"])
        # Email only: no download, letter or e-invoice network the user didn't ask for. The
        # e-invoice file stays as the company set it, since it belongs with the PDF.
        options = Wizard._get_wizard_vals_restrict_to({"checkbox_send_mail": True})
        options.pop("checkbox_ubl_cii_xml", None)
        wizard = Wizard.create(options)
        # Odoo skips an invoice whose own partner has no email, without an error.
        self._check_emails(move.partner_id | wizard.mail_partner_ids)
        return wizard

    @api.model
    def _preview_account_send(self, move):
        with self._rolled_back():
            wizard = self._invoice_send_wizard(move)
            names = [attachment["name"] for attachment in wizard.mail_attachments_widget or []]
            rows = self._email_rows(move, wizard.mail_partner_ids, wizard.mail_subject, names)
        return [*rows, (_("Amount"), format_amount(self.env, move.amount_total, move.currency_id))]

    @api.model
    def _action_account_send(self, move):
        self._invoice_send_wizard(move).action_send_and_print()

    # ------------------------------------------------------------------ pay

    @api.model
    def _payment_wizard(self, move, journal_id, amount=None, date=None):
        access = self.env["erp.assistant.access"]
        values = {
            "journal_id": access._existing_ids(_("Journal"), "account.journal", [journal_id]).id,
            "currency_id": move.currency_id.id,
        }
        if date is not None:
            values["payment_date"] = access._clean_value_date(_("Date"), {}, date, False)
        if amount is not None:
            values["amount"] = access._clean_value_float(_("Amount"), {}, amount, False)
            if move.currency_id.compare_amounts(amount, 0) <= 0:
                raise UserError(_("The amount must be more than zero."))
            if move.currency_id.compare_amounts(amount, move.amount_residual) > 0:
                raise UserError(_("Only %s is still due.",
                                  format_amount(self.env, move.amount_residual, move.currency_id)))
        wizard = move.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=move.ids).create(values)
        journal = wizard.journal_id
        if journal not in wizard.available_journal_ids:
            usable = ", ".join(f"{j.display_name} (ID {j.id})" for j in wizard.available_journal_ids)
            raise UserError(_(
                "%(journal)s can't take this payment. Use one of: %(usable)s", journal=journal.display_name, usable=usable))
        # Any other method may charge a saved card or issue a check, already in the dry run.
        manual = journal._get_available_payment_method_lines(wizard.payment_type).filtered(
            lambda line: line.code == "manual")
        if not manual:
            raise UserError(_("%s has no manual payment method. Register this payment in Odoo.", journal.display_name))
        wizard.payment_method_line_id = manual[0]
        return wizard

    @api.model
    def _preview_account_pay(self, move, **params):
        with self._rolled_back():
            wizard = self._payment_wizard(move, **params)
            kinds = dict(wizard._fields["payment_type"]._description_selection(self.env))
            discount = wizard.payment_difference_handling == "reconcile"
            return [
                (_("Partner"), move.partner_id.display_name),
                (_("Payment"), kinds[wizard.payment_type]),
                (_("Amount"), format_amount(self.env, wizard.amount, wizard.currency_id)),
                (_("Early payment discount") if discount else _("Still due after"),
                 format_amount(self.env, wizard.payment_difference, wizard.currency_id)),
                (_("Journal"), wizard.journal_id.display_name),
                (_("Date"), format_date(self.env, wizard.payment_date)),
            ]

    @api.model
    def _action_account_pay(self, move, **params):
        return self._payment_wizard(move, **params)._create_payments()

    # ---------------------------------------------------------- credit note

    @api.model
    def _preview_account_credit_note(self, move, reason=None):
        rows = self._preview_account_move(move)
        return [*rows, (_("Reason"), reason)] if reason else rows

    @api.model
    def _action_account_credit_note(self, move, reason=None):
        if move.move_type not in ("out_invoice", "in_invoice"):
            raise UserError(_("Only invoices and bills can get a credit note."))
        wizard = move.env["account.move.reversal"].with_context(
            active_model="account.move", active_ids=move.ids,
        ).create({"reason": reason or False, "journal_id": move.journal_id.id})
        wizard.refund_moves()
        return wizard.new_move_ids
