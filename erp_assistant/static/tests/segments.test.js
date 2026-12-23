import { describe, expect, test } from "@odoo/hoot";
import { toSegments } from "@erp_assistant/chat/segments";

describe("toSegments", () => {
    test("plain text is a single text segment", () => {
        expect(toSegments("Hello, no links here.")).toEqual([
            { type: "text", value: "Hello, no links here." },
        ]);
    });

    test("an https URL mid-sentence becomes a link", () => {
        expect(toSegments("See https://example.com/a?b=1 for details")).toEqual([
            { type: "text", value: "See " },
            { type: "link", value: "https://example.com/a?b=1", href: "https://example.com/a?b=1" },
            { type: "text", value: " for details" },
        ]);
    });

    test("a relative record URL keeps its trailing period as text", () => {
        const url = "/web#id=5&model=account.move&view_type=form";
        expect(toSegments(`Draft invoice: ${url}.`)).toEqual([
            { type: "text", value: "Draft invoice: " },
            { type: "link", value: url, href: url },
            { type: "text", value: "." },
        ]);
    });

    test("two URLs become two links", () => {
        expect(toSegments("/odoo/action-1/7 and (http://a.test/x)")).toEqual([
            { type: "link", value: "/odoo/action-1/7", href: "/odoo/action-1/7" },
            { type: "text", value: " and (" },
            { type: "link", value: "http://a.test/x", href: "http://a.test/x" },
            { type: "text", value: ")" },
        ]);
    });

    test("markup stays text", () => {
        expect(toSegments("<script>alert(1)</script>")).toEqual([
            { type: "text", value: "<script>alert(1)</script>" },
        ]);
    });
});
