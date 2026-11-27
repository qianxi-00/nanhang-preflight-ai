const $ = id => document.getElementById(id);
const indexStatuses = { pending: '待解析', processing: '解析中', completed: '解析成功', failed: '解析失败', superseded: '已被替代' };
const query = new URLSearchParams(location.search);
let selected = query.has('document_id') || query.has('version') ? {
  document_id: query.get('document_id'), version: query.get('version'),
  pinned: true, citation: location.hash ? new URLSearchParams(location.hash.slice(1)) : null,
} : null;
let documents = [];
let currentPage = 1;
let chunkRequest = 0;
let listRequest = 0;

function element(tag, text, css) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (css) node.className = css;
  return node;
}

async function readJson(path) {
  const response = await fetch(path, { headers: { 'X-QA-Workbench': '1', Accept: 'application/json' },
    cache: 'no-store', redirect: 'error' });
  if (!response.ok) throw new Error(response.status === 404 ? '此版本不可用' : `HTTP ${response.status}`);
  return response.json();
}

function chunkCard(chunk, number) {
  const { page, start_line, end_line, section, clause } = chunk.locator ?? {};
  const location = page ? `物理第 ${page} 页` : start_line ? `第 ${start_line}–${end_line ?? start_line} 行` : '';
  const details = element('details', undefined, 'source');
  details.append(element('summary', [`切片 ${number}`, location, section, clause].filter(Boolean).join(' · ')),
    element('p', chunk.chunk_id, 'mono'), element('blockquote', chunk.quote));
  return details;
}

function matches(chunk, citation) {
  const normalize = text => (text ?? '').replace(/\s+/gu, ' ').trim();
  const quote = normalize(citation.get('quote'));
  const fields = ['format', 'page', 'start_line', 'end_line', 'section', 'clause'].filter(key => citation.has(key));
  return quote && fields.length && normalize(chunk.quote).includes(quote) &&
    fields.every(key => String(chunk.locator?.[key] ?? '') === citation.get(key));
}

async function getPage(doc, page) {
  const params = new URLSearchParams({ document_id: doc.document_id, version: doc.version, page });
  const data = await readJson(`/workbench/library/chunks?${params}`);
  if (!Array.isArray(data.items) || !Number.isSafeInteger(data.total) || data.total < 0 || data.page !== page ||
      !Number.isSafeInteger(data.page_size) || data.page_size < 1) throw new Error('分页数据格式有误');
  return data;
}

function renderPage(data, matchId, message = '') {
  currentPage = data.page;
  const pages = Math.ceil(data.total / data.page_size);
  const start = (data.page - 1) * data.page_size;
  const cards = data.items.map((chunk, i) => chunkCard(chunk, start + i + 1));
  $('chunks').replaceChildren(...cards);
  $('chunk-state').textContent = message + (data.total ? `${data.total} 个切片 · 第 ${data.page} / ${pages} 页` : '此版本尚无已存切片。');
  $('prev-chunks').disabled = currentPage === 1;
  $('next-chunks').disabled = currentPage >= pages;
  $('chunk-pages').hidden = pages <= 1;
  if (matchId) {
    const card = cards[data.items.findIndex(item => item.chunk_id === matchId)];
    card.open = true;
    card.classList.add('cited');
    card.scrollIntoView({ block: 'center' });
  }
}

