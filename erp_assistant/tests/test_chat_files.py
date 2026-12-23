import base64
import io
import zipfile

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.erp_assistant.models.message import MAX_FILE_BYTES, MAX_FILE_TEXT, MAX_FILES
from odoo.addons.erp_assistant.providers.anthropic_provider import to_anthropic_messages
from odoo.addons.erp_assistant.providers.openai_provider import to_openai_messages

from .common import fake_provider, text_turn

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PDF = b"%PDF-1.4\n1 0 obj << >> endobj\ntrailer << >>\n%%EOF\n"
CSV = b"product,price\nDesk,150\n"


def zip_bytes():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("prices.csv", CSV)
    return buffer.getvalue()


@tagged("post_install", "-at_install")
class TestChatFiles(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, login="files_user", groups="base.group_user")
        cls.other = new_test_user(cls.env, login="files_other", groups="base.group_user")
        cls.Conversation = cls.env["erp.assistant.conversation"].with_user(cls.user)

    def send(self, text, files, conversation_id=False):
        with fake_provider(self.env, [text_turn("Got it.")]) as provider:
            result = self.Conversation.send_chat_message(conversation_id, text, files)
        return result, provider.calls[0]

    def test_files_reach_the_model_by_kind(self):
        result, history = self.send("Read these", [("receipt.png", PNG), ("bill.pdf", PDF), ("prices.csv", CSV)])
        files = history[-1]["files"]
        self.assertEqual(history[-1]["content"], "Read these")
        self.assertEqual([(f["name"], f["kind"]) for f in files],
                         [("receipt.png", "image"), ("bill.pdf", "pdf"), ("prices.csv", "text")])
        self.assertEqual(base64.b64decode(files[0]["data"]), PNG)
        self.assertEqual(files[0]["mimetype"], "image/png")
        self.assertEqual(files[2]["text"], CSV.decode())
        shown = result["messages"][0]["files"]
        self.assertEqual([f["name"] for f in shown], ["receipt.png", "bill.pdf", "prices.csv"])

    def test_files_are_replayed_on_later_turns(self):
        first, _history = self.send("What is this?", [("receipt.png", PNG)])
        _result, history = self.send("And the total?", [], first["session"]["id"])
        self.assertEqual([len(m.get("files", [])) for m in history if m["role"] == "user"], [1, 0])

    def test_a_file_alone_is_a_message_named_after_it(self):
        result, history = self.send("  ", [("prices.csv", CSV)])
        self.assertEqual(result["session"]["name"], "prices.csv")
        self.assertEqual(history[-1]["content"], "")
        self.assertEqual(result["messages"][0]["content"], "")

    def test_long_text_files_are_cut(self):
        _result, history = self.send("Summarize", [("log.txt", b"x" * (MAX_FILE_TEXT + 10))])
        text = history[-1]["files"][0]["text"]
        self.assertTrue(text.startswith("x" * MAX_FILE_TEXT))
        self.assertIn("too long", text)

    def test_unreadable_files_are_refused_and_nothing_is_stored(self):
        refused = [
            [("archive.zip", zip_bytes())],
            [("binary.csv", b"\x00\x01\x02\xff")],
            [("empty.txt", b"")],
            [("big.png", PNG + b"\x00" * MAX_FILE_BYTES)],
            [("note.txt", b"hi")] * (MAX_FILES + 1),
        ]
        for files in refused:
            with self.subTest(name=files[0][0]), self.assertRaises(UserError):
                self.send("Read this", files)
        self.assertFalse(self.Conversation.search([("user_id", "=", self.user.id)]))
        self.assertFalse(self.env["ir.attachment"].search(
            [("res_model", "=", "erp.assistant.conversation"), ("create_uid", "=", self.user.id)]
        ))

    def test_other_users_cannot_open_the_files(self):
        result, _history = self.send("Read this", [("receipt.png", PNG)])
        attachment = self.env["ir.attachment"].browse(result["messages"][0]["files"][0]["id"])
        self.assertEqual(attachment.with_user(self.user).raw, PNG)
        with self.assertRaises(AccessError):
            attachment.with_user(self.other).read(["raw"])

    def test_deleting_the_chat_deletes_its_files(self):
        result, _history = self.send("Read this", [("receipt.png", PNG)])
        attachment = self.env["ir.attachment"].browse(result["messages"][0]["files"][0]["id"])
        self.Conversation.browse(result["session"]["id"]).unlink()
        self.assertFalse(attachment.exists())

    def test_providers_send_files_in_their_own_format(self):
        files = [
            {"name": "receipt.png", "kind": "image", "mimetype": "image/png", "data": "UE5H"},
            {"name": "bill.pdf", "kind": "pdf", "mimetype": "application/pdf", "data": "UERG"},
            {"name": "prices.csv", "kind": "text", "mimetype": "text/plain", "text": "a,b"},
        ]
        history = [{"role": "user", "content": "Read these", "files": files}]

        claude = to_anthropic_messages(history)[0]["content"]
        self.assertEqual([b["type"] for b in claude], ["image", "document", "document", "text"])
        self.assertEqual(claude[0]["source"], {"type": "base64", "media_type": "image/png", "data": "UE5H"})
        self.assertEqual(claude[1]["source"]["media_type"], "application/pdf")
        self.assertEqual(claude[2]["source"], {"type": "text", "media_type": "text/plain", "data": "a,b"})
        self.assertEqual(claude[2]["title"], "prices.csv")

        openai = to_openai_messages("sys", history)[1]["content"]
        self.assertEqual([p["type"] for p in openai], ["image_url", "file", "text", "text"])
        self.assertEqual(openai[0]["image_url"]["url"], "data:image/png;base64,UE5H")
        self.assertEqual(openai[1]["file"], {"filename": "bill.pdf", "file_data": "data:application/pdf;base64,UERG"})
        self.assertIn("a,b", openai[2]["text"])

        file_only = [{"role": "user", "content": "", "files": files[:1]}]
        self.assertEqual([b["type"] for b in to_anthropic_messages(file_only)[0]["content"]], ["image"])
