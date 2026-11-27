import { previewHref, readSse } from './sse.mjs';

const $ = id => document.getElementById(id);
const stages = { faq_match: '匹配标准 FAQ', document_search: '检索文档', answer_generation: '整理答案' };
const statuses = { faq_answered: '标准 FAQ', supported: '有依据', partially_supported: '部分有依据', unsupported: '无依据', failed: '问答失败' };
const session = crypto.randomUUID();
const question = $('question');
let state, active;

function element(tag, text, css) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (css) node.className = css;
  return node;
}

async function request(path, body, signal) {
  const headers = { 'X-QA-Workbench': '1', Accept: body ? 'text/event-stream' : 'application/json' };
  if (body) {
    headers['Content-Type'] = 'application/json';
    if (!state.library_chat && state.mode === 'demo') headers['X-QA-Source'] = 'demo';
  }
  const response = await fetch(path, { method: body ? 'POST' : 'GET', headers, signal,
    body: body && JSON.stringify(body), redirect: 'error', cache: 'no-store' });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(`HTTP ${response.status} ${error?.code ?? ''} ${error?.message ?? ''}`.trim());
  }
  return response;
}

function tell(text) {
  $('notice').textContent = text;
  $('notice').hidden = !text;
}

function updateSuggestions() {
  const query = question.value.trim().toLowerCase();
  const titles = state?.question_titles ?? [];
  const matches = query && !active ? titles.filter(title => title.toLowerCase().includes(query)).slice(0, 5) : [];
  const list = $('suggestions');
  list.replaceChildren(...matches.map(title => {
    const button = element('button', title);
    button.type = 'button';
    button.addEventListener('click', () => ask(title));
    return button;
  }));
  list.hidden = !matches.length;
}

function locatorText({ page, start_line, end_line, section, clause }) {
  const location = page ? `物理第 ${page} 页` : start_line ? `第 ${start_line}–${end_line ?? start_line} 行` : '';
  return [location, section, clause].filter(Boolean).join(' · ');
}

function libraryHref(source) {
  const query = new URLSearchParams({ document_id: source.document_id, version: source.version });
  // Keep excerpts out of requests and server access logs. Fragments are read only by the library page.
  const locator = new URLSearchParams();
  for (const key of ['format', 'page', 'start_line', 'end_line', 'section', 'clause', 'quote']) {
    if (source[key] != null && source[key] !== '') locator.set(key, source[key]);
  }
  return `/library?${query}#${locator}`;
}

function renderSources(result, list) {
  for (const [i, source] of result.sources.entries()) {
    const card = element('article', undefined, 'source');
    card.id = `${result.request_id}-source-${i + 1}`;
    const isFaq = source.type === 'faq';
    card.append(element('h3', isFaq ? '标准 FAQ' : `[${i + 1}] ${source.title}`),
      element('p', [isFaq ? source.faq_id : source.document_id, source.version, locatorText(source)].filter(Boolean).join(' · ')));
    if (!isFaq) {
      card.append(element('blockquote', source.quote));
      let href, label;
      if (state.library_chat) {
        href = libraryHref(source);
        label = '查看引用切片';
      } else if (state.mode === 'live') {
        href = previewHref(source);
        label = source.format === 'pdf' ? '打开 PDF 物理页' : '打开版本原件';
      } else if (state.preview_url === source.preview_url) {
        const preview = element('details');
        const lines = element('ol');
        preview.append(element('summary', '查看演示原件行定位'), lines);
        preview.addEventListener('toggle', async () => {
          if (!preview.open || lines.children.length) return;
          lines.textContent = '读取中…';
          try {
            const text = await (await request('/workbench/preview.txt')).text();
            lines.replaceChildren(...text.trimEnd().split('\n').map((line, n) =>
              element('li', line, n + 1 >= source.start_line && n + 1 <= source.end_line ? 'in-range' : '')));
          } catch (error) { lines.textContent = error.message; }
        });
        preview.className = 'preview';
        card.append(preview);
      }
      if (href) {
        const link = element('a', label);
        link.href = href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        card.append(link);
      }
    }
    list.append(card);
  }
  if (result.uncovered.length) {
    const items = element('ul', undefined, 'uncovered');
    items.append(...result.uncovered.map(text => element('li', `资料未覆盖 · ${text}`)));
    list.append(items);
  }
}

