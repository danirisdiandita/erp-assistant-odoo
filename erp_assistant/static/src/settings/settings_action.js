/** @odoo-module **/

import { Component, onWillStart, useEffect, useState } from "@odoo/owl";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { _lt, _t } from "@web/core/l10n/translation";
import { RPCError } from "@web/core/network/rpc_service";
import { MultiRecordSelector } from "@web/core/record_selectors/multi_record_selector";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { formatFloat, formatInteger } from "@web/views/fields/formatters";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";
import { useSetupAction } from "@web/webclient/actions/action_hook";

export const PROVIDER_TABS = [
    {
        id: "openrouter",
        label: _lt("OpenRouter"),
        provider: "openrouter",
        modelRequired: true,
        modelPlaceholder: _lt("Model ID from openrouter.ai/models"),
    },
    {
        id: "claude",
        label: _lt("Claude"),
        provider: "anthropic",
        modelRequired: false,
        modelPlaceholder: _lt("claude-opus-5-5 (default)"),
        models: [
            { id: "", label: _lt("Claude Opus 5.5 (default)") },
            { id: "claude-sonnet-5-5", label: _lt("Claude Sonnet 5.5") },
            { id: "claude-haiku-5-5", label: _lt("Claude Haiku 5.5") },
            { id: "claude-fable-5-2", label: _lt("Claude Fable 5.2") },
        ],
    },
    {
        id: "chatgpt",
        label: _lt("ChatGPT"),
        provider: "openai",
        modelRequired: true,
        modelPlaceholder: _lt("Model ID, e.g. from platform.openai.com/docs/models"),
    },
];

export const AUDIENCES = [
    { id: "me", label: _lt("Only me") },
    { id: "everyone", label: _lt("Everyone") },
    { id: "members", label: _lt("Selected people") },
];

// The sidebar's pages, and the parts of the saved settings each one edits.
export const SECTIONS = [
    { id: "provider", label: _lt("AI provider"), icon: "fa-plug", parts: ["connection", "audience"] },
    { id: "apps", label: _lt("App access"), icon: "fa-th-large", parts: ["app_access"] },
    { id: "usage", label: _lt("Usage"), icon: "fa-bar-chart", parts: ["limits", "prices"] },
    { id: "safety", label: _lt("Pause and activity"), icon: "fa-shield", parts: [] },
];

export const LEVELS = [
    {
        id: "off",
        label: _lt("Off"),
        buttonClass: "btn-outline-secondary",
        hint: _lt("The assistant can't see or change the app's records."),
    },
    { id: "read", label: _lt("Read"), buttonClass: "btn-outline-primary", hint: _lt("Search and read records.") },
    {
        id: "draft",
        label: _lt("Drafts"),
        buttonClass: "btn-outline-warning",
        hint: _lt("Also propose new records and edits to drafts."),
    },
    {
        id: "act",
        label: _lt("Act"),
        buttonClass: "btn-outline-danger",
        hint: _lt("Also propose to confirm, post, send, cancel and delete, and to edit records that aren't drafts."),
    },
];

// The number fields of the Usage section: the setting they belong to and their key in it.
export const LIMITS = [
    {
        part: "limits",
        name: "user_daily_tokens",
        label: _lt("Per person, per day"),
        unit: _lt("tokens"),
        hint: _lt("Someone who reaches it can chat again the next day."),
    },
    {
        part: "limits",
        name: "company_monthly_tokens",
        label: _lt("Whole company, per month"),
        unit: _lt("tokens"),
        hint: _lt("Once it is reached, nobody gets replies until next month."),
    },
];
export const PRICES = [
    { part: "prices", name: "input", label: _lt("Input"), unit: _lt("USD per million tokens") },
    { part: "prices", name: "output", label: _lt("Output"), unit: _lt("USD per million tokens") },
];

/**
 * ERP Assistant settings: AI provider, who can use it, app access and usage limits, saved
 * together. Pausing takes effect at once.
 *
 * The sidebar switches between sections; edits in all of them are kept until saved. The page
 * keeps a snapshot of each part as loaded; Save sends only the parts that differ from
 * it, and leaving with unsaved parts asks first.
 */
