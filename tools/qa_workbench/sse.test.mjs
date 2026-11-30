import { deepEqual, equal, rejects } from 'node:assert/strict';
import { test } from 'node:test';
import { previewHref, readSse } from './web/sse.mjs';

async function parse(parts, seen = []) {
  const stream = new ReadableStream({ start(controller) {
    for (const part of parts) controller.enqueue(part);
    controller.close();
  } });
  return readSse(stream, (name, value) => seen.push([name, value]));
}
const encode = (text) => new TextEncoder().encode(text);

test('consumes fragmented UTF-8, CRLF, heartbeat and each event through done', async () => {
  const input = ': heartbeat\r\n\r\nevent: progress\r\ndata: {"stage":"faq_match"}\r\n\r\n' +
    'event: delta\ndata: {"text":"引文\\n"}\n\n' +
    'event: done\ndata: {"answer":"引文\\n"}\n\n';
  const seen = [];
  await parse(Array.from(encode(input), (byte) => Uint8Array.of(byte)), seen);
  deepEqual(seen, [['heartbeat', 'heartbeat'], ['progress', { stage: 'faq_match' }],
    ['delta', { text: '引文\n' }], ['done', { answer: '引文\n' }]]);
});

test('ends only after a complete done frame and surfaces a broken stream', async () => {
  const seen = [];
  await rejects(parse([encode('event: delta\ndata: {"text":"first"}\n\nevent: done\ndata: {}')], seen), /done/);
  deepEqual(seen, [['delta', { text: 'first' }]]);
  await rejects(parse([encode('event: delta\ndata: invalid\n\n')]), /JSON/);
});

test('opens a PDF at its physical page without changing the signed query', () => {
  equal(previewHref({ preview_url: 'https://example.test/v1/manual.pdf?sig=sample#old', format: 'pdf', page: 12 }),
    'https://example.test/v1/manual.pdf?sig=sample#page=12');
  equal(previewHref({ preview_url: 'https://example.test/v1/manual.txt', format: 'txt', start_line: 3 }),
    'https://example.test/v1/manual.txt');
  equal(previewHref({ preview_url: 'http://example.test:8080/v1/manual.pdf?sig=sample', format: 'pdf', page: 2 }),
    'http://example.test:8080/v1/manual.pdf?sig=sample#page=2');
  equal(previewHref({ preview_url: 'ftp://example.test/v1/manual.pdf', format: 'pdf', page: 2 }), null);
  equal(previewHref({ preview_url: 'http://user@example.test/v1/manual.pdf', format: 'pdf', page: 2 }), null);
});
