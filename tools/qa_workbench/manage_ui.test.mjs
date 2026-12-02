import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setImmediate as settle } from 'node:timers/promises';

// Exercise the shipped event listeners against local fixtures without opening a database.
class Element extends EventTarget {
  children = [];
  value = '';
  constructor(tag) { super(); this.tag = tag; }
  set textContent(text) { this.children = [String(text)]; }
  get textContent() { return this.children.map(n => n.textContent ?? n).join(''); }
  set innerHTML(_) { throw new Error('文档内容必须通过 textContent 渲染'); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this[name] = String(value); }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent(new Event('close')); }
  focus() {}
  *walk() {
    yield this;
    for (const child of this.children) if (child instanceof Element) yield* child.walk();
  }
}

const base = '/workbench/manage/documents';
async function page(t, { enabled, list = () => [], write } = {}) {
  const root = new Element('section');
  const document = Object.assign(new EventTarget(), {
    getElementById: id => id === 'document-manager' ? root : undefined,
    createElement: tag => new Element(tag),
  });
  globalThis.document = document;
  t.after(() => { delete globalThis.document; });
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    const url = new URL(path, 'http://localhost');
    assert.equal(url.origin, 'http://localhost');
    assert.equal(init.redirect, 'error');
    assert.equal(new Headers(init.headers).get('X-QA-Workbench'), '1');
    requests.push(url.pathname);
    if (url.pathname === '/workbench/state') return Response.json({ library: true, library_manage: enabled });
    if (url.pathname === base && (init.method ?? 'GET') === 'GET') {
      return Response.json({ documents: list(), max_file_bytes: 20000000 });
    }
    return write(url, init);
  });
  await import(`./web/manage.mjs?test=${crypto.randomUUID()}`);
  await settle();
  const find = predicate => [...root.walk()].find(predicate);
  const button = label => find(node => node.tag === 'button' && node.textContent === label);
  return { root, find, button, requests, document };
}

const act = (el, event = 'click') => el.dispatchEvent(new Event(event, { cancelable: true }));
const fixture = { document_id: 'local-1', file_name: '<示例&>.txt', category: '训练', enabled: true, managed: true,
  uploaded_at: '2026-11-24T06:31:40Z', version: 'v3', operation_version: 'v5', active_version: 'v1',
  status: 'failed', error: { code: 'FORMAT', message: '合成测试错误' }, chunk_count: 0 };

test('表格独立显示解析与启停状态，筛选和切片跳转作用于同一文档版本', async t => {
  const { root, document, find, button } = await page(t, { enabled: true, list: () => [fixture] });
  assert.match(root.textContent, /解析失败/);
  assert.match(root.textContent, /已启用/);
  assert.match(root.textContent, /合成测试错误/);
  assert.match(root.textContent, /v1/);
  assert.match(root.textContent, /<示例&>\.txt/);
  const search = find(el => el.type === 'search');
  search.value = '找不到'; act(search, 'input');
  assert.match(root.textContent, /暂无匹配文档/);
  search.value = '示例'; act(search, 'input');
  let selection;
  document.addEventListener('qa:show-document', e => selection = e.detail);
  act(button('查看切片'));
  assert.deepEqual(selection, { documentId: 'local-1', version: 'v3' });
});

test('上传必须选真实文件并填写分类，仅 POST 同源原字节，成功后同步切片区', async t => {
  const writes = [];
  const file = new File(['合成测试文件'], '原文 &+.md');
  const { document, root, find, button } = await page(t, { enabled: true,
    write: (url, init) => { writes.push({ url, init }); return Response.json({ result: 'ok' }, { status: 202 }); },
  });
  let changes = 0;
  document.addEventListener('qa:documents-changed', () => changes++);
  assert.ok(button('新增文档'));
  act(button('新增文档'));
  const form = find(el => el.tag === 'form');
  const upload = find(el => el.type === 'file');
  const category = find(el => el.name === 'category');
  act(form, 'submit');
  assert.match(root.textContent, /请选择/);
  upload.files = [file]; category.value = '  ';
  act(form, 'submit');
  assert.match(root.textContent, /分类/);
  assert.equal(writes.length, 0);
  category.value = ' 手册 & 训练 ';
  act(form, 'submit'); act(form, 'submit');
  await settle();
  assert.equal(writes.length, 1);
  const { url, init } = writes[0];
  assert.equal(url.pathname, base);
  assert.equal(url.searchParams.get('file_name'), file.name);
  assert.equal(url.searchParams.get('category'), '手册 & 训练');
  assert.equal(init.method, 'POST');
  assert.equal(new Headers(init.headers).get('Content-Type'), 'application/octet-stream');
  assert.equal(init.body, file);
  assert.equal(changes, 1);
  assert.equal(find(el => el.tag === 'dialog').open, false);
});

