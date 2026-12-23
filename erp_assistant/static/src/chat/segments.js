/** @odoo-module **/

// Absolute URLs, or Odoo record URLs (`/web#...` before 17.2, `/odoo/...` after)
// that start a word, so a path inside another URL or word is not split off.
export const URL_PATTERN = /https?:\/\/[^\s<>"']+|(?<![\w/])\/(?:web#|odoo\/)[^\s<>"']+/g;
const TRAILING_PUNCTUATION = /[.,;:!?)]+$/;

/**
 * Split text the user typed, which is not Markdown, into plain text and link segments, in order.
 *
 * @param {string} text
 * @returns {Array<{type: "text", value: string} | {type: "link", value: string, href: string}>}
 */
export function toSegments(text) {
    const segments = [];
    const pushText = (value) => {
        if (!value) {
            return;
        }
        const last = segments.at(-1);
        if (last?.type === "text") {
            last.value += value;
        } else {
            segments.push({ type: "text", value });
        }
    };
    let cursor = 0;
    for (const match of text.matchAll(URL_PATTERN)) {
        const url = match[0].replace(TRAILING_PUNCTUATION, "");
        pushText(text.slice(cursor, match.index));
        segments.push({ type: "link", value: url, href: url });
        cursor = match.index + url.length;
    }
    pushText(text.slice(cursor));
    return segments;
}
