import { test } from 'node:test';
import assert from 'node:assert/strict';

import { extractReply } from './gptme-reply.js';

const msg = (role, content) => JSON.stringify({ type: 'message', role, content }) + '\n';

test('the reply is the last assistant message of the run', () => {
    assert.equal(extractReply(
        msg('user', 'what is 2+2?')
        + msg('assistant', 'Let me check.\n@shell(call_1): {"command": "echo 4"}')
        + msg('system', 'Ran command: echo 4\n4')
        + msg('assistant', 'It is 4.\n@complete'),
    ), 'It is 4.');
});

test('a tool-only final message falls back to the preceding answer', () => {
    assert.equal(extractReply(
        msg('assistant', 'The answer is 4.') + msg('assistant', '@complete(chatcmpl-tool-1): {}'),
    ), 'The answer is 4.');
    assert.equal(extractReply(msg('assistant', '@complete(chatcmpl-tool-1): {}')), null);
});

test('multiline tool arguments never become a reply', () => {
    const call = '@shell(call_1): ' + JSON.stringify({
        command: 'echo "}"', nested: { values: [1, 2], escaped: '"\\' },
    }, null, 2);
    assert.equal(extractReply(msg('assistant', 'The answer is 4.') + msg('assistant', call)),
        'The answer is 4.');
    assert.equal(extractReply(msg('assistant', `Before.\n${call}\nAfter.\n@complete`)),
        'Before.\n\nAfter.');
});

test('multiple calls, MCP names and incomplete arguments do not leak', () => {
    assert.equal(extractReply(msg('assistant', 'Answer.\n@shell(call_1): {"command":"true"}\n'
        + '@server.tool/name(call-2): {\n "nested": {"key": "value"}\n}\n@complete: {}')), 'Answer.');
    assert.equal(extractReply(msg('assistant', '@shell(call_3): {\n "command": "unfinished')), null);
});

test('tool-call examples in fenced code are preserved', () => {
    const example = 'Example:\n```txt\n@shell(call_1): {\n  "command": "echo 4"\n}\n```';
    assert.equal(extractReply(msg('assistant', example)), example);
});

test('ordinary contact handles survive extraction', () => {
    assert.equal(extractReply(msg('assistant', 'Contact support:\n@helpdesk')),
        'Contact support:\n@helpdesk');
    assert.equal(extractReply(msg('assistant', '@helpdesk')), '@helpdesk');
});

test('no assistant text yields no reply', () => {
    assert.equal(extractReply(''), null);
    assert.equal(extractReply(msg('user', 'hello again')), null);
    assert.equal(extractReply('not json\n' + msg('system', 'Goodbye! (resume with: gptme --name x)')), null);
    assert.equal(extractReply('{"type": "message", "role": "assistant"}\n'), null);
});

test('non-message JSON and malformed lines are ignored', () => {
    assert.equal(extractReply(
        '{"type": "usage", "input_tokens": 3}\nnot json\n' + msg('assistant', 'Fine.'),
    ), 'Fine.');
});

test('a longer fence containing shorter ones stays intact', () => {
    const example = 'Nested:\n````md\n```txt\n@shell(call_1): {\n  "command": "echo 4"\n}\n```\n````';
    assert.equal(extractReply(msg('assistant', example)), example);
});

test('a fence line with trailing text does not close the block', () => {
    const example = 'Example:\n```txt\n@shell(call_1): {\n  "command": "echo 4"\n}\n```text';
    assert.equal(extractReply(msg('assistant', example)), example);
});

test('a leading <think> block with its signature is not part of the reply', () => {
    const think = '<think>\nThe user asks a simple question.\n'
        + '<!-- think-sig: AAAA== -->\n<!-- think-sig: chars=40 crc32=1a2b3c4d -->\n</think>';
    assert.equal(extractReply(msg('assistant', `${think}Hello! The answer is 42.`)),
        'Hello! The answer is 42.');
    assert.equal(extractReply(msg('assistant', `${think}\nHello!\n@complete`)), 'Hello!');
    assert.equal(extractReply(msg('assistant', 'Earlier answer.') + msg('assistant', think)),
        'Earlier answer.');
    assert.equal(extractReply(msg('assistant', '<thinking>\nhmm\n</thinking>Done.')), 'Done.');
});

test('an unterminated leading <think> block is reasoning, not a reply', () => {
    assert.equal(extractReply(msg('assistant', '<think>\ncut off mid thought')), null);
});

test('<think> later in the message is ordinary text', () => {
    const text = 'Use the <think> tag to wrap reasoning.';
    assert.equal(extractReply(msg('assistant', text)), text);
});

// The footer gptme writes before the closing tag of a signed Anthropic block.
const signed = (thought) => `<think>\n${thought}\n<!-- think-sig: AAAA== -->\n`
    + `<!-- think-sig: chars=${Array.from(thought).length} crc32=1a2b3c4d -->\n</think>\n\n`;

test('reasoning that quotes a think tag is dropped to its real end', () => {
    for (const thought of ['What does </think> mean?\nLet me see.', 'An example:\n<think>\nhm\n</think>\nOK.']) {
        assert.equal(extractReply(msg('assistant', `${signed(thought)}The answer.`)), 'The answer.');
    }
    // Other providers' reasoning has no signature; its closing tag is on its own line.
    assert.equal(extractReply(msg('assistant', '<think>\nWhat does </think> mean?\n</think>\n\nThe answer.')),
        'The answer.');
    // An inline block ends at its first closing tag, whatever the answer quotes.
    assert.equal(extractReply(msg('assistant', '<think>hm</think>It ends with\n</think>')),
        'It ends with\n</think>');
});

test('redacted thinking is not part of the reply', () => {
    const redacted = '<think redacted>\n\n</think redacted>\n\n';
    assert.equal(extractReply(msg('assistant', `${redacted}Hello!`)), 'Hello!');
    assert.equal(extractReply(msg('assistant', `${redacted}${signed('hm')}Hello!`)), 'Hello!');
});

test('signed thinking between two texts is dropped and both texts are kept', () => {
    assert.equal(extractReply(msg('assistant', `${signed('one')}First.${signed('two')}Second.`)),
        'First.\n\nSecond.');
    // The thought may quote a think tag or hold characters outside the BMP.
    const quoting = signed('An example 🧠:\n<think>\nhm\n</think>\nOK.');
    assert.equal(extractReply(msg('assistant', `First.${quoting}Second.`)), 'First.\n\nSecond.');
    // A literal tag before the block is not its start.
    assert.equal(extractReply(msg('assistant', `Write <think>\nhere.${signed('two')}Second.`)),
        'Write <think>\nhere.\n\nSecond.');
});

test('an example of the format in the answer is kept', () => {
    const example = 'It looks like this:\n```txt\n<think>\n…\n<!-- think-sig: SIG -->\n'
        + '<!-- think-sig: chars=123 crc32=1a2b3c4d -->\n</think>\n<think redacted>\n\n</think redacted>\n```';
    assert.equal(extractReply(msg('assistant', example)), example);
    for (const reasoning of [signed('hm'), '<think>\nhm\n</think>\n']) {
        assert.equal(extractReply(msg('assistant', reasoning + example)), example);
    }
});
