import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { setImmediate as settle } from 'node:timers/promises';

// Minimal DOM for dispatching the production page listeners against synthetic HTTP and SSE.
class Element extends EventTarget {
  children = [];
  value = '';
  constructor(tag) { super(); this.tag = tag; }
  set textContent(value) { this.children = [String(value)]; }
  get textContent() { return this.children.map(child => child.textContent ?? child).join(''); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(key, value) { this[key] = value; }
  focus() {}
  scrollIntoView() {}
  classList = { toggle() {}, add() {} };
}
const html = file => readFile(new URL(`./web/${file}.html`, import.meta.url), 'utf8');
async function page(t, name, fetch, url = '/') {
  const ids = new Map();
  for (const [tag, type, id] of (await html(name)).matchAll(/<(\w+)\b[^>]*\bid="([^"]+)"[^>]*>/g)) {
    const node = new Element(type);
    node.hidden = /\shidden\b/.test(tag);
    ids.set(id, node);
  }
  globalThis.document = Object.assign(new EventTarget(), { getElementById: id => ids.get(id), createElement: tag => new Element(tag) });
  globalThis.location = new URL(url, 'http://localhost');
  t.mock.method(globalThis, 'fetch', fetch);
  t.after(() => { delete globalThis.document; delete globalThis.location; });
  await import(`./web/${name === 'index' ? 'app' : 'library'}.mjs?test=${crypto.randomUUID()}`);
  await settle();
  return id => ids.get(id);
}
function nodes(el, tag) {
  return el.children.filter(child => child instanceof Element).flatMap(child => [
    ...(child.tag === tag ? [child] : []), ...nodes(child, tag)]);
}
function act(node, event) { node.dispatchEvent(new Event(event)); }
function input($, text) { $('question').value = text; act($('question'), 'input'); }
const state = { mode: 'demo', library: true, library_chat: true };
const source = { type: 'document', title: '合成资料.pdf', document_id: 'manual & beta', version: 'v1',
  page: 10, format: 'pdf', quote: '蓝色的登记册', preview_url: 'https://private.invalid/example.pdf' };
const referenceUrl = () => `/library?${new URLSearchParams({ document_id: source.document_id, version: source.version })}#${new URLSearchParams({ format: source.format, page: String(source.page), quote: source.quote })}`;
const done = request => ({ request_id: request.request_id, status: 'supported', answer: '请查看蓝色的登记册。[1]', sources: [source], uncovered: [] });

