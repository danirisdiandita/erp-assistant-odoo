/** @odoo-module **/

import { toSegments } from "@erp_assistant/chat/segments";

QUnit.module("erp_assistant", {}, () => {
    QUnit.module("toSegments");

    QUnit.test("plain text is a single text segment", (assert) => {
        assert.deepEqual(toSegments("Hello, no links here."), [
            { type: "text", value: "Hello, no links here." },
        ]);
    });

    QUnit.test("an https URL mid-sentence becomes a link", (assert) => {
        assert.deepEqual(toSegments("See https://example.com/a?b=1 for details"), [
            { type: "text", value: "See " },
            { type: "link", value: "https://example.com/a?b=1", href: "https://example.com/a?b=1" },
            { type: "text", value: " for details" },
        ]);
    });

    QUnit.test("a relative record URL keeps its trailing period as text", (assert) => {
        const url = "/web#id=5&model=account.move&view_type=form";
        assert.deepEqual(toSegments(`Draft invoice: ${url}.`), [
            { type: "text", value: "Draft invoice: " },
            { type: "link", value: url, href: url },
            { type: "text", value: "." },
        ]);
    });

    QUnit.test("two URLs become two links", (assert) => {
        assert.deepEqual(toSegments("/odoo/action-1/7 and (http://a.test/x)"), [
            { type: "link", value: "/odoo/action-1/7", href: "/odoo/action-1/7" },
            { type: "text", value: " and (" },
            { type: "link", value: "http://a.test/x", href: "http://a.test/x" },
            { type: "text", value: ")" },
        ]);
    });

    QUnit.test("markup stays text", (assert) => {
        assert.deepEqual(toSegments("<script>alert(1)</script>"), [
            { type: "text", value: "<script>alert(1)</script>" },
        ]);
    });
});
