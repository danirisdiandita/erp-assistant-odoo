/** @odoo-module **/

import { Component, onWillDestroy, onWillStart, toRaw, useEffect, useRef, useState } from "@odoo/owl";
import { _lt, _t } from "@web/core/l10n/translation";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { Dropdown } from "@web/core/dropdown/dropdown";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { ConnectionLostError } from "@web/core/network/rpc_service";
import { download } from "@web/core/network/download";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";
import { useSetupAction } from "@web/webclient/actions/action_hook";
import { AskForm, startAnswers } from "./ask_form";
import { Markdown } from "./markdown";
import { toSegments } from "./segments";

const MODEL = "erp.assistant.conversation";
const STREAM_URL = "/erp_assistant/chat/stream";
const EXPORT_URL = "/erp_assistant/chat/export";
const POLL_INTERVAL = 2000;
const MAX_COMPOSER_HEIGHT = 200;
// Keep following a streaming reply while the thread is within this many pixels of its end.
const FOLLOW_DISTANCE = 120;
// The App access levels a card can offer, lowest first. Each one includes those before it.
const ACCESS_LEVELS = {
    off: {},
    read: {
        allowed: _lt("Read allowed"),
        allow: _lt("Allow read"),
        only: _lt("Read only"),
        hint: _lt("Read lets it search and read records."),
    },
    draft: {
        allowed: _lt("Drafts allowed"),
        allow: _lt("Allow drafts"),
        only: _lt("Drafts only"),
        hint: _lt("Drafts lets it read records and propose drafts you approve in the chat."),
    },
    act: {
        allowed: _lt("Actions allowed"),
        allow: _lt("Allow actions"),
        hint: _lt("Act lets it also propose to confirm, post, send and delete. You approve each one in the chat."),
    },
};
const ACCESS_ORDER = Object.keys(ACCESS_LEVELS);

export const PLAN_STATES = {
    todo: { label: _lt("To do") },
    waiting: { label: _lt("Waiting for you"), icon: "fa-hand-pointer-o", showLabel: true },
    done: { label: _lt("Done"), icon: "fa-check" },
    failed: { label: _lt("Failed"), icon: "fa-exclamation", showLabel: true },
    cancelled: { label: _lt("Cancelled"), icon: "fa-ban", showLabel: true },
    undone: { label: _lt("Undone"), icon: "fa-undo", showLabel: true },
};

const DONE_LABELS = {
    create: _lt("Created"),
    update: _lt("Updated"),
    delete: _lt("Deleted"),
    action: _lt("Done:"),
    undo: _lt("Reversed"),
};

// Mirrors check_files in models/message.py, which has the final say: it sniffs each file's bytes.
const MAX_FILES = 5;
const MAX_FILE_MB = 5;
const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
const TEXT_EXTENSIONS = ["txt", "csv", "tsv", "md", "json", "xml", "log"];
const FILE_ACCEPT = [...IMAGE_TYPES, "application/pdf", "text/*", ...TEXT_EXTENSIONS.map((ext) => `.${ext}`)].join(",");

function fileKind(file) {
    if (IMAGE_TYPES.includes(file.type)) {
        return "image";
    }
    if (file.type === "application/pdf") {
        return "pdf";
    }
    const extension = file.name.split(".").pop().toLowerCase();
    return file.type.startsWith("text/") || TEXT_EXTENSIONS.includes(extension) ? "text" : null;
}

/**
 * Reads a newline-delimited JSON response and calls onEvent for each event.
 */
async function readEvents(response, onEvent) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
        const { value, done } = await reader.read();
        buffer += decoder.decode(value, { stream: !done });
        const lines = buffer.split("\n");
        buffer = lines.pop();
        for (const line of lines) {
            if (line.trim()) {
                onEvent(JSON.parse(line));
            }
        }
        if (done) {
            return;
        }
    }
}

// "Name <a@b.c>" or a bare address, one or several.
const RECIPIENT = /^(?:[^<>@]*<)?[^\s<>@,]+@[^\s<>@,]+>?(?:,.*)?$/;

/**
 * The rows of an approval card. Rows without a label carry on the text of the one above
 * them (the lines of an email, say), so they become one block.
 */
