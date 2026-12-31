/**
 * Read gptme's reply from its structured stdout.
 *
 * Runs use `--output-format json`, which emits one JSON object per message on
 * stdout. That stream belongs to the run's own process: unlike the shared
 * conversation log, a timed-out run's leftover process cannot append to it, so
 * one run's text can never be returned as another run's reply.
 *
 * Plain text output carries the echoed prompt, tool calls, `@complete` and
 * "Goodbye! (resume with …)", which is why the reply is not scraped from it.
 */

/** Find the end of a tool's JSON object, including nested/quoted braces. */
function jsonEnd(content, start) {
    let depth = 0;
    let quoted = false;
    let escaped = false;
    for (let i = start; i < content.length; i++) {
        const ch = content[i];
        if (escaped) {
            escaped = false;
        } else if (quoted && ch === '\\') {
            escaped = true;
        } else if (ch === '"') {
            quoted = !quoted;
        } else if (!quoted) {
            if (ch === '{') depth++;
            if (ch === '}' && --depth === 0) return i + 1;
        }
    }
    return null;
}

// gptme signs Anthropic thinking with one or two comments just before the closing tag.
const FOOTER = String.raw`(?:<!-- think-sig: [^>]* -->\n){1,2}`;

/** The offset just after the reasoning block that `opener` starts, or -1. */
function thinkingEnd(text, [opener, tag, newline]) {
    // Reasoning can quote the closing tag, so try the surest ending first: after
    // the signature, then on a line of its own, then anywhere.
    const endings = newline ? [`${FOOTER}</${tag}>`, `\n</${tag}>`, `</${tag}>`] : [`</${tag}>`];
    for (const ending of endings) {
        const re = new RegExp(ending, 'g');
        // Step back over the opener's newline: empty reasoning closes right on it.
        re.lastIndex = opener.length - newline.length;
        if (re.exec(text)) return re.lastIndex;
    }
    return -1;
}

/**
 * Drop signed blocks wherever they are: a model can think again between two
 * texts. The signature records the length of the thought in characters, so the
 * block's start is known exactly even when the thought quotes a think tag, and
 * an example of the format in the answer, whose length won't match, is kept.
 */
function withoutSignedBlocks(text) {
    const footers = /\n<!-- think-sig: [^>]* -->\n<!-- think-sig: chars=(\d+) crc32=\w+ -->\n<\/(think|thinking)>/g;
    let result = '';
    let cursor = 0;
    for (const footer of text.matchAll(footers)) {
        const before = text.slice(cursor, footer.index);
        // gptme counts code points; a JavaScript string counts UTF-16 units.
        const points = Array.from(before);
        const thought = points.slice(Math.max(0, points.length - Number(footer[1]))).join('');
        const opener = `<${footer[2]}>\n`;
        const start = before.length - thought.length - opener.length;
        if (start < 0 || !before.startsWith(opener, start)) continue;
        result += before.slice(0, start);
        cursor = footer.index + footer[0].length;
    }
    return result + text.slice(cursor);
}

/**
 * Drop the model's reasoning, which gptme keeps in the message content: leading
 * `<think>…</think>` spans, including redacted ones, and signed spans anywhere.
 * An unsigned `<think>` later in the text is ordinary prose; an unterminated
 * leading one is cut-off reasoning.
 */
function withoutThinking(content) {
    const leading = /^\s*<(think|thinking|think redacted)>(\n?)/;
    let text = content;
    for (let m = leading.exec(text); m; m = leading.exec(text)) {
        const end = thinkingEnd(text, m);
        text = end === -1 ? '' : text.slice(end);
    }
    return withoutSignedBlocks(text);
}

/** Strip complete structured calls, not their argument lines or code examples. */
function withoutToolCalls(content) {
    // Match the upstream call-id syntax, including MCP tool names. Bare @handles
    // are text, apart from the explicit parameterless completion sentinel.
    const markers = /^[ \t]*(?:([`~]{3,})[^\n]*|@[^\r\n]+?\([\w:.-]+\):\s*(?=\{)|@complete(?::\s*\{\})?[ \t]*(?=\r?$))/gm;
    let fence = null;
    let cursor = 0;
    let result = '';
    let match;
    while ((match = markers.exec(content))) {
        if (match[1]) {
            // Only a bare delimiter line closes a fence; ```txt does not.
            const line = content.slice(match.index).split('\n')[0];
            const bare = line.trim().replace(/^[`~]+/, '') === '';
            if (!fence) fence = match[1];
            else if (bare && match[1][0] === fence[0] && match[1].length >= fence.length) fence = null;
            continue;
        }
        if (fence) continue;
        const start = markers.lastIndex;
        const end = content[start] === '{' ? jsonEnd(content, start) : start;
        // Incomplete structured arguments must not leak either.
        result += content.slice(cursor, match.index);
        cursor = end ?? content.length;
        markers.lastIndex = cursor;
    }
    return (result + content.slice(cursor)).trim();
}

/**
 * The last assistant message in a run's JSONL stdout, without tool calls.
 *
 * Returns null when the run produced no assistant text, so a failed or
 * tool-only run never resends an earlier reply.
 */
export function extractReply(stdout) {
    const lines = String(stdout ?? '').split('\n');
    for (let i = lines.length - 1; i >= 0; i--) {
        const line = lines[i].trim();
        if (!line.startsWith('{')) continue;
        let event;
        try {
            event = JSON.parse(line);
        } catch {
            continue;
        }
        if (!event || event.type !== 'message' || event.role !== 'assistant') continue;
        if (typeof event.content !== 'string') continue;
        const text = withoutToolCalls(withoutThinking(event.content));
        if (text) return text;
    }
    return null;
}
