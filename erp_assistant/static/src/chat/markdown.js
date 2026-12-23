/** @odoo-module **/

import { Component } from "@odoo/owl";
import { toSegments, URL_PATTERN } from "./segments";

/**
 * The Markdown the assistant writes, as data for the OWL templates in markdown.xml.
 * Anything outside the subset (HTML, images) stays text.
 *
 * Block:  {type: "paragraph", content: Inline[]}
 *       | {type: "code", value}
 *       | {type: "list", ordered, start, items: Block[][]}
 *       | {type: "table", header: Inline[][], rows: Inline[][][], align: ("start" | "center" | "end")[]}
 * Inline: {type: "text" | "code", value} | {type: "link", value, href}
 *       | {type: "strong" | "em", content: Inline[]}
 */

const FENCE = /^\s*(```+|~~~+)\s*[\w+#.-]*\s*$/;
const HEADING = /^\s{0,3}#{1,6}\s+(.*?)\s*#*$/;
const RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
const LIST_ITEM = /^(\s*)([-*+•]|\d{1,9}[.)])\s+(.*)$/;
const TABLE_SEPARATOR = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
const NUMBER_CELL = /^(?:\p{Sc}|[A-Za-z]{2,3}\s|[-+(\s])*\d[\d.,\s]*(?:\p{Sc}|%|[A-Z]{3})?\)?$/u;
// A line that only starts a construct says nothing yet, so it is held back while the reply streams.
const UNFINISHED_LINE = /^\s*(?:[-*+•]|\d{1,3}[.)]?|\|\s*|#+|`{1,2}|~{1,2}|\*\*)\s*$/;

const INLINE = new RegExp(
    [
        "(?<code>(?<ticks>`+)(?<codeValue>[^`]|[^`][\\s\\S]*?[^`])\\k<ticks>(?!`))",
        '(?<link>!?\\[(?<label>[^\\[\\]]*)\\]\\((?<href>(?:[^\\s()]|\\([^\\s()]*\\))*)(?:\\s+"[^"]*")?\\))',
        `(?<url>${URL_PATTERN.source})`,
        "(?<strong>\\*\\*(?=\\S)(?<strongValue>[\\s\\S]*?\\S)\\*\\*(?!\\*)|(?<!\\w)__(?=\\S)(?<strongValue2>[\\s\\S]*?\\S)__(?!\\w))",
        "(?<em>(?<![\\w*])\\*(?=[^\\s*])(?<emValue>[^*]*[^\\s*])\\*(?![\\w*])|(?<![\\w_])_(?=[^\\s_])(?<emValue2>[^_]*[^\\s_])_(?!\\w))",
        "(?<escape>\\\\(?<escaped>[\\\\`*_\\[\\]|#]))",
    ].join("|"),
    "g"
);

/** ``href`` when it opens a web page or a page of this Odoo, else null. */
export function safeHref(href) {
    if (/^https?:\/\/[^\s]+$/i.test(href)) {
        return href;
    }
    return /^\/(?![/\\])[^\s\\]*$/.test(href) ? href : null;
}

export function parseInline(text) {
    const nodes = [];
    const pushText = (value) => {
        if (value && nodes.at(-1)?.type === "text") {
            nodes.at(-1).value += value;
        } else if (value) {
            nodes.push({ type: "text", value });
        }
    };
    let cursor = 0;
    for (const match of text.matchAll(INLINE)) {
        const groups = match.groups;
        pushText(text.slice(cursor, match.index));
        cursor = match.index + match[0].length;
        if (groups.code) {
            nodes.push({ type: "code", value: groups.codeValue });
        } else if (groups.link) {
            const value = groups.label.replace(/[*`]/g, "") || groups.href;
            const href = safeHref(groups.href);
            if (href) {
                nodes.push({ type: "link", value, href });
            } else {
                pushText(value);
            }
        } else if (groups.url) {
            for (const segment of toSegments(groups.url)) {
                if (segment.type === "link") {
                    nodes.push(segment);
                } else {
                    pushText(segment.value);
                }
            }
        } else if (groups.strong) {
            nodes.push({ type: "strong", content: parseInline(groups.strongValue ?? groups.strongValue2) });
        } else if (groups.em) {
            nodes.push({ type: "em", content: parseInline(groups.emValue ?? groups.emValue2) });
        } else {
            pushText(groups.escaped);
        }
    }
    pushText(text.slice(cursor));
    return nodes;
}

function splitRow(line) {
    const cells = line.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "").split(/(?<!\\)\|/);
    return cells.map((cell) => cell.trim());
}

function parseTable(lines) {
    const header = splitRow(lines[0]);
    const rows = lines.slice(2).map(splitRow).map((cells) => header.map((_name, index) => cells[index] || ""));
    const marks = splitRow(lines[1] || "");
    const align = header.map((_name, index) => {
        const mark = marks[index] || "";
        if (mark.endsWith(":")) {
            return mark.startsWith(":") ? "center" : "end";
        }
        // Amounts and quantities read best on the right, whether or not the model asked for it.
        const cells = rows.map((row) => row[index].replace(/[*`]/g, "")).filter(Boolean);
        return cells.length && cells.every((cell) => NUMBER_CELL.test(cell)) ? "end" : "start";
    });
    return { type: "table", header: header.map(parseInline), rows: rows.map((row) => row.map(parseInline)), align };
}