export function previewRows(preview) {
    const rows = [];
    for (const { label, value } of preview) {
        if (!label && rows.length) {
            const last = rows.at(-1);
            last.value += `\n${value}`;
            last.kind = "text";
        } else {
            rows.push({ label, value, kind: RECIPIENT.test(value) ? "recipient" : "value" });
        }
    }
    return rows;
}

/**
 * One conversation on this screen. A reply writes to the chat it was started from, so
 * the user can open another chat meanwhile.
 */
function makeChat(id = false, draft = "") {
    return {
        id,
        messages: [],
        loading: false,
        draft,
        // Files picked for the next message: {key, file, name, kind, src}; src previews an image.
        files: [],
        // The reply being made, or null: its text so far and the tool running, if any. It is
        // streamed to this page, or else (after a reload, say) followed with get_chat_state.
        live: null,
    };
}

export class ChatAction extends Component {
    static template = "erp_assistant.ChatAction";
    static components = { Dropdown, DropdownItem, Markdown };
    static props = { ...standardActionServiceProps };

    toSegments = toSegments;
    fileAccept = FILE_ACCEPT;
    planStates = PLAN_STATES;
    previewRows = previewRows;

    setup() {
        this.orm = useService("orm");
        this.user = useService("user");
        this.dialog = useService("dialog");
        this.action = useService("action");
        this.notification = useService("notification");
        this.state = useState({
            sessions: [],
            // More chats exist below the loaded ones; the sidebar loads them as it scrolls.
            hasMoreSessions: false,
            loadingSessions: false,
            // The chats opened so far by id, so each keeps its draft and running reply. A new one is under false.
            chats: new Map([[false, makeChat()]]),
            // The one of them on screen.
            chat: null,
            // The sidebar covers the chat on a narrow screen, where it opens on demand.
            sidebarOpen: false,
            // Files are being dragged over the chat.
            dragging: false,
            // {id, choice} of the approval card being decided ("approve" or "cancel") or undone, or null.
            deciding: null,
            // id of the App access card being allowed, or null.
            allowing: null,
            connection: null,
        });
        this.threadRef = useRef("thread");
        this.sessionsEndRef = useRef("sessionsEnd");
        this.newChatRef = useRef("newChat");
        this.sidebarToggleRef = useRef("sidebarToggle");
        this.composerRef = useRef("composer");
        this.fileInputRef = useRef("fileInput");
        this.nextFileKey = 1;
        // The answers being given to each form by its id, kept while its dialog is closed.
        this.formAnswers = new Map();
        this.state.chat = this.state.chats.get(false);
        onWillDestroy(() => {
            for (const chat of this.state.chats.values()) {
                this.releaseFiles(chat.files);
            }
        });
        this.suggestions = [
            { icon: "fa-file-text-o", text: _t("Create an invoice for Azure Interior: 5 desks at 150") },
            { icon: "fa-user-o", text: _t("Find customer Deco Addict") },
            { icon: "fa-cube", text: _t("Show products with their prices") },
        ];

        // Coming back (from Settings, say), reopen the chat and draft that were open.
        useSetupAction({ getLocalState: () => ({ activeId: this.state.chat.id, draft: this.state.chat.draft }) });
        onWillStart(() => Promise.all([this.loadMoreSessions(), this.loadConnection(), this.restore(this.props.state)]));
        useEffect(
            (end) => {
                if (!end) {
                    return;
                }
                const observer = new IntersectionObserver((entries) => {
                    if (entries.some((entry) => entry.isIntersecting)) {
                        this.loadMoreSessions();
                    }
                }, { root: end.parentElement, rootMargin: "200px" });
                observer.observe(end);
                return () => observer.disconnect();
            },
            // A new observer after each page also catches a list still too short to scroll.
            () => [this.sessionsEndRef.el, this.state.sessions.length]
        );
        useEffect(
            (open) => {
                if (open) {
                    this.newChatRef.el.focus();
                    return () => this.sidebarToggleRef.el?.focus();
                }
            },
            () => [this.state.sidebarOpen]
        );
        useEffect(
            (polling) => {
                if (polling) {
                    const timer = setInterval(() => this.poll(), POLL_INTERVAL);
                    return () => clearInterval(timer);
                }
            },
            () => [this.followsRun || this.hasRunElsewhere]
        );
        useEffect(
            () => {
                const thread = this.threadRef.el;
                if (thread) {
                    thread.scrollTop = thread.scrollHeight;
                }
            },
            () => [this.state.chat, this.state.chat.messages.length, this.isBusy]
        );
        // The composer is a different element in the empty and thread layouts,
        // so focus it after each render that can swap or re-enable it.
        useEffect(
            () => {
                if (!this.isBusy) {
                    this.composerRef.el?.focus();
                }
            },
            () => [this.state.chat, this.isBusy, this.isLocked, this.isPaused, this.showThread]
        );
        useEffect(
            () => {
                const thread = this.threadRef.el;
                if (thread && thread.scrollHeight - thread.scrollTop - thread.clientHeight < FOLLOW_DISTANCE) {
                    thread.scrollTop = thread.scrollHeight;
                }
            },
            () => [this.state.chat.live?.text, this.state.chat.live?.tool]
        );
        // A form opens by itself once. Its card in the chat opens it again.
        useEffect(
            (form) => {
                if (form && !this.formAnswers.has(form.id)) {
                    this.openForm(form);
                }
            },
            () => [this.canCompose ? this.pendingForm : null]
        );
        useEffect(
            () => this.resizeComposer(),
            () => [this.state.chat, this.state.chat.draft]
        );
    }

