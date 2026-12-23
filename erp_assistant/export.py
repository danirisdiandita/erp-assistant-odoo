"""A chat as a Markdown file, from the messages its owner sees on the chat screen."""
import re

from odoo import _

from .models.access import ACCESS_LEVELS

_LOCAL_LINK = re.compile(r"(?<!\\)\]\((?=/(?!/))")
# As on the chat screen, only web pages and pages of this Odoo open.
_FOREIGN_LINK = re.compile(r"\]\((?!https?://|/(?!/))", re.IGNORECASE)
_HTML = re.compile(r"<(?=[A-Za-z/!?])")
_INLINE_SYNTAX = re.compile(r"[\\`\[\]]|" + _HTML.pattern)
_BLOCK_SYNTAX = re.compile(r"^([ \t]*)(?=#|>|~~~|=+[ \t]*$|-+[ \t]*$)", re.MULTILINE)
_FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})")
_BULLET = re.compile(r"^(\s*)•\s+")


def chat_to_markdown(title, exported_on, messages, base_url):
    """``messages`` is what ``get_chat_messages`` returns; ``base_url`` makes record links work outside Odoo."""
    title = " ".join(title.split())
    blocks = [f"# {_plain(title)}", _("Exported from ERP Assistant on %s", exported_on)]
    author = None
    for message in messages:
        role = message["role"]
        if role in AUTHORS and role != author:
            author = role
            blocks.append(f"## {AUTHORS[role]()}")
        blocks.append(RENDERERS[role](message))
    return _LOCAL_LINK.sub(lambda _match: f"]({base_url}", "\n\n".join(blocks)) + "\n"


def _lines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _plain(text):
    """Text the chat screen shows as it is: what users type, and record data on cards."""
    text = _INLINE_SYNTAX.sub(lambda match: "\\" + match[0], _lines(text))
    return _BLOCK_SYNTAX.sub(r"\1\\", text)


def _markdown(text):
    """The assistant's Markdown, limited to what the chat screen renders.

    It may quote customers and suppliers, so HTML and images stay text and opening the file
    loads nothing. That also changes HTML inside code samples: telling code apart must agree
    with every viewer, and a mistake would let the HTML through.
    """
    lines, fence = [], None
    for line in _lines(text).split("\n"):
        line = _HTML.sub("&lt;", line).replace("![", "&#33;[")
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[2].startswith(fence[2]) and line.strip() == marker[2]:
                fence = None
        elif marker:
            fence = marker
        elif line.strip():
            line = _FOREIGN_LINK.sub("]&#40;", _BULLET.sub(r"\1- ", line)).replace("]:", "]&#58;")
            line = line.rstrip() + "  "  # Keeps the line break.
        lines.append(line)
    if fence:
        lines.append(fence[1] + fence[2])  # An open code block would swallow the rest of the file.
    return "\n".join(lines).rstrip()


def _link(label, url):
    return f"[{_plain(label)}]({url})" if url else _plain(label)


def _quote(lines):
    return "\n".join(f"> {line}" if line.strip() else ">" for line in "\n".join(lines).split("\n"))


def _user(message):
    # The user types plain text, where a line break is a line break.
    lines = [_plain(message["content"]).replace("\n", "  \n")] if message["content"] else []
    if message["files"]:
        lines.append(_("Files: %s", ", ".join(_plain(file["name"]) for file in message["files"])))
    return "\n\n".join(lines)


def _assistant(message):
    return _markdown(message["content"])


def _error(message):
    return _quote([_("Error: %s", _plain(message["content"]))])


def _action(message):
    action = message["action"]
    rows = []
    for row in action["preview"]:
        value = _plain(str(row["value"])).replace("\n", "  \n  ")
        # A row without a label continues the one above, such as the body of an email. The two
        # spaces at the end keep its line breaks.
        rows.append(f"- {_plain(row['label'])}: {value}  " if row["label"] else f"  {value}  ")
    result = action["result"] or {}
    record = _link(result.get("display_name") or "", result.get("url"))
    outcome = {
        "pending": _("Waiting for approval"),
        "done": DONE[action["operation"]](record),
        "undone": _("Undone"),
        "cancelled": _("Cancelled"),
        "expired": _("Expired"),
        "failed": _("Failed: %s", _plain(action["error"] or "")),
    }[action["state"]]
    return _quote([f"**{_plain(action['summary'])}**", "", *rows, *([""] if rows else []), outcome])


def _plan(message):
    states = {"todo": _("to do"), "waiting": _("waiting for approval"), "done": _("done"),
              "cancelled": _("cancelled"), "failed": _("failed"), "undone": _("undone")}
    steps = [
        f"{number}. {_link(step['title'], step['state'] == 'done' and step['url'])} ({states[step['state']]})"
        for number, step in enumerate(message["plan"]["steps"], start=1)
    ]
    return _quote([f"**{_plain(message['plan']['title'])}**", "", *steps])


def _apps(message):
    states = {True: _("installed"), False: _("not installed")}
    apps = [f"- {_link(app['name'], app['url'])} ({states[app['installed']]})" for app in message["apps"]]
    return _quote([_("Apps:"), "", *apps])


def _form(message):
    form = message["form"]
    rows = [
        "- {}: {}".format(_plain(row["label"]), _plain(row["value"] or _("(left empty)")).replace("\n", "  \n  "))
        for row in form.get("rows", [])
    ]
    outcome = {"pending": _("Waiting for your answers"), "skipped": _("Skipped"), "answered": _("Answered")}
    return _quote([f"**{_plain(form['title'])}**", "", *rows, *([""] if rows else []), outcome[form["state"]]])


def _access(message):
    allowed = ACCESS_LEVELS.index(message["level"]) >= ACCESS_LEVELS.index(message["requested"])
    outcome = _("Allowed") if allowed else _("Waiting for an administrator")
    title = _("App access requested: %s", _plain(message["name"]))
    return _quote([f"**{title}**", "", _plain(message["reason"]), "", outcome])


DONE = {
    "create": lambda record: _("Approved. Created %s", record),
    "update": lambda record: _("Approved. Updated %s", record),
    "delete": lambda record: _("Approved. Deleted %s", record),
    "action": lambda record: _("Approved. Done: %s", record),
    "undo": lambda record: _("Approved. Reversed %s", record),
}
AUTHORS = {"user": lambda: _("You"), "assistant": lambda: _("Assistant")}
RENDERERS = {
    "user": _user,
    "assistant": _assistant,
    "error": _error,
    "action": _action,
    "plan": _plan,
    "apps": _apps,
    "access": _access,
    "form": _form,
}
