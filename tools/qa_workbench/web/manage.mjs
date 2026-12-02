const base = '/workbench/manage/documents';
const root = document.getElementById('document-manager');

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, click, className) {
  const node = el('button', text, className);
  node.type = 'button';
  node.addEventListener('click', click);
  return node;
}

async function request(path, { method = 'GET', body } = {}) {
  const headers = { 'X-QA-Workbench': '1', Accept: 'application/json' };
  if (body) headers['Content-Type'] = 'application/octet-stream';
  const response = await fetch(path, { method, body, headers, mode: 'same-origin', redirect: 'error', cache: 'no-store' });
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw new Error(typeof problem.detail === 'string' ? problem.detail : problem.message || `HTTP ${response.status}`);
  }
  return response.json();
}

async function start() {
  root.hidden = false;
  root.setAttribute('aria-labelledby', 'manage-title');
  const title = el('h2', '知识文档管理');
  title.id = 'manage-title';
  const header = el('header', undefined, 'panel-head');
  header.append(title);
  const note = el('p', '正在检查本机管理权限…', 'dm-note');
  note.setAttribute('role', 'status');
  root.replaceChildren(header, note);
  try {
    const state = await request('/workbench/state');
    if (state.library_manage !== true) {
      note.textContent = '当前为只读模式，可在下方查看文档和切片。';
      return;
    }
    mountTable(header, note);
  } catch (error) {
    note.textContent = `管理权限读取失败（${error.message}）。`;
    note.append(button('重新读取', start));
  }
}

function option(text, value) {
  const node = el('option', text);
  node.value = value;
  return node;
}

const states = { pending: '待解析', processing: '解析中', completed: '解析成功', failed: '解析失败',
  superseded: '已被替代', disabled: '已停用' };
const columns = ['文档名称', '分类', '上传时间', '解析状态', '启停状态', '操作'];
const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });

const titles = { create: '新增文档', metadata: '编辑文档', replace: '替换文件',
  enable: '启用文档', disable: '停用文档', delete: '删除文档' };

function field(form, label, input) {
  const wrapper = el('label', label, 'dm-field');
  wrapper.append(input);
  form.append(wrapper);
}