    get userInitials() {
        return this.user.name
            .split(/\s+/)
            .filter(Boolean)
            .slice(0, 2)
            .map((word) => word[0].toUpperCase())
            .join("");
    }

    get isLocked() {
        return !this.state.connection.can_use;
    }

    get isPaused() {
        return Boolean(this.state.connection.paused);
    }

    get isBusy() {
        return Boolean(this.state.chat.live);
    }

    get showThread() {
        const { messages, loading, live } = this.state.chat;
        return Boolean(messages.length || loading || live);
    }

    /** A saved message without a reply, a card or an error after it: the user stopped the reply. */
    get isStopped() {
        const last = this.state.chat.messages.at(-1);
        return !this.isBusy && last?.role === "user" && Number.isInteger(last.id);
    }

    get canCompose() {
        return !this.isBusy && !this.isLocked && !this.isPaused;
    }

    get canSend() {
        const { draft, files, loading } = this.state.chat;
        return Boolean(draft.trim() || files.length) && this.canCompose && !loading;
    }

    /** The form waiting for the user's answers in the open chat, or null. */
    get pendingForm() {
        return this.waitingForm(this.state.chat);
    }

    get composerPlaceholder() {
        if (!this.state.connection.connected) {
            return _t("Connect an AI provider to start chatting");
        }
        if (this.isLocked) {
            return _t("Ask your administrator for access to start chatting");
        }
        return this.isPaused ? _t("The assistant is paused") : _t("Ask ERP Assistant");
    }

    get chatName() {
        const session = this.state.sessions.find(({ id }) => id === this.state.chat.id);
        return session ? session.name : _t("New chat");
    }

    /** The open chat's reply runs on the server without streaming here. */
    get followsRun() {
        return Boolean(this.isBusy && !this.state.chat.live.streamed);
    }

    /** The sidebar shows a running chat this page gets no events from. */
    get hasRunElsewhere() {
        return this.state.sessions.some(
            ({ id, running }) =>
                running && !this.state.chats.get(id)?.live?.streamed && !(this.followsRun && id === this.state.chat.id)
        );
    }

    async loadMoreSessions() {
        if (this.state.loadingSessions) {
            return;
        }
        this.state.loadingSessions = true;
        try {
            const known = new Set(this.state.sessions.map((session) => session.id));
            const page = await this.orm.call(MODEL, "get_chat_sessions", [this.state.sessions.length]);
            this.state.sessions = [...this.state.sessions, ...page.sessions.filter((session) => !known.has(session.id))];
            this.state.hasMoreSessions = page.has_more;
        } finally {
            this.state.loadingSessions = false;
        }
    }

    async restore(saved) {
        if (saved?.activeId) {
            try {
                await this.openSession(saved.activeId);
            } catch {
                // Deleted meanwhile (in another tab): openSession went back to a new chat.
            }
        }
        this.state.chat.draft = saved?.draft || "";
    }

    updateSession(id, values) {
        const session = this.state.sessions.find((known) => known.id === id);
        if (session) {
            Object.assign(session, values);
        }
    }

