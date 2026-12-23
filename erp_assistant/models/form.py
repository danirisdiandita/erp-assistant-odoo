from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .access import ACCESS_LEVELS, clean_text

MAX_QUESTIONS = 12
MAX_OPTIONS = 12
LABEL_LIMIT = 120
HELP_LIMIT = 300
# The most characters an answer may have. The keys are the kinds of question.
TEXT_LIMITS = {"choice": 500, "choices": 500, "text": 500, "long_text": 10_000}
CHOICES = ("choice", "choices")
FORM_NOTE = "[Form] The user answered the form \"{title}\":\n{answers}"


def _line(value, limit=LABEL_LIMIT):
    return " ".join(clean_text(value, limit).split()) if isinstance(value, (str, int, float)) else ""


def _level(name):
    return ACCESS_LEVELS.index(name)


def clean_question(question):
    """A question as it is stored, from what the model or a form's method wrote:

    ``{key, label, help, type, required, options: [{label, hint, id, level}], allow_other, answer}``.
    Options are numbered from 0 in answers. ``id`` is the record an option stands for, and
    ``level`` the App access it needs.
    """
    if not isinstance(question, dict):
        raise UserError("Every question must be an object.")
    label = _line(question.get("label"))
    kind = question.get("type")
    if not label or kind not in TEXT_LIMITS:
        raise UserError(f"Every question needs a label and a type: {', '.join(TEXT_LIMITS)}.")
    options = question.get("options") or []
    if not isinstance(options, list) or len(options) > MAX_OPTIONS:
        raise UserError(f"{label}: options must be a list of at most {MAX_OPTIONS}.")
    options = [option if isinstance(option, dict) else {"label": option} for option in options]
    options = [
        {"label": _line(option.get("label")), "hint": _line(option.get("hint") or ""),
         "id": option.get("id") or False, "level": option.get("level") or False}
        for option in options
    ]
    allow_other = bool(question.get("allow_other"))
    if kind in CHOICES and (not all(option["label"] for option in options) or not (options or allow_other)):
        raise UserError(f"{label}: a {kind} question needs options, each a short text.")
    if kind not in CHOICES and options:
        raise UserError(f"{label}: only choice and choices questions have options.")
    clean = {
        "key": _line(question.get("key") or label),
        "label": label,
        "help": _line(question.get("help") or "", HELP_LIMIT),
        "type": kind,
        "required": bool(question.get("required")),
        "options": options,
        "allow_other": allow_other,
    }
    return {**clean, "answer": suggest_answer(clean, question.get("answer"))}


def suggest_answer(question, known):
    """The answer the form opens with, from texts the assistant already knows.

    An option is only picked when a single one fits: of two customers with the same name,
    the user chooses.
    """
    answer = {"selected": [], "text": ""}
    values = known if isinstance(known, list) else [known]
    limit = TEXT_LIMITS[question["type"]]
    texts = [clean_text(v)[:limit].strip() for v in values if isinstance(v, (str, int, float)) and v is not False]
    if question["type"] not in CHOICES:
        answer["text"] = "\n".join(texts)[:limit]
        return answer
    others = []
    for text in filter(None, texts):
        wanted = text.casefold()
        labels = [option["label"].casefold() for option in question["options"]]
        found = [i for i, label in enumerate(labels) if label == wanted]
        found = found or [i for i, label in enumerate(labels) if wanted in label]
        if len(found) == 1:
            answer["selected"] = sorted({*answer["selected"], found[0]})
        elif not found:
            others.append(text)
    if question["type"] == "choice" and (len(answer["selected"]) > 1 or answer["selected"] and others):
        return {"selected": [], "text": ""}
    if question["allow_other"]:
        answer["text"] = ", ".join(others)[:limit]
    return answer


def clean_answer(env, question, answer):
    """The user's answer to ``question``, checked: ``{selected: [option number], text}``."""
    answer = answer if isinstance(answer, dict) else {}
    kind, limit = question["type"], TEXT_LIMITS[question["type"]]
    selected, text = answer.get("selected") or [], answer.get("text") or ""
    numbers = range(len(question["options"]))
    if not isinstance(selected, list) or not isinstance(text, str) or any(
        type(number) is not int or number not in numbers for number in selected
    ) or (kind == "choice" and len(selected) > 1):
        raise UserError(env._("The answer to \"%s\" can't be read. Reload the page and try again.", question["label"]))
    text = clean_text(text).strip()
    if len(text) > limit:
        raise UserError(env._("The answer to \"%(question)s\" is longer than %(limit)s characters.",
                          question=question["label"], limit=limit))
    if kind in CHOICES and (not question["allow_other"] or kind == "choice" and selected):
        text = ""
    if question["required"] and not selected and not text:
        raise UserError(env._("Answer \"%s\" first.", question["label"]))
    return {"selected": sorted(set(selected)), "text": text}


