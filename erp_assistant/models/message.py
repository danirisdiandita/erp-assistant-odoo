import base64

from odoo import _, _lt, fields, models
from odoo.exceptions import UserError
from odoo.tools.mimetypes import guess_mimetype

MAX_FILES = 5
MAX_FILE_BYTES = 5 * 1024 * 1024
# A text file longer than this is cut before it reaches the model, which pays per token.
MAX_FILE_TEXT = 100_000
# What the model receives for each sniffed type: an image, a PDF, or the file's text.
FILE_KINDS = {
    "image/png": "image",
    "image/jpeg": "image",
    "image/gif": "image",
    "image/webp": "image",
    "application/pdf": "pdf",
    "application/json": "text",
    "application/xml": "text",
}
UNSUPPORTED = _lt(
    "ERP Assistant can read images (PNG, JPEG, GIF, WebP), PDFs and text files such as TXT or CSV."
)


def file_kind(raw):
    """``(kind, mimetype)`` of a file's bytes, sniffed rather than trusted from its name."""
    mimetype = guess_mimetype(raw)
    kind = FILE_KINDS.get(mimetype) or ("text" if mimetype.startswith("text/") else None)
    if kind == "text":
        try:
            raw.decode()
        except UnicodeDecodeError:
            kind = None
    return kind, mimetype


def check_files(env, files):
    """Refuse uploads the assistant can't read, before anything is stored.

    ``files`` is a list of ``(name, bytes)``.
    """
    if len(files) > MAX_FILES:
        raise UserError(env._("Attach at most %s files to one message.", MAX_FILES))
    for name, raw in files:
        if not isinstance(raw, bytes) or not raw:
            raise UserError(env._("%s is empty.", name))
        if len(raw) > MAX_FILE_BYTES:
            raise UserError(env._("%s is larger than %s MB.", name, MAX_FILE_BYTES // (1024 * 1024)))
        if not file_kind(raw)[0]:
            raise UserError(env._("%(name)s can't be read. %(supported)s", name=name, supported=env._(UNSUPPORTED)))


class ErpAssistantMessage(models.Model):
    _name = "erp.assistant.message"
    _description = "ERP Assistant Message"
    _order = "id"

    conversation_id = fields.Many2one(
        "erp.assistant.conversation", required=True, ondelete="cascade", index=True
    )
    role = fields.Selection(
        [
            ("user", "User"),
            ("assistant", "Assistant"),
            ("tool", "Tool result"),
            ("error", "Error"),  # shown to the user, never sent to the model
            ("action", "Approval"),  # outcome of a proposed change; content is the note for the model
        ],
        required=True,
    )
    content = fields.Text()
    # Stored on the conversation (res_model), so they share its access and are deleted with it.
    attachment_ids = fields.Many2many("ir.attachment", string="Files")
    tool_calls = fields.Json(help="Tool calls requested by the assistant: [{id, name, arguments}]")
    tool_call_id = fields.Char()
    tool_name = fields.Char()
    is_error = fields.Boolean()
    provider = fields.Char()
    model = fields.Char()
    action_id = fields.Many2one("erp.assistant.action", ondelete="cascade")
    raw = fields.Json(help="Provider-native assistant content, replayed unchanged to the same provider.")

    def _chat_files(self):
        return [{"id": a.id, "name": a.name, "mimetype": a.mimetype} for a in self.attachment_ids]

    def _history_files(self):
        """The message's files in the provider-neutral format (see providers/base.py)."""
        files = []
        for attachment in self.attachment_ids:
            raw = attachment.raw
            kind, mimetype = file_kind(raw)
            item = {"name": attachment.name, "kind": kind, "mimetype": mimetype}
            if kind == "text":
                text = raw.decode()
                if len(text) > MAX_FILE_TEXT:
                    text = text[:MAX_FILE_TEXT] + "\n[File cut here: it is too long to read in full.]"
                item["text"] = text
            else:
                item["data"] = base64.b64encode(raw).decode()
            files.append(item)
        return files
