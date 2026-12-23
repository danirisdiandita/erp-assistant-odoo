/** @odoo-module **/

import { previewRows } from "@erp_assistant/chat/chat_action";

QUnit.module("erp_assistant", {}, () => {
    QUnit.module("approval card");

    QUnit.test("rows without a label continue the text above them", (assert) => {
        assert.deepEqual(
            previewRows([
                { label: "Subject", value: "Your quotation" },
                { label: "Message", value: "Dear team," },
                { label: "", value: "write to a@b.test" },
                { label: "", value: "Regards" },
                { label: "Amount", value: "5" },
            ]),
            [
                { label: "Subject", value: "Your quotation", kind: "value" },
                { label: "Message", value: "Dear team,\nwrite to a@b.test\nRegards", kind: "text" },
                { label: "Amount", value: "5", kind: "value" },
            ]
        );
    });

    QUnit.test("addresses stand out, in any language", (assert) => {
        const kinds = ['"Azure" <a@b.test>', "a@b.test", '"A" <a@b.test>, "C" <c@d.test>', "Ask a@b.test about it"].map(
            (value) => previewRows([{ label: "Kepada", value }])[0].kind
        );
        assert.deepEqual(kinds, ["recipient", "recipient", "recipient", "value"]);
    });
});
