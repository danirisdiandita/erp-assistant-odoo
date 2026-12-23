import { describe, expect, test } from "@odoo/hoot";
import { finalAnswer, isMissing, neededLevel, startAnswers } from "@erp_assistant/chat/ask_form";

const question = (key, values) => ({
    key, type: "choice", required: true, options: [{ label: "Draft", level: "draft" }, { label: "Confirm", level: "act" }],
    answer: { selected: [], text: "" }, ...values,
});

describe("form", () => {
    test("a known text that is no option opens as a typed answer", () => {
        const answers = startAnswers([
            question("known", { answer: { selected: [], text: "Azure" } }),
            question("empty"),
            question("typed", { type: "text", options: [] }),
        ]);
        expect([answers.known.other, answers.empty.other, answers.typed.other]).toEqual([true, false, true]);
    });

    test("a text left behind an option isn't sent, and spaces are no answer", () => {
        expect(finalAnswer({ selected: [1], text: "Azure", other: false })).toEqual({ selected: [1], text: "" });
        expect(isMissing(question("a"), { selected: [], text: "  ", other: true })).toBe(true);
        expect(isMissing(question("a", { required: false }), { selected: [], text: "", other: false })).toBe(false);
    });

    test("access is only asked for when the answers need more than is given", () => {
        const form = (granted) => ({ access: { level: "draft", granted }, questions: [question("a")] });
        const picked = (number) => ({ a: { selected: [number], text: "", other: false } });
        expect(neededLevel(form("draft"), picked(0))).toBe(false);
        expect(neededLevel(form("draft"), picked(1))).toBe("act");
        expect(neededLevel(form("off"), picked(0))).toBe("draft");
        expect(neededLevel({ ...form("off"), access: false }, picked(1))).toBe(false);
    });
});