function createTurn(text) {
  const turn = { payload: { session_id: session, request_id: `qa-${crypto.randomUUID()}`, question: text },
    reply: element('div', undefined, 'answer-copy'), status: element('strong'), sources: element('div', undefined, 'sources'),
    events: element('ol', undefined, 'timeline'), replay: element('button', '重放本轮'), stop: element('button', '停止接收') };
  turn.status.setAttribute('role', 'status');
  const diagnostics = element('details', undefined, 'diagnostics');
  diagnostics.append(element('summary', '技术详情 · SSE'), element('p', `request_id · ${turn.payload.request_id}`, 'mono'),
    turn.events, turn.stop, turn.replay);
  turn.replay.addEventListener('click', () => run(turn));
  turn.stop.addEventListener('click', () => turn.controller?.abort());
  const head = element('div', undefined, 'answer-head');
  head.append(turn.status);
  const answer = element('div', undefined, 'answer-card');
  answer.append(head, turn.reply, turn.sources, diagnostics);
  const row = element('article', undefined, 'turn');
  row.append(element('div', text, 'prompt'), answer);
  $('empty').hidden = true;
  $('messages').append(row);
  row.scrollIntoView({ block: 'nearest' });
  return turn;
}

function onFrame(turn, name, data) {
  const row = element('li', undefined, name);
  const detail = element('details');
  const title = element('summary');
  title.append(element('code', name), element('span', stages[data?.stage] ?? ''),
    element('time', `+${Math.round(performance.now() - turn.started)} ms`));
  detail.append(title, element('pre', JSON.stringify(data, null, 2)));
  row.append(detail);
  turn.events.append(row);
  if (name === 'progress') turn.status.textContent = stages[data?.stage] ?? '正在检索';
  if (name === 'delta') {
    if (typeof data?.text !== 'string') throw new Error('无效的 delta.text。');
    turn.delta += data.text;
    turn.status.textContent = '接收正文';
    turn.reply.textContent = turn.delta;
  }
  if (name === 'done') {
    if (data?.request_id !== turn.payload.request_id || typeof data?.answer !== 'string' || !Array.isArray(data.sources) ||
        !Array.isArray(data.uncovered) || !Object.hasOwn(statuses, data.status)) throw new Error('done 帧的请求 ID 或数据格式不符合契约。');
    turn.reply.replaceChildren();
    for (const piece of data.answer.split(/(\[[1-9]\d*\])/)) {
      const mark = /^\[(\d+)\]$/.exec(piece);
      const source = mark && data.sources[Number(mark[1]) - 1];
      if (source?.type !== 'document') { turn.reply.append(piece); continue; }
      const link = element('a', piece, 'citation');
      link.setAttribute('aria-label', `查看引用 ${mark[1]}`);
      link.href = `#${data.request_id}-source-${mark[1]}`;
      if (state.library_chat) {
        link.href = libraryHref(source);
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
      }
      turn.reply.append(link);
    }
    turn.status.textContent = statuses[data.status];
    if (data.error) turn.reply.append(element('p', `${data.error.code} · ${data.error.message}`, 'answer-error'));
    if (turn.delta && turn.delta !== data.answer) turn.events.append(element('li', '已按 done.answer 对齐正文。'));
    renderSources(data, turn.sources);
  }
}

async function run(turn) {
  if (active) return;
  active = turn;
  turn.controller = new AbortController();
  turn.started = performance.now();
  turn.delta = '';
  turn.status.textContent = '等待回答…';
  turn.reply.replaceChildren();
  turn.sources.replaceChildren();
  turn.events.replaceChildren();
  turn.replay.hidden = $('send').disabled = true;
  turn.stop.hidden = false;
  updateSuggestions();
  try {
    const response = await request('/api/v1/qa/ask', turn.payload, turn.controller.signal);
    if (!response.body || response.headers.get('content-type')?.split(';')[0] !== 'text/event-stream') throw new Error('未收到 text/event-stream。');
    await readSse(response.body, (name, data) => onFrame(turn, name, data));
  } catch (error) {
    turn.status.textContent = turn.controller.signal.aborted ? '已停止接收' : '未能完成回答';
    if (!turn.controller.signal.aborted) turn.reply.append(element('p', error.message, 'answer-error'));
  } finally {
    active = undefined;
    turn.stop.hidden = true;
    turn.replay.hidden = $('send').disabled = false;
    updateSuggestions();
  }
}

function ask(value) {
  if (!state || active) return;
  const text = value.trim();
  if (!text || Array.from(text).length > 2000) {
    tell('请输入 1–2000 字的问题。');
    question.focus();
    return;
  }
  tell('');
  question.value = '';
  run(createTurn(text));
}

question.addEventListener('input', updateSuggestions);
question.addEventListener('keydown', event => {
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.isComposing) {
    event.preventDefault();
    $('ask-form').requestSubmit();
  }
});
$('ask-form').addEventListener('submit', event => { event.preventDefault(); ask(question.value); });

async function init() {
  state = await (await request('/workbench/state')).json();
  $('mode').textContent = state.library_chat ? '本地知识库' : state.mode === 'demo' ? '演示知识库' : '联调服务';
  $('browse-library').hidden = !state.library;
  $('send').disabled = false;
  updateSuggestions();
}
init().catch(error => { $('mode').textContent = '连接失败'; tell(error.message); });