function openEditor(dialog, action, doc, docs, maxBytes, onSaved) {
  const upload = action === 'create' || action === 'replace';
  const editing = upload || action === 'metadata';
  const title = el('h3', titles[action]);
  title.id = 'dm-editor-title';
  const form = el('form');
  const file = el('input'), name = el('input'), category = el('input');
  if (doc) form.append(el('p', `当前文档：${doc.file_name}`, 'dm-target'));
  if (upload) {
    file.type = 'file';
    file.accept = '.pdf,.doc,.docx,.txt,.md';
    file.required = true;
    field(form, '上传文件（必填）', file);
    form.append(el('small', `支持 PDF、Word、TXT、Markdown，单个文件最多 ${maxBytes / 1000000} MB。仅提交到本机知识库。`));
  }
  if (action === 'metadata') {
    name.name = 'file_name';
    name.required = true;
    name.value = doc.file_name;
    field(form, '文档名称（含原后缀）', name);
  }
  if (editing) {
    category.name = 'category';
    category.required = true;
    category.maxLength = 100;
    category.value = doc?.category ?? '';
    category.placeholder = '输入分类或选择已有分类';
    const choices = el('datalist');
    choices.id = 'dm-category-choices';
    category.setAttribute('list', choices.id);
    const values = new Set(docs.map(d => d.category).filter(Boolean));
    choices.append(...[...values].map(text => option(text, text)));
    field(form, '分类（必填）', category);
    form.append(choices);
  }
  const help = { create: '新文档默认启用，解析成功后可供问答使用。',
    replace: '替换会创建新的内容版本，并重新解析文件。', metadata: '改名或调整分类会保留现有切片。',
    enable: '启用后，可检索的内容将用于新的问答。', disable: '停用后，新的问答将不再检索这份文档。',
    delete: '删除后文档将从知识库列表移除，新的问答将无法检索。此操作无法撤销。' };
  form.append(el('p', help[action], 'dm-hint'));
  const error = el('p', undefined, 'dm-error');
  error.setAttribute('role', 'alert');
  const footer = el('div', undefined, 'form-actions');
  const cancel = button('取消', () => dialog.close());
  const saveLabel = editing ? '保存' : `确认${titles[action].slice(0, 2)}`;
  const save = el('button', saveLabel, action === 'delete' ? 'dm-danger' : 'primary');
  save.type = 'submit';
  footer.append(cancel, save);
  form.append(error, footer);
  dialog.replaceChildren(title, form);
  let busy = false;
  dialog.oncancel = event => { if (busy) event.preventDefault(); };
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy) return;
    error.textContent = '';
    const source = upload ? file.files?.[0] : undefined;
    const filename = upload ? source?.name : name.value.trim();
    const group = category.value.trim();
    let path = doc ? `${base}/${encodeURIComponent(doc.document_id)}/${action}` : base;
    if (editing) {
      if (upload && !source) { error.textContent = '请选择要上传的文件。'; return; }
      if (!filename || !/\.(pdf|docx?|txt|md)$/i.test(filename)) { error.textContent = '请填写含受支持后缀的文件名。'; return; }
      if (action === 'metadata' && filename.split('.').pop().toLowerCase() !== doc.file_name.split('.').pop().toLowerCase()) {
        error.textContent = '改名须保留原文件后缀。更换格式请使用“替换”。';
        return;
      }
      if (source && (!source.size || source.size > maxBytes)) { error.textContent = '文件为空或超过大小上限。'; return; }
      if (!group) { error.textContent = '请填写文档分类。'; return; }
      path += `?${new URLSearchParams({ file_name: filename, category: group })}`;
    }
    busy = true;
    file.disabled = name.disabled = category.disabled = cancel.disabled = save.disabled = true;
    save.textContent = '正在提交…';
    try {
      const receipt = await request(path, { method: 'POST', body: source });
      if (receipt?.result !== 'ok') throw new Error('未收到成功回执，请刷新列表确认操作结果。');
    } catch (e) {
      error.textContent = e instanceof TypeError ? '连接中断，请关闭弹窗并刷新列表确认操作结果。' : e.message;
      busy = false;
      file.disabled = name.disabled = category.disabled = cancel.disabled = save.disabled = false;
      save.textContent = saveLabel;
      return;
    }
    dialog.close();
    onSaved(action);
  });
  dialog.showModal();
  if (!editing) cancel.focus();
}