test('knowledge chat offers one send action, streams local excerpts, and links the cited version', async t => {
  const markup = await html('index');
  assert.doesNotMatch(markup, /id="(?:chat-source|examples|suggest|toggle-doc|metadata-form)"/);
  let request, stream;
  const $ = await page(t, 'index', async (path, init) => {
    if (path === '/workbench/state') return Response.json(state);
    assert.equal(path, '/api/v1/qa/ask');
    assert.notEqual(new Headers(init.headers).get('X-QA-Source'), 'demo');
    request = JSON.parse(init.body);
    return new Response(new ReadableStream({ start(c) { stream = c; } }), { headers: { 'Content-Type': 'text/event-stream' } });
  });
  input($, '请问合成手册里的登记册是什么颜色？'); act($('ask-form'), 'submit');
  assert.equal(request.question, '请问合成手册里的登记册是什么颜色？');
  const send = (event, data) => stream.enqueue(new TextEncoder().encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`));
  send('progress', { stage: 'document_search' }); send('delta', { text: '请查看蓝色' }); await settle();
  assert.match($('messages').textContent, /请查看蓝色/);
  send('done', done(request)); await settle();
  const message = $('messages');
  assert.match(message.textContent, /物理第 10 页/);
  assert.match(message.textContent, /蓝色的登记册/);
  const diagnostics = nodes(message, 'details').find(el => /SSE/.test(el.textContent));
  assert.ok(diagnostics && !diagnostics.open && /progress/.test(diagnostics.textContent));
  const links = nodes(message, 'a').map(a => new URL(a.href, 'http://localhost/'));
  assert.equal(links.some(link => link.hostname === 'private.invalid'), false);
  const inline = nodes(message, 'a').find(a => a.textContent === '[1]');
  assert.ok(inline, 'the reference number in the answer is actionable');
  const link = links.find(link => link.pathname === '/library');
  assert.equal(link.searchParams.get('document_id'), source.document_id);
  assert.equal(link.searchParams.get('version'), 'v1');
  assert.equal(link.search.includes(encodeURIComponent(source.quote)), false);
  assert.equal(new URLSearchParams(link.hash.slice(1)).get('quote'), source.quote);
  assert.equal($('send').disabled, false);
});

test('typing filters local titles only, shows at most five, and a choice sends the full question', async t => {
  const calls = [];
  const titles = Array.from({ length: 7 }, (_, i) => `合成候选${i}？`);
  const $ = await page(t, 'index', async (path, init) => {
    calls.push([path, init.body]);
    if (path === '/workbench/state') return Response.json({ ...state, question_titles: titles });
    return new Response(null, { status: 503 });
  });
  input($, '候选');
  assert.deepEqual(nodes($('suggestions'), 'button').map(n => n.textContent), titles.slice(0, 5));
  input($, '无匹配'); assert.equal($('suggestions').hidden, true);
  input($, '候选6');
  assert.equal(calls.length, 1);
  act(nodes($('suggestions'), 'button')[0], 'click'); await settle();
  assert.equal(calls[1][0], '/api/v1/qa/ask');
  assert.equal(JSON.parse(calls[1][1]).question, titles[6]);
  assert.equal($('suggestions').hidden, true);
});

for (const [mode, header] of [['demo', 'demo'], ['live', null]]) {
  test(`standalone ${mode} accepts typed questions through its configured service`, async t => {
    let sent;
    const $ = await page(t, 'index', async (path, init) => {
      if (path === '/workbench/state') return Response.json({ mode });
      assert.equal(path, '/api/v1/qa/ask');
      sent = new Headers(init.headers);
      return new Response(null, { status: 503 });
    });
    input($, '合成提问'); act($('ask-form'), 'submit'); await settle();
    assert.equal(sent.get('X-QA-Source'), header);
    assert.equal($('browse-library').hidden, true);
    assert.equal($('send').disabled, false);
  });
}

const latest = { document_id: source.document_id, version: 'v2', file_name: '新版本.pdf', status: 'completed' };
test('ordinary browsing follows replacement and clears old chunks after the last document is removed', async t => {
  let documents = [latest];
  const $ = await page(t, 'library', async path => {
    if (path === '/workbench/library') return Response.json({ documents });
    const q = new URL(path, 'http://localhost').searchParams;
    return Response.json({ items: [chunk(1, 1, q.get('version'))], total: 1, page: 1, page_size: 20 });
  });
  assert.match($('selected-document').textContent, /v2/);
  documents = [{ ...latest, version: 'v3' }];
  act(document, 'qa:documents-changed'); await settle();
  assert.match($('selected-document').textContent, /v3/);
  documents = [];
  act(document, 'qa:documents-changed'); await settle();
  assert.equal($('selected-document').textContent, '');
  assert.equal($('chunks').children.length, 0);
  assert.match($('chunk-state').textContent, /暂无/);
});
const chunk = (id, page, quote) => ({ chunk_id: `${source.document_id}/v1/${id}`, locator: { page, format: 'pdf' }, quote });
function libraryResponses(records, calls) {
  return async path => {
    if (path === '/workbench/library') return Response.json({ documents: [{ ...latest, document_id: 'other' }, latest] });
    const q = new URL(path, 'http://localhost').searchParams;
    calls.push([q.get('document_id'), q.get('version'), q.get('page')]);
    if (!records || q.get('document_id') !== source.document_id || q.get('version') !== source.version) return new Response(null, { status: 404 });
    const page = Number(q.get('page'));
    return Response.json({ items: records.slice(page - 1, page), total: records.length, page_size: 1, page });
  };
}
test('a citation finds and opens the one matching chunk across pages of its actual version', async t => {
  const calls = [];
  const $ = await page(t, 'library', libraryResponses([chunk(1, 9, source.quote), chunk(2, 10, '其他颜色'),
    chunk(3, 10, `目录\n${source.quote}\n结束`)], calls), referenceUrl());
  assert.deepEqual(calls, [1, 2, 3].map(p => [source.document_id, 'v1', String(p)]));
  const match = nodes($('chunks'), 'details').filter(card => card.open);
  assert.equal(match.length, 1);
  assert.match(match[0].textContent, /v1\/3/);
});
for (const [kind, records] of [['obsolete', null], ['ambiguous', [1, 2].map(id => chunk(id, 10, source.quote))],
  ['missing quote', [chunk(1, 10, '其他颜色')]]]) {
  test(`a ${kind} citation never selects another version or opens a different excerpt`, async t => {
    const calls = [];
    const $ = await page(t, 'library', libraryResponses(records, calls), referenceUrl());
    assert.ok(calls.length && calls.every(([id, version]) => id === source.document_id && version === 'v1'));
    assert.ok(nodes($('chunks'), 'details').every(card => !card.open));
    assert.match($('chunk-state').textContent, /不可用|未找到|多个|无法定位/);
  });
}