async function showChunks(page, citation) {
  const generation = ++chunkRequest;
  const doc = selected;
  currentPage = page;
  $('chunks').replaceChildren();
  $('chunk-state').textContent = citation ? '正在定位引用切片…' : '正在读取切片…';
  $('chunk-pages').hidden = $('retry-chunks').hidden = true;
  try {
    const first = await getPage(doc, page);
    if (generation !== chunkRequest) return;
    const pages = Math.ceil(first.total / first.page_size);
    if (!citation) {
      if (pages && page > pages) return showChunks(pages);
      renderPage(first);
      return;
    }
    // The API returns the precise locator and excerpt, but no chunk_id. Overlapping chunks may share both.
    let found;
    for (let n = 1; n <= pages; n++) {
      const data = n === 1 ? first : await getPage(doc, n);
      if (generation !== chunkRequest) return;
      if (data.total !== first.total || data.page_size !== first.page_size) throw new Error('定位期间文档切片已变化，请重试');
      for (const chunk of data.items) {
        if (!matches(chunk, citation)) continue;
        if (found) return renderPage(first, null, '多个切片与此引用相符，无法唯一定位。');
        found = { data, id: chunk.chunk_id };
      }
    }
    if (found) renderPage(found.data, found.id, '已定位引用切片。');
    else renderPage(first, null, '未找到与此引用一致的切片。');
  } catch (error) {
    if (generation !== chunkRequest) return;
    $('chunk-state').textContent = `切片读取失败（${error.message}）。`;
    $('retry-chunks').hidden = false;
  }
}

function selectDocument(doc, page = 1) {
  selected = doc;
  const idx = documents.findIndex(d => d.document_id === doc.document_id && d.version === doc.version);
  Array.from($('documents').children).forEach((item, i) => item.setAttribute('aria-pressed', String(i === idx)));
  $('chunks-title').textContent = documents[idx]?.file_name ?? '引用文档版本';
  $('selected-document').textContent = [doc.document_id, doc.version].filter(Boolean).join(' · ');
  if (!doc.document_id || !doc.version) {
    ++chunkRequest;
    $('chunks').replaceChildren();
    $('chunk-pages').hidden = $('retry-chunks').hidden = true;
    $('chunk-state').textContent = '引用缺少文档或内容版本，无法定位。';
    return;
  }
  showChunks(doc.citation ? 1 : page, doc.citation);
}

async function loadDocuments() {
  const generation = ++listRequest;
  const list = $('documents');
  const state = $('document-state');
  try {
    const result = await readJson('/workbench/library');
    if (generation !== listRequest) return;
    documents = result.documents;
    list.replaceChildren(...documents.map(doc => {
      const button = element('button', doc.file_name);
      const meta = [doc.category, doc.version, indexStatuses[doc.status] ?? doc.status,
        doc.enabled ? '已启用' : '已停用', `${doc.chunk_count} 个切片`];
      button.append(element('small', meta.filter(Boolean).join(' · ')));
      button.addEventListener('click', () => selectDocument(doc));
      return button;
    }));
    state.textContent = documents.length ? `${documents.length} 个文档版本` : '持久知识库中暂无文档。';
    if (selected?.pinned) {
      selectDocument(selected, currentPage);
    } else if (documents.length) {
      const next = documents.find(doc => doc.document_id === selected?.document_id) ?? documents[0];
      const same = next.document_id === selected?.document_id && next.version === selected.version;
      selectDocument(next, same ? currentPage : 1);
    } else {
      selected = null;
      ++chunkRequest;
      $('chunks').replaceChildren();
      $('chunks-title').textContent = '文档切片';
      $('selected-document').textContent = '';
      $('chunk-pages').hidden = $('retry-chunks').hidden = true;
      $('chunk-state').textContent = '暂无可查看的切片。';
    }
  } catch (error) {
    if (generation !== listRequest) return;
    state.textContent = `文档读取失败（${error.message}）。`;
    const retry = element('button', '重新读取文档');
    retry.addEventListener('click', loadDocuments);
    list.replaceChildren(retry);
  }
}

function movePage(page) {
  selected = { ...selected, citation: null };
  showChunks(page);
}
$('prev-chunks').addEventListener('click', () => movePage(currentPage - 1));
$('next-chunks').addEventListener('click', () => movePage(currentPage + 1));
$('retry-chunks').addEventListener('click', () => showChunks(selected.citation ? 1 : currentPage, selected.citation));
document.addEventListener('qa:documents-changed', loadDocuments);
document.addEventListener('qa:show-document', ({ detail: { documentId, version } }) => {
  const doc = documents.find(item => item.document_id === documentId);
  selectDocument({ document_id: documentId, version: version ?? doc?.version });
  $('chunks-title').scrollIntoView({ block: 'start' });
});
loadDocuments();