    forgetChat(id) {
        const chat = this.state.chats.get(id);
        if (chat) {
            this.releaseFiles(chat.files);
            this.state.chats.delete(id);
        }
    }

    removeSession(id) {
        this.state.sessions = this.state.sessions.filter((session) => session.id !== id);
    }

    async loadConnection() {
        this.state.connection = await this.orm.call("erp.assistant.connection", "get_status", []);
    }

    openSettings(section) {
        return this.action.doAction("erp_assistant.settings_page_action", { props: { section } });
    }

    newChat() {
        if (!this.state.chats.has(false)) {
            this.state.chats.set(false, makeChat());
        }
        this.state.chat = this.state.chats.get(false);
        this.state.sidebarOpen = false;
        this.composerRef.el?.focus();
    }

    async openSession(id) {
        this.state.sidebarOpen = false;
        if (id === this.state.chat.id) {
            return;
        }
        if (!this.state.chats.has(id)) {
            this.state.chats.set(id, makeChat(id));
        }
        this.state.chat = this.state.chats.get(id);
        const chat = this.state.chat;
        chat.loading = !chat.live;
        try {
            await this.loadChat(chat);
        } catch (error) {
            this.forgetChat(id);
            if (this.state.chat.id === id) {
                this.newChat();
            }
            throw error;
        } finally {
            chat.loading = false;
        }
    }

    async loadChat(chat, orm = this.orm) {
        this.showState(chat, await orm.call(MODEL, "get_chat_state", [chat.id]));
    }

    /** Shows a get_chat_state payload, unless a reply streams here: its events are ahead of it. */
    showState(chat, { messages, run }) {
        if (chat.live?.streamed) {
            return;
        }
        chat.messages = messages;
        chat.live = run ? { text: "", tool: run.tool || "", streamed: false, stopping: Boolean(chat.live?.stopping) } : null;
        this.updateSession(chat.id, { running: Boolean(run) });
    }

    /** Follows the replies this page doesn't stream: the open chat's, and the sidebar's running dots. */
    async poll() {
        if (this.polling) {
            return;
        }
        this.polling = true;
        const { chat, sessions } = this.state;
        try {
            if (this.followsRun) {
                await this.loadChat(chat, this.orm.silent);
            }
            if (this.hasRunElsewhere) {
                const page = await this.orm.silent.call(MODEL, "get_chat_sessions", [0, sessions.length]);
                const running = new Set(page.sessions.filter((s) => s.running).map((s) => s.id));
                for (const session of this.state.sessions) {
                    if (!this.state.chats.get(session.id)?.live?.streamed) {
                        session.running = running.has(session.id);
                    }
                }
            }
        } catch (error) {
            if (!(error instanceof ConnectionLostError)) {
                chat.live = chat.live?.streamed ? chat.live : null;
                throw error;
            }
        } finally {
            this.polling = false;
        }
    }

    async stop() {
        const chat = this.state.chat;
        if (!chat.id || !chat.live || chat.live.stopping) {
            return;
        }
        chat.live.stopping = true;
        let state;
        try {
            state = await this.orm.call(MODEL, "stop_run", [chat.id]);
        } catch (error) {
            if (chat.live) {
                chat.live.stopping = false;
            }
            throw error;
        }
        if (!state.run) {
            chat.live = null;
            this.showState(chat, state);
        }
    }

    async decide(action, approved) {
        if (this.state.deciding) {
            return;
        }
        const chat = this.state.chat;
        this.state.deciding = { id: action.id, choice: approved ? "approve" : "cancel" };
        try {
            await this.orm.call("erp.assistant.action", "decide_action", [action.id, approved]);
        } finally {
            this.state.deciding = null;
        }
        await this.resume(chat);
    }

    undo(action) {
        const chat = this.state.chat;
        this.dialog.add(ConfirmationDialog, {
            title: _t("Undo this change?"),
            body: _t('"%s" will be reversed in Odoo.', action.summary),
            confirmLabel: _t("Undo change"),
            confirm: async () => {
                this.state.deciding = { id: action.id, choice: "undo" };
                try {
                    await this.orm.call("erp.assistant.action", "undo_action", [action.id]);
                } finally {
                    this.state.deciding = null;
                }
                await this.loadChat(chat);
            },
            cancelLabel: _t("Keep it"),
            cancel: () => {},
        });
    }

