/** @odoo-module **/

import { Component, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { Dialog } from "@web/core/dialog/dialog";

const LEVELS = ["off", "read", "draft", "act"];

/** The answers a form opens with. `other` means the user types an answer instead of an option. */
export function startAnswers(questions) {
    return Object.fromEntries(
        questions.map(({ key, answer, options }) => [
            key,
            { selected: [...answer.selected], text: answer.text, other: Boolean(answer.text) || !options.length },
        ])
    );
}

/** An answer as the server takes it: what the user can see, not a text hidden behind an option. */
export function finalAnswer({ selected, text, other }) {
    return { selected, text: other ? text.trim() : "" };
}

export function isMissing(question, answer) {
    const { selected, text } = finalAnswer(answer);
    return question.required && !selected.length && !text;
}

/** The App access the answers need and the assistant doesn't have, or false. Mirrors _needed_level. */
export function neededLevel({ access, questions }, answers) {
    if (!access) {
        return false;
    }
    const chosen = questions.flatMap(({ key, options }) => answers[key].selected.map((number) => options[number].level));
    const needed = Math.max(...[access.level, ...chosen].map((level) => LEVELS.indexOf(level || "off")));
    return needed > LEVELS.indexOf(access.granted) ? LEVELS[needed] : false;
}

/** The dialog in which the user answers everything the assistant needs for a job. */
export class AskForm extends Component {
    static template = "erp_assistant.AskForm";
    static components = { Dialog };
    static props = { form: Object, answers: Object, submit: Function, close: Function };

    setup() {
        this.answers = useState(this.props.answers);
        this.state = useState({ checked: false, sending: false });
        this.body = useRef("body");
    }

    get allow() {
        return neededLevel(this.props.form, this.answers);
    }

    get allowText() {
        const { name } = this.props.form.access;
        return {
            read: _t("This also lets the assistant read records in %s.", name),
            draft: _t("This also lets the assistant read records and propose drafts in %s.", name),
            act: _t("This also lets the assistant propose to confirm, send and delete in %s.", name),
        }[this.allow];
    }

    isMissing(question) {
        return this.state.checked && isMissing(question, this.answers[question.key]);
    }

    pick(question, number) {
        const answer = this.answers[question.key];
        if (question.type === "choice") {
            answer.selected = [number];
            answer.other = false;
        } else if (answer.selected.includes(number)) {
            answer.selected = answer.selected.filter((picked) => picked !== number);
        } else {
            answer.selected = [...answer.selected, number];
        }
    }

    pickOther(question) {
        const answer = this.answers[question.key];
        if (question.type === "choice") {
            answer.selected = [];
            answer.other = true;
        } else {
            answer.other = !answer.other;
        }
    }

    async submit() {
        const { questions } = this.props.form;
        this.state.checked = true;
        const missing = questions.findIndex((question) => isMissing(question, this.answers[question.key]));
        if (missing >= 0) {
            const group = this.body.el.querySelectorAll(".o_erp_assistant_question")[missing];
            group.scrollIntoView({ block: "nearest" });
            group.querySelector("input[type=text], textarea, input")?.focus();
            return;
        }
        this.state.sending = true;
        try {
            await this.props.submit(
                Object.fromEntries(questions.map(({ key }) => [key, finalAnswer(this.answers[key])])),
                this.allow
            );
        } finally {
            this.state.sending = false;
        }
        this.props.close();
    }
}
