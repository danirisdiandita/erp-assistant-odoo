import json
import logging
import time

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..providers import ProviderError, ProviderTurn, get_provider, resolve_api_key
from .action import CONVERSATION_KEY
from .message import MAX_FILE_TEXT, check_files, file_kind
from .run import ACTIVE_STATES, MAX_CRASHES, RunLost, time_slice

_logger = logging.getLogger(__name__)

MAX_STEPS = 50
# A chat whose replayed history is longer takes no new messages: every step sends all of
# it to the model. About 100,000 tokens, at 4 characters each.
MAX_SESSION_CHARS = 400_000
# What an image or a PDF counts for in that length.
BINARY_FILE_CHARS = 10_000
SESSION_PAGE = 30
SESSION_PAGE_MAX = 100
CHAT_ROLES = ("user", "assistant", "error")
# Tools whose results the chat shows as cards: tool name -> method building the cards.
CARD_TOOLS = {
    "find_apps": "_apps_card",
    "request_app_access": "_access_card",
    "propose_plan": "_plan_card",
    "ask_user": "_form_card",
}


def _turn_events(stream, lease):
    """Yield a provider stream's text and the tools it calls as events, then its ``ProviderTurn``."""
    while True:
        try:
            piece = next(stream)
        except StopIteration as stop:
            turn = stop.value
            break
        yield {"type": "text", "text": piece}
        lease.beat()
    if turn.tool_calls:
        lease.lock()
        lease.save(tool=turn.tool_calls[-1].name)
    for call in turn.tool_calls:
        yield {"type": "tool", "name": call.name}
    yield turn