    isDeciding(action, choice) {
        return this.state.deciding?.id === action.id && this.state.deciding.choice === choice;
    }

    /** What the card warns about before the change is approved, or null. */
    riskNotice(action) {
        if (action.operation === "delete") {
            return { level: "external", text: _t("This deletes the record for good. It can't be undone.") };
        }
        if (action.risk === "external") {
            return { level: "external", text: _t("This leaves Odoo or can't be undone. Check it before you approve.") };
        }
        if (action.risk === "commit") {
            return { level: "commit", text: _t("This takes effect in your business as soon as you approve.") };
        }
        return null;
    }

    doneLabel(action) {
        return DONE_LABELS[action.operation];
    }

    planProgress(plan) {
        const done = plan.steps.filter((step) => step.state === "done").length;
        return {
            label: _t("%s of %s done", done, plan.steps.length),
            percent: Math.round((100 * done) / plan.steps.length),
        };
    }

    accessLevel(level) {
        return ACCESS_LEVELS[level];
    }

    isAccessAllowed(card) {
        return ACCESS_ORDER.indexOf(card.level) >= ACCESS_ORDER.indexOf(card.requested);
    }

    /** The level just below the requested one, when it still adds something. */
    lowerLevel(card) {
        const index = ACCESS_ORDER.indexOf(card.requested) - 1;
        return index > ACCESS_ORDER.indexOf(card.level) ? ACCESS_ORDER[index] : null;
    }

    async allowApp(card, level) {
        if (this.state.allowing) {
            return;
        }
        const chat = this.state.chat;
        this.state.allowing = card.id;
        try {
            await this.orm.call("erp.assistant.access", "allow_app", [card.app, level, chat.id]);
        } finally {
            this.state.allowing = null;
        }
        await this.resume(chat);
    }

    waitingForm(chat) {
        return chat.messages.find(({ role, form }) => role === "form" && form.state === "pending")?.form || null;
    }

    openForm(form) {
        const chat = this.state.chat;
        if (!this.formAnswers.has(form.id)) {
            this.formAnswers.set(form.id, startAnswers(form.questions));
        }
        this.dialog.add(AskForm, {
            form,
            answers: this.formAnswers.get(form.id),
            submit: async (answers, allow) => {
                try {
                    await this.orm.call("erp.assistant.form", "submit_form", [form.id, answers, allow]);
                } catch (error) {
                    await this.loadChat(chat);
                    if (this.waitingForm(chat)?.id === form.id) {
                        throw error;
                    }
                    // Answered or skipped in another tab: the chat now shows that.
                    this.notification.add(_t("This form was already answered or skipped."), { type: "warning" });
                    return;
                }
                // Not awaited: the dialog closes now, and the reply shows in the chat.
                this.resume(chat);
            },
        });
    }

    /** The assistant carries on after a decision on one of its cards. */
    async resume(chat) {
        await this.loadChat(chat);
        if (chat.live || this.isPaused || this.waitingForm(chat)) {
            return;
        }
        const { result, failure } = await this.stream(chat, "", []);
        if (result) {
            this.showResult(chat, result);
        } else if (failure) {
            await this.recover(chat, failure);
        }
    }

    /** Downloads the chat as a Markdown file. */
    async exportSession(session) {
        try {
            await download({ url: EXPORT_URL, data: { conversation_id: session.id } });
        } catch (error) {
            if (error instanceof ConnectionLostError) {
                throw error;
            }
            this.notification.add(_t("This chat could not be exported. Reload the page and try again."), { type: "danger" });
        }
    }

    deleteSession(session) {
        this.dialog.add(ConfirmationDialog, {
            title: _t("Delete chat?"),
            body: _t('"%s" and all its messages will be permanently deleted.', session.name),
            confirmLabel: _t("Delete"),
            confirmClass: "btn-danger",
            confirm: async () => {
                await this.orm.unlink(MODEL, [session.id]);
                if (session.id === this.state.chat.id) {
                    this.newChat();
                }
                this.forgetChat(session.id);
                this.removeSession(session.id);
            },
            cancel: () => {},
        });
    }

