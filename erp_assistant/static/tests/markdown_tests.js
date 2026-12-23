/** @odoo-module **/

import { Markdown, parseInline, parseMarkdown, safeHref } from "@erp_assistant/chat/markdown";
import { getFixture, mount } from "@web/../tests/helpers/utils";

const text = (value) => ({ type: "text", value });
const paragraph = (...content) => ({ type: "paragraph", content });

/** All the text a reader sees in the blocks, without the structure. */
function visible(nodes) {
    return JSON.stringify(nodes, (key, value) => (key === "href" ? undefined : value))
        .match(/"value":"(?:[^"\\]|\\.)*"/g)
        ?.map((match) => JSON.parse(match.slice(8)))
        .join("|");
}

QUnit.module("erp_assistant", {}, () => {
    QUnit.module("markdown");

    QUnit.test("bold, italic, code and links nest in text", (assert) => {
        assert.deepEqual(parseInline("Total **[S1](/web#id=1) is *late***, see `a*b*`"), [
            text("Total "),
            {
                type: "strong",
                content: [
                    { type: "link", value: "S1", href: "/web#id=1" },
                    text(" is "),
                    { type: "em", content: [text("late")] },
                ],
            },
            text(", see "),
            { type: "code", value: "a*b*" },
        ]);
    });

    QUnit.test("technical names and sums keep their characters", (assert) => {
        const value = "sale_order_line has 5*3*2 or 2 * 3 units";
        assert.deepEqual(parseInline(value), [text(value)]);
    });

    QUnit.test("a bare URL is a link, whatever characters it holds", (assert) => {
        const url = "/web#id=5&model=account.move&view_type=form";
        assert.deepEqual(parseInline(`Draft: ${url}.`), [
            text("Draft: "),
            { type: "link", value: url, href: url },
            text("."),
        ]);
    });

    QUnit.test("only web pages and this server's pages are links", (assert) => {
        for (const href of ["https://a.test/x", "http://a.test", "/web#id=1", "/odoo/sales/7"]) {
            assert.strictEqual(safeHref(href), href);
        }
        for (const href of ["javascript:alert(1)", "data:text/html,x", "//evil.test", "/\\evil.test", "/\t/evil.test", "x"]) {
            assert.strictEqual(safeHref(href), null, href);
        }
        assert.deepEqual(parseInline("[Open](javascript:alert(1))"), [text("Open")]);
    });

    QUnit.test("lists nest and keep their numbers", (assert) => {
        assert.deepEqual(parseMarkdown("3. One\n   - a\n   - b\n\n4. Two\nAfter"), [
            {
                type: "list",
                ordered: true,
                start: 3,
                items: [
                    [
                        paragraph(text("One")),
                        {
                            type: "list",
                            ordered: false,
                            start: 1,
                            items: [[paragraph(text("a"))], [paragraph(text("b"))]],
                        },
                    ],
                    [paragraph(text("Two"))],
                ],
            },
            paragraph(text("After")),
        ]);
    });

    QUnit.test("a table fills missing cells and puts amounts on the right", (assert) => {
        const [table] = parseMarkdown("| Order | Total |\n|---|---|\n| S1 | $ 1,200.00 |\n| S2 |");
        assert.deepEqual(table.align, ["start", "end"]);
        assert.deepEqual(table.rows, [
            [[text("S1")], [text("$ 1,200.00")]],
            [[text("S2")], []],
        ]);
    });

    QUnit.test("code blocks keep their text as it is", (assert) => {
        assert.deepEqual(parseMarkdown("```py\nif **a**:\n    b\n```"), [{ type: "code", value: "if **a**:\n    b" }]);
    });

    QUnit.test("half a reply never shows markers", (assert) => {
        const reply =
            "The **two orders** are *late*, see [S1](/web#id=1):\n\n| Order | Total |\n|---|---:|\n| **S1** | 5 |\n\n" +
            "- one `x`\n- two\n\n1. first\n\n```\ncode\n```\nDone **now**";
        for (let length = 1; length <= reply.length; length++) {
            const shown = visible(parseMarkdown(reply.slice(0, length), { streaming: true })) || "";
            if (/\*|`|\[|\]|\(|---/.test(shown) || shown.includes("||")) {
                assert.ok(false, `after ${JSON.stringify(reply.slice(0, length))}: ${shown}`);
            }
        }
        const types = (length) => parseMarkdown(reply.slice(0, length), { streaming: true }).map(({ type }) => type);
        assert.deepEqual(types(reply.indexOf("|---") - 1), ["paragraph", "table"], "a table from its first row on");
    });

    QUnit.test("markup in a reply is shown, never run", async (assert) => {
        const target = getFixture();
        await mount(Markdown, target, { props: { text: '<img src=x onerror="alert(1)"> **<b>bold</b>**' } });
        assert.containsNone(target, "img, b");
        assert.strictEqual(target.querySelector("strong").textContent, "<b>bold</b>");
    });
});