class ErpAssistantConversation(models.Model):
    _name = "erp.assistant.conversation"
    _description = "ERP Assistant Conversation"
    _order = "write_date desc, id desc"

    name = fields.Char(required=True, default=lambda self: _("New chat"))
    user_id = fields.Many2one(
        "res.users", required=True, readonly=True, index=True, ondelete="cascade",
        default=lambda self: self.env.user,
    )
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    message_ids = fields.One2many("erp.assistant.message", "conversation_id")
    run_ids = fields.One2many("erp.assistant.run", "conversation_id")
    form_ids = fields.One2many("erp.assistant.form", "conversation_id")
    running = fields.Boolean(compute="_compute_running")

    @api.depends("run_ids.state")
    def _compute_running(self):
        for conversation in self:
            conversation.running = any(run.state in ACTIVE_STATES for run in conversation.run_ids)

    def write(self, vals):
        if "user_id" in vals and not self.env.is_superuser():
            raise UserError(_("A conversation cannot be moved to another user."))
        return super().write(vals)

    # ---------------------------------------------------------------- chat API

    def _chat_session(self):
        return {"id": self.id, "name": self.name, "running": self.running}

    @api.model
    def get_chat_sessions(self, offset=0, limit=SESSION_PAGE):
        """A page of the user's chats, most recent first: ``{sessions, has_more}``.

        The sidebar asks for the next page with ``offset`` = the chats it has loaded,
        and keeps its list in step (a sent chat moves to the top, a deleted one is
        removed), so offsets stay aligned with this order.
        """
        offset = max(int(offset or 0), 0)
        limit = min(max(int(limit or SESSION_PAGE), 1), SESSION_PAGE_MAX)
        conversations = self.search(
            [("user_id", "=", self.env.uid)], order="write_date desc, id desc", offset=offset, limit=limit + 1
        )
        return {
            "sessions": [conv._chat_session() for conv in conversations[:limit]],
            "has_more": len(conversations) > limit,
        }

    @api.model
    def get_chat_state(self, conversation_id):
        """The saved chat and the reply being made, to follow it without the stream."""
        conversation = self.browse(conversation_id)
        run = conversation.run_ids.filtered(lambda run: run.state in ACTIVE_STATES)
        return {
            "session": conversation._chat_session(),
            "messages": conversation.get_chat_messages(),
            "run": {"state": run.state, "tool": run.tool} if run else False,
        }

    @api.model
    def stop_run(self, conversation_id):
        """Stop the reply being made. What is saved stays; its worker can save nothing more."""
        runs = self.browse(conversation_id).run_ids.filtered(lambda run: run.state in ACTIVE_STATES)
        # Users can only read runs; the record rules limited these to their own.
        runs.sudo().write({"state": "stopped", "tool": False})
        return self.get_chat_state(conversation_id)

    def get_chat_messages(self):
        """Visible messages. Decided changes show where they were decided; a pending
        one is shown last, which is where its outcome will be appended."""
        self.ensure_one()
        messages = []
        # Cards from tool results show under the reply that follows the call.
        cards = []
        shown = self.env["erp.assistant.action"]
        for msg in self.message_ids:
            if msg.role == "tool" and msg.tool_name in CARD_TOOLS and not msg.is_error:
                cards += getattr(self, CARD_TOOLS[msg.tool_name])(msg, self._tool_result(msg))
                continue
            if msg.role in ("user", "action"):
                messages += cards
                cards = []
            if msg.role == "action" and msg.action_id in shown:
                continue  # Undone later: its card already shows that.
            if msg.role == "action" and msg.action_id:
                shown |= msg.action_id
                messages.append({"id": msg.id, "role": "action", "action": msg.action_id._card()})
            elif msg.role in CHAT_ROLES and (msg.content or msg.attachment_ids):
                messages.append(
                    {"id": msg.id, "role": msg.role, "content": msg.content or "", "files": msg._chat_files()}
                )
                if msg.role == "assistant":
                    messages += cards
                    cards = []
        messages += cards
        for action in self._pending_actions():
            messages.append({"id": f"action-{action.id}", "role": "action", "action": action._card()})
        return messages

    @api.model
    def _tool_result(self, msg):
        try:
            result = json.loads(msg.content or "{}")
        except ValueError:
            return {}
        return result if isinstance(result, dict) else {}

    def _apps_card(self, msg, result):
        """The apps of a find_apps result as they are now, so the card shows an app
        installed since and links to its menu."""
        found = result.get("apps") or []
        names = [app.get("module") for app in found if isinstance(app, dict) and app.get("module")]
        modules = self.env["ir.module.module"].search([("name", "in", names)])
        modules = modules.sorted(lambda m: names.index(m.name))
        if not modules:
            return []
        return [{
            "id": f"apps-{msg.id}",
            "role": "apps",
            "apps": self.env["erp.assistant.agent"]._apps_info(modules),
            "can_install": self.env.user.has_group("base.group_system"),
        }]

    def _access_card(self, msg, result):
        """An App access request, with the app's level as it is now."""
        app = result.get("app")
        if result.get("status") != "card_shown" or not isinstance(app, str):
            return []
        module = self.env["ir.module.module"].search([("name", "=", app)], limit=1)
        return [{
            "id": f"access-{msg.id}",
            "role": "access",
            "app": app,
            "name": module.shortdesc or app,
            "icon": module.icon,
            "reason": result.get("reason") or "",
            "requested": result.get("level"),
            "level": self.env["erp.assistant.access"]._app_levels().get(app, "off"),
            "can_change": self.env.is_system(),
        }]

    def _current_plan(self):
        return self.env["erp.assistant.plan"].search([("conversation_id", "=", self.id)], order="id desc", limit=1)

    def _plan_card(self, msg, result):
        plan = self.env["erp.assistant.plan"].browse(result.get("plan_id")).exists()
        return [{"id": f"plan-{msg.id}", "role": "plan", "plan": plan._card()}] if plan else []

    def _form_card(self, msg, result):
        form = self.env["erp.assistant.form"].browse(result.get("form_id")).exists()
        return [{"id": f"form-{msg.id}", "role": "form", "form": form._card()}] if form else []

    def _pending_form(self):
        return self.form_ids.filtered(lambda form: form.state == "pending")

    def _missing_form(self, model, values):
        """The ready-made form this chat must still show before creating such a record, if any.

        A form counts for one job. An answered one does until the user writes again after deciding
        on such a record. A skipped one only does for the message the user typed instead.
        """
        agent = self.env["erp.assistant.agent"]
        name = agent._form_for(model, values)
        if not name:
            return None
        form = self.form_ids.filtered(lambda form: form.name == name)[-1:]
        if not form:
            return name
        later = self.message_ids.filtered(lambda msg: msg.id > form.after_message_id)
        typed = later.filtered(lambda msg: msg.role == "user")
        if form.state == "skipped":
            return name if len(typed) > 1 else None
        decided = later.filtered(
            lambda msg: msg.action_id.operation == "create"
            and agent._form_for(msg.action_id.model, msg.action_id.values) == name
        )[:1]
        return name if decided and typed[-1:].id > decided.id else None

    def unlink(self):
        for action in self.env["erp.assistant.action"].search(
            [("conversation_id", "in", self.ids), ("state", "=", "pending")]
        ):
            action._close("expired")
        return super().unlink()

    def _pending_actions(self):
        return self.env["erp.assistant.action"].search([("conversation_id", "=", self.id), ("state", "=", "pending")])

    @api.model
    def send_chat_message(self, conversation_id, text, files=()):
        """Send a message and wait for the whole reply; returns ``{session, messages}``."""
        for event in self._chat_events(conversation_id, text, files):
            pass
        return {"session": event["session"], "messages": event["messages"]}

    @api.model
    def _chat_events(self, conversation_id, text, files=(), commits=False):
        """Send a message, with ``files`` as ``(name, bytes)`` pairs, and yield the
        reply as it is made. With no text and no files it continues the chat after
        a decision (an approval card, a form or App access), whose note is its last message.
        Events:

        ``{"type": "session", "session"}`` once the message is stored,
        ``{"type": "text", "text"}`` for each piece of the reply,
        ``{"type": "tool", "name"}`` when a tool starts, and last
        ``{"type": "done", "session", "messages"}`` with the saved chat. When its session is
        still ``running``, the scheduler carries on with the reply.

        With ``commits``, for a caller that owns its cursor, the message and every finished
        step are committed, and closing this generator hands the reply to the scheduler.
        """
        text = (text or "").strip()
        files = list(files)
        resume = not text and not files
        if resume and not conversation_id:
            raise UserError(_("Type a message first."))
        check_files(self.env, files)
        self._check_available()
        conversation = self.browse(conversation_id) if conversation_id else self.create({})
        conversation.ensure_one()
        if resume and conversation.message_ids[-1:].role != "action":
            raise UserError(_("Type a message first."))
        if resume and conversation._pending_form():
            raise UserError(_("Answer the form in this chat first."))
        if not resume and conversation._history_length() > MAX_SESSION_CHARS:
            raise UserError(_("This chat has become too long for the assistant. Start a new chat to go on."))
        lease = self.env["erp.assistant.run"]._start(conversation, commits)
        # Always write, even with no values: it bumps write_date so the session
        # moves to the top of the list, and checks write access to the record.
        conversation.write({} if conversation.message_ids else {"name": (text or files[0][0])[:60]})
        if not resume:
            conversation._pending_form()._skip()
            for action in conversation._pending_actions():
                action._close("expired")
            # Attachments are read newest first: created last to first, they stay in the user's order.
            attachments = self.env["ir.attachment"].create([
                {"name": name, "raw": raw, "res_model": self._name, "res_id": conversation.id}
                for name, raw in reversed(files)
            ])
            conversation._add_message("user", content=text, attachment_ids=[Command.set(attachments.ids[::-1])])
        lease.commit()
        deadline = time.monotonic() + time_slice() if commits else float("inf")
        try:
            yield {"type": "session", "session": conversation._chat_session()}
        except GeneratorExit:
            lease.hand_over()
            raise
        yield from conversation._advance(lease, deadline)
        yield {
            "type": "done",
            "session": conversation._chat_session(),
            "messages": conversation.get_chat_messages(),
        }

    # ------------------------------------------------------------------- agent

    @api.model
    def _check_available(self):
        status = self.env["erp.assistant.connection"].get_status()
        if not status["connected"]:
            raise UserError(_("No AI provider is connected. Use the Connect AI button to connect one."))
        if not status["can_use"] or not self.env.user.active:
            raise AccessError(_("You don't have access to the AI assistant. Ask your administrator."))
        self.env["erp.assistant.connection"]._check_not_paused()

    def _get_provider(self):
        # Settings are system parameters, which only admins may read: sudo to
        # fetch them. Keys never leave the server.
        params = self.env["ir.config_parameter"].sudo()
        name = params.get_param("erp_assistant.provider")
        if not name:
            raise ProviderError(_("No AI provider connected. Use the Connect AI button to connect one."))
        return get_provider(
            name,
            model=params.get_param("erp_assistant.model") or None,
            api_key=resolve_api_key(name, params.get_param(f"erp_assistant.{name}_api_key")),
        )

    def _advance(self, lease, deadline=0):
        """Work on the run of ``lease`` until it ends or a step ends past ``deadline``, yielding
        text and tool events. However this ends, the run is finished, handed over or lost."""
        self.ensure_one()
        try:
            yield from self._run_agent(lease, deadline)
            return
        except RunLost:
            lease.rollback()
            return
        except GeneratorExit:
            lease.rollback()
            lease.hand_over()
            raise
        except (ProviderError, UserError) as e:
            error = str(e)
        except Exception:
            _logger.exception("ERP Assistant run %s failed", lease.run.id)
            error = _("Something went wrong. Please try again.")
        lease.rollback()
        lease.finish("failed", error)

    def _run_agent(self, lease, deadline):
        """The tool loop. A step is one model call and the results of the tools it called,
        saved in one transaction: a history with unanswered calls can't be sent again."""
        agent = self.env["erp.assistant.agent"].with_context(**{CONVERSATION_KEY: self.id})
        run = lease.run
        listening = True
        while True:
            lease.refresh()
            lease.lock()
            if run.crashes >= MAX_CRASHES:
                lease.finish("failed", _("The assistant was interrupted several times on this step, so it stopped."))
                return
            if run.steps >= MAX_STEPS:
                lease.finish("failed", _("Stopped after %s steps without a final answer.", MAX_STEPS))
                return
            self._check_available()
            provider = self._get_provider()
            self.env["erp.assistant.usage"]._check_budget()
            system = agent._get_system_prompt()
            tools = agent._get_tool_definitions()
            stream = provider.stream(system=system, history=self._history(), tools=tools)
            seen = self.message_ids
            lease.save()

            for event in _turn_events(stream, lease):
                if isinstance(event, ProviderTurn):
                    turn = event
                elif listening:
                    try:
                        yield event
                    except GeneratorExit:
                        # The browser left. Finish the step anyway: the model call is paid for.
                        listening = False

            lease.lock()
            message = self._add_message(
                "assistant",
                content=turn.text,
                tool_calls=[{"id": c.id, "name": c.name, "arguments": c.arguments} for c in turn.tool_calls],
                provider=provider.name,
                model=turn.model,
                raw=turn.raw,
            )
            self.env["erp.assistant.usage"]._record(message, turn)
            error = {
                "refusal": _("The model declined this request."),
                "max_tokens": _("The answer was cut off because it was too long."),
            }.get(turn.stop)
            for call in turn.tool_calls:
                result, is_error = ("Not run.", True) if error else agent._run_tool(call.name, call.arguments)
                self._add_message(
                    "tool", content=result, tool_call_id=call.id, tool_name=call.name, is_error=is_error
                )
            # A form ends the reply, so the user sees it at once. Their answers start the next one.
            asked = self._pending_form()
            if error or asked or not (turn.tool_calls or self._repeat_notes(self.message_ids - seen)):
                lease.finish("failed" if error else "done", error)
                return
            lease.save(steps=run.steps + 1, crashes=0, tool=False)
            if not listening:
                return
            if time.monotonic() >= deadline:
                lease.hand_over()
                return

    def _repeat_notes(self, added):
        """Add the decisions made while the model wrote its answer again, after that answer:
        it didn't know them, and the chat can't continue from an assistant turn."""
        notes = added.filtered(lambda m: m.role == "action" and m.action_id.state != "undone")
        for note in notes:
            self._add_message("action", content=note.content, action_id=note.action_id.id)
        return bool(notes)

    def _add_message(self, role, **vals):
        return self.env["erp.assistant.message"].create({"conversation_id": self.id, "role": role, **vals})

    def _history_length(self):
        """Characters the history sends to the model on every step, roughly."""
        length = 0
        for msg in self.message_ids:
            own = len(msg.content or "") + (len(json.dumps(msg.tool_calls)) if msg.tool_calls else 0)
            length += max(own, len(json.dumps(msg.raw)) if msg.raw else 0)
            for attachment in msg.attachment_ids:
                is_text = file_kind(attachment.raw)[0] == "text"
                length += min(attachment.file_size, MAX_FILE_TEXT) if is_text else BINARY_FILE_CHARS
        return length

    def _history(self):
        """The conversation in the provider-neutral format (see providers/base.py).

        Decision notes (approvals, App access) are recorded after the assistant's
        last turn. They are joined into the next user message, or are a user turn of
        their own when the assistant continued after them: the history keeps
        alternating user and assistant turns for every provider.
        """
        history = []
        notes = []
        for msg in self.message_ids:
            if msg.role == "action":
                notes.append(msg.content or "")
            elif msg.role == "user":
                history.append({
                    "role": "user",
                    "content": "\n\n".join(filter(None, [*notes, msg.content])),
                    "files": msg._history_files(),
                })
                notes = []
            elif msg.role == "assistant":
                if notes:
                    history.append({"role": "user", "content": "\n\n".join(notes)})
                    notes = []
                history.append({
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": msg.tool_calls or [],
                    "provider": msg.provider,
                    "raw": msg.raw,
                })
            elif msg.role == "tool":
                history.append({
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id,
                    "name": msg.tool_name,
                    "content": msg.content or "",
                    "is_error": msg.is_error,
                })
        if notes:
            history.append({"role": "user", "content": "\n\n".join(notes)})
        return history
