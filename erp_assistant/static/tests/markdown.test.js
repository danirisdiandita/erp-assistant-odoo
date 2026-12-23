import { describe, expect, test } from "@odoo/hoot";
import { Markdown, parseInline, parseMarkdown, safeHref } from "@erp_assistant/chat/markdown";
import { mountWithCleanup } from "@web/../tests/web_test_helpers";

const text = (value) => ({ type: "text", value });
const paragraph = (...content) => ({ type: "paragraph", content });

/** All the text a reader sees in the blocks, without the structure. */
function visible(nodes) {
    return JSON.stringify(nodes, (key, value) => (key === "href" ? undefined : value))
        .match(/"value":"(?:[^"\\]|\\.)*"/g)
        ?.map((match) => JSON.parse(match.slice(8)))
        .join("|");
}

describe("markdown", () => {
    test("bold, italic, code and links nest in text", () => {
        expect(parseInline("Total **[S1](/web#id=1) is *late***, see `a*b*`")).toEqual([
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

    test("technical names and sums keep their characters", () => {
        const value = "sale_order_line has 5*3*2 or 2 * 3 units";
        expect(parseInline(value)).toEqual([text(value)]);
    });

    test("a bare URL is a link, whatever characters it holds", () => {
        const url = "/web#id=5&model=account.move&view_type=form";
        expect(parseInline(`Draft: ${url}.`)).toEqual([
            text("Draft: "),
            { type: "link", value: url, href: url },
            text("."),
        ]);
    });

    test("only web pages and this server's pages are links", () => {
        for (const href of ["https://a.test/x", "http://a.test", "/web#id=1", "/odoo/sales/7"]) {
            expect(safeHref(href)).toBe(href);
        }
        for (const href of ["javascript:alert(1)", "data:text/html,x", "//evil.test", "/\\evil.test", "/\t/evil.test", "x"]) {
            expect(safeHref(href)).toBe(null);
        }
        expect(parseInline("[Open](javascript:alert(1))")).toEqual([text("Open")]);
    });

    test("lists nest and keep their numbers", () => {
        expect(parseMarkdown("3. One\n   - a\n   - b\n\n4. Two\nAfter")).toEqual([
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

    test("a table fills missing cells and puts amounts on the right", () => {
        const [table] = parseMarkdown("| Order | Total |\n|---|---|\n| S1 | $ 1,200.00 |\n| S2 |");
        expect(table.align).toEqual(["start", "end"]);
        expect(table.rows).toEqual([
            [[text("S1")], [text("$ 1,200.00")]],
            [[text("S2")], []],
        ]);
    });

    test("code blocks keep their text as it is", () => {
        expect(parseMarkdown("```py\nif **a**:\n    b\n```")).toEqual([{ type: "code", value: "if **a**:\n    b" }]);
    });

    test("half a reply never shows markers", () => {
        const reply =
            "The **two orders** are *late*, see [S1](/web#id=1):\n\n| Order | Total |\n|---|---:|\n| **S1** | 5 |\n\n" +
            "- one `x`\n- two\n\n1. first\n\n```\ncode\n```\nDone **now**";
        const leaks = [];
        for (let length = 1; length <= reply.length; length++) {
            const shown = visible(parseMarkdown(reply.slice(0, length), { streaming: true })) || "";
            if (/\*|`|\[|\]|\(|---/.test(shown) || shown.includes("||")) {
                leaks.push(`after ${JSON.stringify(reply.slice(0, length))}: ${shown}`);
            }
        }
        expect(leaks).toEqual([]);
        const types = (length) => parseMarkdown(reply.slice(0, length), { streaming: true }).map(({ type }) => type);
        expect(types(reply.indexOf("|---") - 1)).toEqual(["paragraph", "table"]);
    });

    test("markup in a reply is shown, never run", async () => {
        await mountWithCleanup(Markdown, { props: { text: '<img src=x onerror="alert(1)"> **<b>bold</b>**' } });
        expect("img, b").toHaveCount(0);
        expect("strong").toHaveText("<b>bold</b>");
    });
});