class ErpAssistantForm(models.Model):
    """Questions the assistant asks at once, in a dialog, before it starts on a job."""

    _name = "erp.assistant.form"
    _description = "ERP Assistant Form"
    _order = "id"

    conversation_id = fields.Many2one(
        "erp.assistant.conversation", required=True, readonly=True, index=True, ondelete="cascade"
    )
    name = fields.Char(readonly=True, help="The ready-made form of _get_forms, if it is one.")
    title = fields.Char(required=True, readonly=True)
    questions = fields.Json(required=True, readonly=True)
    answers = fields.Json(readonly=True, help="{question key: {selected, text}}")
    app = fields.Char(readonly=True, help="The app the job needs App access to.")
    level = fields.Char(readonly=True)
    after_message_id = fields.Integer(readonly=True, help="The chat's last message when the form was made.")
    state = fields.Selection(
        [("pending", "Waiting for answers"), ("answered", "Answered"), ("skipped", "Skipped")],
        required=True, default="pending", readonly=True,
    )

    @api.model
    def _make(self, conversation, title, questions, name=False, app=False, level=False):
        title = _line(title)
        if not title:
            raise UserError("title must be a short text.")
        if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
            raise UserError(f"questions must be a list of 1 to {MAX_QUESTIONS} questions.")
        granted = self.env["erp.assistant.access"]._app_levels().get(app, "off") if app else "off"
        if app and _level(granted) < _level(level) and not self.env.is_system():
            raise UserError(
                f"The assistant may not use {app} yet, and only an administrator can allow it. "
                f"Call request_app_access for it with level {level}."
            )
        clean = []
        for question in questions:
            # Don't offer what would need an access this user can't give.
            if isinstance(question, dict) and not self.env.is_system():
                question = {**question, "options": [
                    option for option in question.get("options") or []
                    if not isinstance(option, dict) or _level(option.get("level") or "off") <= _level(granted)
                ]}
            clean.append(clean_question(question))
        if len({question["key"] for question in clean}) < len(clean):
            raise UserError("Every question needs a key of its own.")
        return self.create({
            "conversation_id": conversation.id,
            "name": name,
            "title": title,
            "questions": clean,
            "app": app,
            "level": level,
            "after_message_id": conversation.message_ids[-1:].id,
        })

    def _skip(self):
        # Users can't edit forms; these are the pending ones of their own chat.
        self.filtered(lambda form: form.state == "pending").sudo().write({"state": "skipped"})

    def _needed_level(self, answers):
        """The App access the job needs with these answers, or False when it has it already."""
        if not self.app:
            return False
        levels = [self.level] + [
            question["options"][number]["level"] or "off"
            for question in self.questions for number in answers[question["key"]]["selected"]
        ]
        needed = max(levels, key=_level)
        granted = self.env["erp.assistant.access"]._app_levels().get(self.app, "off")
        return needed if _level(needed) > _level(granted) else False

    @api.model
    def submit_form(self, form_id, answers, allow=False):
        """Save the user's answers and note them in the chat, so the assistant can go on.

        ``allow`` is the App access level the dialog said that submitting gives. It must be
        exactly what the job needs, and only an administrator can give it.
        """
        form = self.browse(form_id).exists()
        if not form:
            raise UserError(_("This form no longer exists."))
        form.check_access("read")
        self.env["erp.assistant.connection"]._check_not_paused()
        if form.state != "pending":
            raise UserError(_("This form was already answered or skipped. Ask the assistant again to get a new one."))
        answers = answers if isinstance(answers, dict) else {}
        clean = {question["key"]: clean_answer(self.env, question, answers.get(question["key"])) for question in form.questions}
        needed = form._needed_level(clean)
        if needed:
            if allow != needed:
                raise UserError(_("The assistant's access changed since this form was opened. Reload the page and try again."))
            self.env["erp.assistant.access"].allow_app(form.app, needed)
        # Users can only read forms; the record rules checked above limit them to their own.
        form.sudo().write({"state": "answered", "answers": clean})
        lines = [
            "- {}: {}".format(row["label"], (row["value"] or "(left empty)").replace("\n", "\n  "))
            for row in form._rows(with_ids=True)
        ]
        if needed:
            lines.append(f"The user also allowed the app {form.app} at level {needed}.")
        form.conversation_id._add_message(
            "action", content=FORM_NOTE.format(title=form.title, answers="\n".join(lines))
        )
        return form._card()

    def _rows(self, with_ids=False):
        rows = []
        for question in self.questions:
            answer = (self.answers or {}).get(question["key"]) or {"selected": [], "text": ""}
            values = []
            for number in answer["selected"]:
                option = question["options"][number]
                values.append(f"{option['label']} (ID {option['id']})" if with_ids and option["id"] else option["label"])
            rows.append({"label": question["label"], "value": ", ".join(filter(None, [*values, answer["text"]]))})
        return rows

    def _card(self):
        self.ensure_one()
        card = {"id": self.id, "title": self.title, "state": self.state}
        if self.state == "answered":
            return {**card, "rows": self._rows()}
        if self.state == "skipped":
            return card
        access = False
        if self.app:
            module = self.env["ir.module.module"].search([("name", "=", self.app)], limit=1)
            access = {
                "name": module.shortdesc or self.app,
                "level": self.level,
                "granted": self.env["erp.assistant.access"]._app_levels().get(self.app, "off"),
            }
        return {**card, "questions": self.questions, "access": access}