function indentOf(line) {
    return line.length - line.trimStart().length;
}

function parseBlocks(lines, streaming) {
    const blocks = [];
    let paragraph = [];
    const flush = () => {
        if (paragraph.length) {
            blocks.push({ type: "paragraph", content: parseInline(paragraph.join("\n")) });
            paragraph = [];
        }
    };
    const startsTable = (index) => {
        const separator = lines[index + 1] ?? "";
        if (streaming && index + 2 >= lines.length && /^\s*\|/.test(lines[index]) && /^[\s|:-]*$/.test(separator)) {
            return true; // The separator is still on its way.
        }
        return lines[index].includes("|") && TABLE_SEPARATOR.test(separator) &&
            splitRow(lines[index]).length === splitRow(separator).length;
    };

    let index = 0;
    while (index < lines.length) {
        const line = lines[index];
        const fence = line.match(FENCE);
        const heading = line.match(HEADING);
        const item = line.match(LIST_ITEM);
        if (fence) {
            flush();
            const end = lines.findIndex((other, i) => i > index && other.trim() === fence[1]);
            const body = lines.slice(index + 1, end < 0 ? undefined : end);
            blocks.push({ type: "code", value: body.map((l) => l.slice(Math.min(indentOf(line), indentOf(l)))).join("\n") });
            index = end < 0 ? lines.length : end + 1;
        } else if (!line.trim() || RULE.test(line)) {
            flush();
            index++;
        } else if (heading) {
            flush();
            blocks.push({ type: "paragraph", content: [{ type: "strong", content: parseInline(heading[1]) }] });
            index++;
        } else if (startsTable(index)) {
            flush();
            let end = index + 1;
            while (end < lines.length && lines[end].includes("|")) {
                end++;
            }
            blocks.push(parseTable(lines.slice(index, end)));
            index = end;
        } else if (item) {
            flush();
            const list = { type: "list", ordered: /\d/.test(item[2]), start: parseInt(item[2]) || 1, items: [] };
            index = parseItems(lines, index, list, streaming);
            blocks.push(list);
        } else {
            paragraph.push(line);
            index++;
        }
    }
    flush();
    return blocks;
}

/** Adds the items that start at ``index`` to ``list``; returns the index after the last one. */
function parseItems(lines, index, list, streaming) {
    const indent = indentOf(lines[index]);
    while (index < lines.length) {
        const item = lines[index].match(LIST_ITEM);
        if (!item || item[1].length > indent + 1 || item[1].length < indent || /\d/.test(item[2]) !== list.ordered) {
            break;
        }
        const body = [item[3]];
        const isInside = (line) => indentOf(line) > indent + 1;
        index++;
        while (index < lines.length) {
            const next = lines[index].trim() ? index : lines.findIndex((l, i) => i > index && l.trim());
            if (next < 0 || !isInside(lines[next])) {
                break;
            }
            body.push(...lines.slice(index, next + 1));
            index = next + 1;
        }
        const nested = body.slice(1).filter((line) => line.trim()).map(indentOf);
        const dedent = Math.min(...nested);
        list.items.push(parseBlocks([body[0], ...body.slice(1).map((line) => line.slice(dedent))], streaming));
        const next = lines.findIndex((l, i) => i >= index && l.trim());
        if (next > index && LIST_ITEM.test(lines[next]) && indentOf(lines[next]) === indent) {
            index = next; // A loose list: blank lines between items.
        }
    }
    return index;
}

/** Closes what the last line leaves open, so half a reply shows no stray markers. */
function closeInline(line) {
    const text = line.replace(/!?\[([^[\]]*)(?:\](?:\([^\s()]*)?)?$/, "$1");
    const plain = text.replace(/`[^`]*`/g, "");
    if (plain.includes("`")) {
        return text.endsWith("`") ? text.slice(0, -1) : text + "`";
    }
    const body = text.replace(/\*+$/, "");
    const count = (pattern) => (body.replace(/`[^`]*`/g, "").match(pattern) || []).length;
    let closers = count(/(?<![\w*])\*(?=[^\s*])/g) > count(/(?<=[^\s*])\*(?![\w*])/g) ? "*" : "";
    if (count(/\*\*/g) % 2) {
        closers += "**";
    }
    return closers ? body.trimEnd() + closers : body;
}

/**
 * @param {string} text
 * @param {{streaming?: boolean}} [options] streaming: ``text`` is the start of a reply still being written
 * @returns {Array<Object>} blocks, in order
 */
export function parseMarkdown(text, { streaming = false } = {}) {
    const lines = text.replace(/\r\n?/g, "\n").split("\n");
    if (streaming) {
        const last = lines.length - 1;
        if (UNFINISHED_LINE.test(lines[last])) {
            lines.pop();
        } else if (!inFence(lines) && !FENCE.test(lines[last]) && !TABLE_SEPARATOR.test(lines[last])) {
            lines[last] = closeInline(lines[last]);
        }
    }
    return parseBlocks(lines, streaming);
}

function inFence(lines) {
    return lines.filter((line) => /^\s*(```|~~~)/.test(line)).length % 2 === 1;
}

export class Markdown extends Component {
    static template = "erp_assistant.Markdown";
    static props = { text: String, streaming: { type: Boolean, optional: true } };

    get content() {
        return parseMarkdown(this.props.text, { streaming: this.props.streaming });
    }
}