export class SettingsAction extends Component {
    static template = "erp_assistant.SettingsAction";
    static components = { MultiRecordSelector };
    static props = { ...standardActionServiceProps, section: { type: String, optional: true } };

    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.dialog = useService("dialog");
        this.user = useService("user");
        this.action = useService("action");
        this.menus = useService("menu");
        this.sections = SECTIONS;
        this.tabs = PROVIDER_TABS;
        this.audiences = AUDIENCES;
        this.levels = LEVELS;
        this.limitFields = LIMITS;
        this.priceFields = PRICES;
        this.userDomain = [["share", "=", false]];
        this.state = useState({
            section: this.props.state?.section || this.props.section || SECTIONS[0].id,
            settings: null,
            // This month's figures, loaded when their section opens.
            usage: null,
            paused: false,
            apps: [],
            form: null,
            saving: false,
            error: "",
        });
        onWillStart(() => this.load());
        useEffect(
            (section, _settings) => {
                if (section === "usage") {
                    this.loadUsage();
                }
            },
            // Saved prices change the costs.
            () => [this.state.section, this.state.settings]
        );
        useSetupAction({
            beforeLeave: () => this.confirmLeave(),
            getLocalState: () => ({ section: this.state.section }),
        });
    }

    async load() {
        const [settings, apps, status] = await Promise.all([
            this.orm.call("erp.assistant.connection", "get_settings", []),
            this.orm.call("erp.assistant.access", "get_app_access", []),
            this.orm.call("erp.assistant.connection", "get_status", []),
        ]);
        this.state.settings = settings;
        this.state.apps = apps;
        this.state.paused = Boolean(status.paused);
        this.reset();
    }

    async loadUsage() {
        this.state.usage = await this.orm.call("erp.assistant.usage", "get_summary", []);
    }

    reset() {
        const { settings, apps } = this.state;
        const current = PROVIDER_TABS.find((tab) => tab.provider === settings.provider);
        const { mode, user_ids } = settings.audience;
        const onlyMe = mode === "members" && user_ids.length === 1 && user_ids[0] === this.user.userId;
        this.state.form = {
            tabId: (current || PROVIDER_TABS[0]).id,
            // One key and model per tab, so switching tabs keeps what was typed.
            keys: Object.fromEntries(PROVIDER_TABS.map((tab) => [tab.id, ""])),
            models: Object.fromEntries(PROVIDER_TABS.map((tab) => [tab.id, tab === current ? settings.model : ""])),
            audience: onlyMe ? "me" : mode,
            members: mode === "members" ? [...user_ids] : [],
            levels: Object.fromEntries(apps.map((app) => [app.module, app.level])),
            // As typed; empty means no limit, or a price that isn't known.
            numbers: Object.fromEntries(
                [...LIMITS, ...PRICES].map(({ part, name }) => [name, String(settings[part]?.[name] || "")])
            ),
        };
        this.state.error = "";
        this.saved = this.serialize(this.parts());
    }

    get section() {
        return SECTIONS.find((section) => section.id === this.state.section);
    }

    isSectionDirty(section) {
        const changes = this.changes();
        return section.parts.some((part) => part in changes);
    }

    /** The app's own top menu, if the user can see one (Skills, say, lives inside Employees). */
    appMenu(app) {
        return this.menus.getApps().find((menu) => menu.xmlid?.split(".")[0] === app.module);
    }

    appUrl(menu) {
        return `/web#menu_id=${menu.id}&action=${menu.actionID}`;
    }

    openApp(ev, menu) {
        if (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.button === 1) {
            return; // Let the browser open the link in a new tab or window.
        }
        ev.preventDefault();
        this.menus.selectMenu(menu);
    }

    goBack() {
        if (this.env.config.breadcrumbs.length > 1) {
            this.env.config.historyBack();
        } else {
            this.action.doAction("erp_assistant.conversation_action_chat", { clearBreadcrumbs: true });
        }
    }

    get tab() {
        return PROVIDER_TABS.find((tab) => tab.id === this.state.form.tabId);
    }

    isCurrent(tab) {
        return tab.provider === this.state.settings.provider;
    }

    get hasKey() {
        return Boolean(this.state.settings.has_key[this.tab.provider]);
    }

    get modelOptions() {
        const { models } = this.tab;
        const model = this.state.form.models[this.tab.id];
        return models.some((option) => option.id === model) ? models : [...models, { id: model, label: model }];
    }

    parts() {
        const { form } = this.state;
        const audience =
            form.audience === "everyone"
                ? { mode: "everyone", user_ids: [] }
                : { mode: "members", user_ids: form.audience === "me" ? [this.user.userId] : form.members };
        return {
            connection: { provider: this.tab.provider, api_key: form.keys[this.tab.id], model: form.models[this.tab.id] },
            audience,
            app_access: { ...form.levels },
            limits: this.numbers(LIMITS),
            prices: this.numbers(PRICES),
        };
    }

    numbers(numberFields) {
        return Object.fromEntries(numberFields.map(({ name }) => [name, Number(this.state.form.numbers[name] || 0)]));
    }

    isNumberValid({ part, name }) {
        const value = Number(this.state.form.numbers[name] || 0);
        return value >= 0 && (part === "limits" ? Number.isSafeInteger(value) : Number.isFinite(value));
    }

    formatTokens(tokens) {
        return formatInteger(tokens);
    }

    formatCost(cost) {
        return _t("$%s", formatFloat(cost, { digits: [16, 2] }));
    }

    togglePause() {
        const paused = !this.state.paused;
        this.dialog.add(ConfirmationDialog, {
            title: paused ? _t("Pause the assistant?") : _t("Resume the assistant?"),
            body: paused
                ? _t("Replies stop and no change is written, for everyone, until you resume it. Chats stay readable.")
                : _t("Everyone who can use the assistant can chat and approve changes again."),
            confirmLabel: paused ? _t("Pause") : _t("Resume"),
            confirmClass: paused ? "btn-danger" : "btn-primary",
            confirm: async () => {
                const status = await this.orm.call("erp.assistant.connection", "set_paused", [paused]);
                this.state.paused = status.paused;
            },
            cancel: () => {},
        });
    }

    openActivityLog() {
        return this.action.doAction("erp_assistant.audit_log_action");
    }

    serialize(parts) {
        return Object.fromEntries(Object.entries(parts).map(([name, value]) => [name, JSON.stringify(value)]));
    }

    changes() {
        const parts = this.parts();
        const now = this.serialize(parts);
        return Object.fromEntries(Object.keys(parts).filter((name) => now[name] !== this.saved[name]).map((name) => [name, parts[name]]));
    }

    get isDirty() {
        return Object.keys(this.changes()).length > 0;
    }

    get canSave() {
        const changes = this.changes();
        const { connection, audience } = changes;
        if (!Object.keys(changes).length || this.state.saving) {
            return false;
        }
        if (connection) {
            const keyOk = Boolean(connection.api_key.trim()) || this.hasKey;
            const modelOk = !this.tab.modelRequired || Boolean(connection.model.trim());
            if (!keyOk || !modelOk) {
                return false;
            }
        }
        if (![...LIMITS, ...PRICES].every((field) => this.isNumberValid(field))) {
            return false;
        }
        return !audience || audience.mode === "everyone" || audience.user_ids.length > 0;
    }

    async save() {
        if (!this.canSave) {
            return false;
        }
        this.state.saving = true;
        this.state.error = "";
        try {
            await this.orm.call("erp.assistant.connection", "save_settings", [this.changes()]);
        } catch (error) {
            if (!(error instanceof RPCError)) {
                throw error;
            }
            this.state.error = error.data?.message || error.message;
            return false;
        } finally {
            this.state.saving = false;
        }
        await this.load();
        this.notification.add(_t("Settings saved."), { type: "success" });
        return true;
    }

    confirmLeave() {
        if (!this.isDirty) {
            return true;
        }
        return new Promise((resolve) => {
            this.dialog.add(ConfirmationDialog, {
                title: _t("Save changes?"),
                body: _t("You changed the ERP Assistant settings but haven't saved them."),
                confirmLabel: _t("Save"),
                confirm: async () => resolve(await this.save()),
                cancelLabel: _t("Discard"),
                cancel: () => resolve(true),
                dismiss: () => resolve(false),
            });
        });
    }

    modelCount(app) {
        return app.models === 1 ? _t("1 model") : _t("%s models", app.models);
    }
}

registry.category("actions").add("erp_assistant.settings", SettingsAction);
