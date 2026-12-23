from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.mail.tests.common import MockEmail

from odoo.addons.erp_assistant.tests.common import ActionCase


@tagged("post_install", "-at_install")
class TestCalendar(ActionCase, MockEmail, TransactionCase):
    """Meetings go through the generic tools; Odoo emails the attendees by itself."""

    def setUp(self):
        super().setUp()
        if "calendar.event" not in self.env:
            self.skipTest("Calendar is not installed")
        self.user = new_test_user(
            self.env, login="cal_user", groups="base.group_user", email="cal@example.com", tz="Asia/Jakarta")
        self.guest = self.env["res.partner"].create({"name": "Guest", "email": "guest@example.com"})
        self.start = (fields.Datetime.now() + timedelta(days=7)).replace(hour=7, minute=0, second=0)
        self.act_as(self.user, calendar="act")

    def test_book_move_and_undo_a_meeting(self):
        with self.mock_mail_gateway():
            action = self.propose("create_record", model="calendar.event", values={
                "name": "Demo", "start": str(self.start), "stop": str(self.start + timedelta(hours=1)),
                "partner_ids": [self.user.partner_id.id, self.guest.id],
            })
        self.assertFalse(self.env["mail.mail"].search([("recipient_ids", "in", self.guest.ids)]))
        self.assertEqual(action.risk, "external")
        rows = dict(self.rows(action))
        self.assertEqual(rows["Emails attendees"], '"Guest" <guest@example.com>')
        self.assertIn("2:00:00", rows["Start"])
        self.assertIn("(Asia/Jakarta)", rows["Start"])
        with self.mock_mail_gateway():
            card = self.approve(action)
        self.assertEqual(self._new_mails.recipient_ids, self.guest)
        event = self.env["calendar.event"].browse(card["result"]["id"])
        self.assertEqual((event.attendee_ids.partner_id, event.user_id),
                         (self.user.partner_id | self.guest, self.user))

        moved = self.start + timedelta(days=1)
        move = self.propose("update_record", model="calendar.event", record_id=event.id, values={
            "start": str(moved), "stop": str(moved + timedelta(hours=1))})
        self.assertIn("Emails attendees", dict(self.rows(move)))
        with self.mock_mail_gateway():
            self.approve(move)
        self.assertEqual((event.start, self._new_mails.recipient_ids), (moved, self.guest))
        with self.mock_mail_gateway():
            move.undo_action(move.id)
        self.assertEqual((event.start, event.stop), (self.start, self.start + timedelta(hours=1)))

    def test_only_added_attendees_are_announced(self):
        event = self.env["calendar.event"].with_user(self.user).create({
            "name": "Demo", "start": self.start, "stop": self.start + timedelta(hours=1),
            "partner_ids": [self.user.partner_id.id, self.guest.id]})
        rename = self.propose("update_record", model="calendar.event", record_id=event.id, values={"name": "Talk"})
        self.assertNotIn("Emails attendees", dict(self.rows(rename)))
        rename.decide_action(rename.id, False)
        other = self.env["res.partner"].create({"name": "Other", "email": "other@example.com"})
        add = self.propose("update_record", model="calendar.event", record_id=event.id, values={
            "partner_ids": [self.user.partner_id.id, self.guest.id, other.id]})
        self.assertEqual(dict(self.rows(add))["Emails attendees"], '"Other" <other@example.com>')
        with self.mock_mail_gateway():
            self.approve(add)
        self.assertEqual(self._new_mails.recipient_ids, other)

    def test_the_model_is_told_the_users_timezone(self):
        self.assertEqual(self.call("get_context")["timezone"], "Asia/Jakarta")