test('编辑只改元数据，替换传入新文件，启停和删除需确认对应记录', async t => {
  let docs = [fixture];
  const writes = [];
  const { root, find, button } = await page(t, { enabled: true, list: () => docs, write: (url, init) => {
    writes.push({ url, init });
    const action = url.pathname.split('/').at(-1);
    if (action === 'delete') docs = [];
    if (action === 'disable' || action === 'enable') docs = [{ ...docs[0], enabled: action === 'enable' }];
    return Response.json({ result: 'ok' });
  } });
  const submit = () => act(find(el => el.tag === 'form'), 'submit');
  assert.ok(button('编辑'));
  act(button('编辑'));
  find(el => el.name === 'file_name').value = '改格式.pdf';
  submit(); await settle();
  assert.equal(writes.length, 0, '改名不能把原文件伪装成不同格式');
  assert.match(root.textContent, /原文件后缀/);
  find(el => el.name === 'file_name').value = '改名.txt';
  find(el => el.name === 'category').value = '分类二';
  submit(); await settle();
  assert.equal(writes[0].url.pathname, `${base}/local-1/metadata`);
  assert.equal(writes[0].url.searchParams.get('file_name'), '改名.txt');
  assert.equal(writes[0].url.searchParams.get('category'), '分类二');
  assert.equal(writes[0].init.body, undefined);
  act(button('替换')); const file = new File(['新原文'], '新版.md');
  find(el => el.type === 'file').files = [file];
  submit(); await settle();
  assert.equal(writes[1].url.pathname, `${base}/local-1/replace`);
  assert.equal(writes[1].url.searchParams.get('category'), '训练');
  assert.equal(writes[1].init.body, file);
  for (const [label, action] of [['停用', 'disable'], ['启用', 'enable'], ['删除', 'delete']]) {
    const before = writes.length;
    act(button(label));
    assert.match(find(el => el.tag === 'dialog').textContent, /<示例&>\.txt/);
    act(button('取消'));
    assert.equal(writes.length, before);
    act(button(label)); submit(); await settle();
    assert.equal(writes.at(-1).url.pathname, `${base}/local-1/${action}`);
  }
  assert.match(root.textContent, /暂无知识文档/);
});

test('解析中自动刷新，终态通知切片区后停止轮询', async t => {
  let wake;
  t.mock.method(globalThis, 'setTimeout', callback => { wake = callback; return 71; });
  t.mock.method(globalThis, 'clearTimeout', () => { wake = undefined; });
  let state = 'processing';
  const { root, document } = await page(t, { enabled: true, list: () => [{ ...fixture, status: state }] });
  let changes = 0;
  document.addEventListener('qa:documents-changed', () => changes++);
  assert.match(root.textContent, /解析中/);
  assert.equal(typeof wake, 'function');
  wake(); await settle();
  assert.equal(changes, 0);
  state = 'completed'; wake(); await settle();
  assert.match(root.textContent, /解析成功/);
  assert.equal(changes, 1);
  assert.equal(wake, undefined);
});

test('关闭管理时保留只读提示，只读取能力开关', async t => {
  const { root, requests, button } = await page(t, { enabled: false });
  assert.match(root.textContent, /只读/);
  assert.deepEqual(requests, ['/workbench/state']);
  assert.equal(button('新增文档'), undefined);
});

test('其他来源文档只可浏览，不显示修改操作', async t => {
  const { root, button } = await page(t, { enabled: true, list: () => [{ ...fixture, managed: false }] });
  assert.ok(button('查看切片'));
  assert.match(root.textContent, /只读/);
  for (const label of ['编辑', '替换', '停用', '启用', '删除']) assert.equal(button(label), undefined);
});