    async send(text = this.state.chat.draft) {
        const chat = this.state.chat;
        const files = chat.files;
        text = text.trim();
        if ((!text && !files.length) || !this.canCompose || chat.loading) {
            return;
        }
        const previousMessages = chat.messages;
        const isNew = !chat.id;
        chat.draft = "";
        chat.files = [];
        chat.messages = [...previousMessages, { id: `pending-${Date.now()}`, role: "user", content: text, files }];
        const { result, failure } = await this.stream(chat, text, files);
        if (!failure) {
            this.releaseFiles(files);
            if (result) {
                this.showResult(chat, result);
            }
            return;
        }
        if (await this.recover(chat, failure, previousMessages.length)) {
            this.releaseFiles(files);
            return;
        }
        // Nothing was saved, so the message goes back in the composer, above what was typed since.
        chat.messages = previousMessages;
        let target = chat;
        if (isNew) {
            this.removeSession(chat.id);
            this.state.chats.delete(chat.id);
            chat.id = false;
            target = this.state.chats.get(false) || chat;
            this.state.chats.set(false, target);
            if (this.state.chat === chat) {
                this.state.chat = target;
            }
        }
        target.draft = [text, target.draft].filter(Boolean).join("\n");
        target.files = [...files, ...target.files];
    }

    /**
     * After a reply failed: tells the user, and shows the chat as the server has it.
     * Returns whether the server kept the user's message.
     */
    async recover(chat, failure, sentAfter = -1) {
        this.loadConnection();
        let saved = failure.saved;
        if (chat.id && saved !== false) {
            try {
                const state = await this.orm.silent.call(MODEL, "get_chat_state", [chat.id]);
                // A broken connection says nothing about the message: look for it in the chat.
                saved = saved || Boolean(state.run) || state.messages.length > sentAfter;
                if (saved) {
                    this.showState(chat, state);
                }
            } catch {
                // Unreachable, or a new chat that was not saved.
            }
        }
        if (!chat.live && !(saved && chat.messages.at(-1)?.role === "error")) {
            this.notification.add(failure.message, { type: "danger" });
        }
        return Boolean(saved);
    }

    /**
     * Streams one turn into ``chat.live``; returns ``{result}``, the saved chat, or
     * ``{failure: {message, saved}}``, or neither when the user stopped the reply.
     */
    async stream(chat, text, files) {
        const live = { text: "", tool: "", streamed: true, stopping: false };
        chat.live = live;
        const liveChat = chat.live;
        this.updateSession(chat.id, { running: true });
        let result = null;
        let failure = { message: _t("The reply was interrupted. Please try again.") };
        try {
            const response = await fetch(STREAM_URL, { method: "POST", body: this.streamForm(chat, text, files) });
            if (!response.ok || !response.headers.get("Content-Type")?.includes("ndjson")) {
                throw new Error("Unexpected response");
            }
            await readEvents(response, (event) => {
                if (event.type === "done") {
                    result = event;
                } else if (event.type === "error") {
                    failure = { message: event.message, saved: Boolean(event.saved) };
                } else {
                    this.onStreamEvent(chat, liveChat, event);
                }
            });
        } catch {
            failure = { message: _t("Could not reach the server. Reload the page and try again.") };
        }
        if (toRaw(chat).live !== live) {
            return {};
        }
        chat.live = null;
        this.updateSession(chat.id, { running: false });
        return result ? { result } : { failure };
    }

    showResult(chat, result) {
        // A long reply goes on in the background after its stream ends.
        this.showState(chat, { messages: result.messages, run: result.session.running });
        this.state.sessions = [result.session, ...this.state.sessions.filter((s) => s.id !== result.session.id)];
    }

    streamForm(chat, text, files) {
        const form = new FormData();
        form.append("csrf_token", odoo.csrf_token);
        form.append("text", text);
        for (const { file } of files) {
            form.append("files", file);
        }
        form.append("conversation_id", chat.id || "");
        form.append("allowed_company_ids", JSON.stringify(this.user.context.allowed_company_ids || []));
        return form;
    }

