/** @odoo-module **/

import { finalAnswer, isMissing, neededLevel, startAnswers } from "@erp_assistant/chat/ask_form";

const question = (key, values) => ({
    key, type: "choice", required: true, options: [{ label: "Draft", level: "draft" }, { label: "Confirm", level: "act" }],
    answer: { selected: [], text: "" }, ...values,
});

QUnit.module("erp_assistant", {}, () => {
    QUnit.module("form");

    QUnit.test("a known text that is no option opens as a typed answer", (assert) => {
        const answers = startAnswers([
            question("known", { answer: { selected: [], text: "Azure" } }),
            question("empty"),
            question("typed", { type: "text", options: [] }),
        ]);
        assert.deepEqual([answers.known.other, answers.empty.other, answers.typed.other], [true, false, true]);
    });

    QUnit.test("a text left behind an option isn't sent, and spaces are no answer", (assert) => {
        assert.deepEqual(finalAnswer({ selected: [1], text: "Azure", other: false }), { selected: [1], text: "" });
        assert.ok(isMissing(question("a"), { selected: [], text: "  ", other: true }));
        assert.notOk(isMissing(question("a", { required: false }), { selected: [], text: "", other: false }));
    });

    QUnit.test("access is only asked for when the answers need more than is given", (assert) => {
        const form = (granted) => ({ access: { level: "draft", granted }, questions: [question("a")] });
        const picked = (number) => ({ a: { selected: [number], text: "", other: false } });
        assert.strictEqual(neededLevel(form("draft"), picked(0)), false);
        assert.strictEqual(neededLevel(form("draft"), picked(1)), "act");
        assert.strictEqual(neededLevel(form("off"), picked(0)), "draft");
        assert.strictEqual(neededLevel({ ...form("off"), access: false }, picked(1)), false);
    });
});