function mountTable(header, note) {
  let docs = [], page = 1, generation = 0, maxBytes, timer, snapshot, notifyOnRefresh = false;
  const search = el('input');
  search.type = 'search';
  search.placeholder = '搜索文件名称';
  search.setAttribute('aria-label', '文件名称搜索');
  const category = el('select');
  category.setAttribute('aria-label', '分类筛选');
  const enabled = el('select');
  enabled.setAttribute('aria-label', '启停状态筛选');
  enabled.append(option('全部状态', ''), option('已启用', 'true'), option('已停用', 'false'));
  const toolbar = el('div', undefined, 'dm-toolbar');
  toolbar.append(search, category, enabled);
  const body = el('tbody');
  const row = el('tr');
  row.append(...columns.map(text => el('th', text)));
  const head = el('thead');
  head.append(row);
  const table = el('table');
  table.setAttribute('aria-label', '知识文档');
  table.append(head, body);
  const scroll = el('div', undefined, 'dm-scroll');
  scroll.append(table);
  const count = el('span');
  const previous = button('上一页', () => { page--; render(); });
  const next = button('下一页', () => { page++; render(); });
  const pager = el('nav', undefined, 'dm-pager');
  pager.setAttribute('aria-label', '文档分页');
  pager.append(count, previous, next);
  const dialog = el('dialog');
  dialog.setAttribute('aria-labelledby', 'dm-editor-title');
  dialog.addEventListener('close', () => { if (!dialog.open) dialog.replaceChildren(); });
  root.append(toolbar, scroll, pager, dialog);
  const open = (action, doc) => openEditor(dialog, action, doc, docs, maxBytes, saved);
  const add = button('新增文档', () => open('create'), 'primary');
  add.disabled = true;
  const tools = el('div', undefined, 'tools');
  tools.append(button('刷新', () => refresh()), add);
  header.append(tools);
  function saved(action) {
    if (action === 'create') {
      search.value = category.value = enabled.value = '';
      page = 1;
    }
    notifyOnRefresh = true;
    refresh(`${titles[action]}成功。`);
  }
  for (const control of [search, category, enabled]) {
    control.addEventListener(control === search ? 'input' : 'change', () => { page = 1; render(); });
  }

  function documentRow(doc) {
    const cells = columns.map(label => {
      const cell = el('td');
      cell.setAttribute('data-label', label);
      return cell;
    });
    const [name, kind, time, parsed, status, actions] = cells;
    name.append(el('strong', doc.file_name), el('small', `${doc.version} · ${doc.chunk_count} 个切片`));
    kind.textContent = doc.category || '未分类';
    const date = Date.parse(doc.uploaded_at);
    time.textContent = Number.isFinite(date) ? dateFormat.format(date) : '—';
    parsed.append(el('span', states[doc.status] ?? doc.status, `dm-pill dm-${doc.status}`));
    if (doc.error?.message) parsed.append(el('small', doc.error.message, 'dm-error'));
    if (doc.enabled && doc.active_version && doc.active_version !== doc.version) {
      parsed.append(el('small', `当前检索 ${doc.active_version}`));
    }
    status.append(el('span', doc.enabled ? '已启用' : '已停用', doc.enabled ? 'dm-pill dm-on' : 'dm-pill'));
    const links = el('div', undefined, 'dm-links');
    links.append(button('查看切片', () => document.dispatchEvent(new CustomEvent('qa:show-document', {
      detail: { documentId: doc.document_id, version: doc.version },
    }))));
    if (doc.managed) {
      for (const [text, action] of [['编辑', 'metadata'], ['替换', 'replace'],
        doc.enabled ? ['停用', 'disable'] : ['启用', 'enable'], ['删除', 'delete']]) {
        links.append(button(text, () => open(action, doc), action === 'delete' ? 'dm-delete' : undefined));
      }
    } else {
      links.append(el('small', '只读'));
    }
    actions.append(links);
    const tr = el('tr');
    tr.append(...cells);
    return tr;
  }

  function render() {
    const query = search.value.trim().toLowerCase();
    const rows = docs.filter(doc => doc.file_name.toLowerCase().includes(query) &&
      (!category.value || doc.category === category.value) && (!enabled.value || String(doc.enabled) === enabled.value));
    const pages = Math.max(1, Math.ceil(rows.length / 8));
    page = Math.min(pages, Math.max(1, page));
    body.replaceChildren(...rows.slice((page - 1) * 8, page * 8).map(documentRow));
    if (!rows.length) {
      const cell = el('td', docs.length ? '暂无匹配文档' : '暂无知识文档', 'dm-empty');
      cell.colSpan = columns.length;
      const tr = el('tr'); tr.append(cell); body.append(tr);
    }
    count.textContent = `共 ${rows.length} 条 · 第 ${page} / ${pages} 页`;
    previous.disabled = page <= 1;
    next.disabled = page >= pages;
  }

  async function refresh(message = '') {
    clearTimeout(timer);
    const id = ++generation;
    try {
      const data = await request(base);
      if (generation !== id) return;
      if (!Array.isArray(data.documents) || !Number.isSafeInteger(data.max_file_bytes) || data.max_file_bytes < 1) {
        throw new Error('管理列表返回格式有误');
      }
      docs = data.documents;
      maxBytes = data.max_file_bytes;
      add.disabled = false;
      const updated = JSON.stringify(docs);
      if (updated !== snapshot || notifyOnRefresh) {
        const selection = category.value;
        const categories = [...new Set(docs.map(doc => doc.category).filter(Boolean))];
        category.replaceChildren(option('全部分类', ''), ...categories.map(text => option(text, text)));
        category.value = categories.includes(selection) ? selection : '';
        render();
        notifyOnRefresh ||= snapshot !== undefined;
        snapshot = updated;
      }
      const pending = docs.some(doc => doc.status === 'pending' || doc.status === 'processing');
      note.textContent = [message, pending ? '有文档正在解析，列表将自动刷新。' : ''].filter(Boolean).join(' ');
      if (pending) timer = setTimeout(() => refresh(), 2000);
    } catch (error) {
      if (generation !== id) return;
      note.textContent = `${message}文档列表读取失败（${error.message}），请刷新重试。`;
    }
    if (notifyOnRefresh) {
      notifyOnRefresh = false;
      document.dispatchEvent(new CustomEvent('qa:documents-changed'));
    }
  }
  note.textContent = '正在读取知识文档…';
  refresh();
}

if (root) start();