    onStreamEvent(chat, live, event) {
        if (event.type === "session") {
            const { session } = event;
            if (!chat.id) {
                chat.id = session.id;
                this.state.chats.delete(false);
                this.state.chats.set(session.id, chat);
            }
            session.running = true;
            if (this.state.sessions.some(({ id }) => id === session.id)) {
                this.updateSession(session.id, session);
            } else {
                this.state.sessions = [session, ...this.state.sessions];
            }
        } else if (event.type === "text") {
            // Text after a tool call is a new paragraph of the same reply.
            if (live.tool && live.text) {
                live.text = live.text.trimEnd() + "\n\n";
            }
            live.tool = "";
            live.text += event.text;
        } else if (event.type === "tool") {
            live.tool = event.name;
        }
    }

    addFiles(fileList) {
        if (!this.canCompose) {
            return;
        }
        const chat = this.state.chat;
        const added = [];
        for (const file of fileList) {
            const kind = fileKind(file);
            if (!kind) {
                this.notification.add(
                    _t("%s can't be read. Attach images (PNG, JPEG, GIF, WebP), PDFs or text files such as TXT or CSV.", file.name),
                    { type: "warning" }
                );
            } else if (file.size > MAX_FILE_MB * 1024 * 1024) {
                this.notification.add(_t("%s is larger than %s MB.", file.name, MAX_FILE_MB), { type: "warning" });
            } else if (!file.size) {
                this.notification.add(_t("%s is empty.", file.name), { type: "warning" });
            } else if (chat.files.length + added.length >= MAX_FILES) {
                this.notification.add(_t("Attach at most %s files to one message.", MAX_FILES), { type: "warning" });
                break;
            } else {
                const src = kind === "image" ? URL.createObjectURL(file) : null;
                added.push({ key: this.nextFileKey++, file, name: file.name, kind, src });
            }
        }
        chat.files = [...chat.files, ...added];
        this.composerRef.el?.focus();
    }

    removeFile(pending) {
        this.releaseFiles([pending]);
        this.state.chat.files = this.state.chat.files.filter((file) => file.key !== pending.key);
        this.composerRef.el?.focus();
    }

    releaseFiles(files) {
        for (const file of files) {
            if (file.src) {
                URL.revokeObjectURL(file.src);
            }
        }
    }

    /**
     * How a file chip shows a file: one picked in the composer already is a view;
     * a sent one ({id, name, mimetype}) is served by Odoo.
     */
    fileView(file) {
        if (!file.mimetype) {
            return file;
        }
        const kind = file.mimetype.startsWith("image/") ? "image" : file.mimetype === "application/pdf" ? "pdf" : "text";
        return {
            name: file.name,
            kind,
            src: kind === "image" ? `/web/image/${file.id}` : null,
            href: `/web/content/${file.id}`,
        };
    }

    openFilePicker() {
        this.fileInputRef.el?.click();
    }

    onFilesPicked(ev) {
        this.addFiles(ev.target.files);
        ev.target.value = "";
    }

    onComposerPaste(ev) {
        if (ev.clipboardData?.files.length) {
            ev.preventDefault();
            this.addFiles(ev.clipboardData.files);
        }
    }

    hasDraggedFiles(ev) {
        return ev.dataTransfer?.types.includes("Files") && this.canCompose;
    }

    onDragOver(ev) {
        if (this.hasDraggedFiles(ev)) {
            ev.preventDefault();
            this.state.dragging = true;
        }
    }

    onDragLeave(ev) {
        if (!ev.currentTarget.contains(ev.relatedTarget)) {
            this.state.dragging = false;
        }
    }

    onDrop(ev) {
        this.state.dragging = false;
        if (this.hasDraggedFiles(ev)) {
            ev.preventDefault();
            this.addFiles(ev.dataTransfer.files);
        }
    }

    onSidebarKeydown(ev) {
        if (ev.key === "Escape") {
            this.state.sidebarOpen = false;
        }
    }

    toolLabel(name) {
        const words = name.replace(/_/g, " ");
        return words.charAt(0).toUpperCase() + words.slice(1);
    }

    onComposerKeydown(ev) {
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
            ev.preventDefault();
            this.send();
        }
    }

    resizeComposer() {
        const textarea = this.composerRef.el;
        if (textarea) {
            textarea.style.height = "auto";
            textarea.style.height = `${Math.min(textarea.scrollHeight, MAX_COMPOSER_HEIGHT)}px`;
        }
    }
}

registry.category("actions").add("erp_assistant.chat", ChatAction);
