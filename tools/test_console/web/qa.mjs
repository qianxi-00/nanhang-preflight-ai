// Module 2: 智能问答（问答调试与溯源 + 知识文档与切片库 + FAQ 管理）
import * as api from './api.mjs';
import {
  escapeHtml,
  formatBytes,
  formatDateTime,
  formatDurationMs,
  generateId,
  generateUuidV4,
  nextVersion,
  normalizeArrayPayload,
  parseFaqBatchInput,
  renderRichTextSafe,
  safeJsonStringify,
} from './utils.mjs';

const STAGE_META = [
  { key: 'faq_match', label: '标准问答匹配' },
  { key: 'document_search', label: '知识文档检索' },
  { key: 'answer_generation', label: '答案生成与核验' },
  { key: 'done', label: '完成' },
];

const STATUS_LABELS = {
  faq_answered: { text: '标准 QA 命中', cls: 'badge-purple' },
  supported: { text: '完整支撑', cls: 'badge-success' },
  partially_supported: { text: '部分覆盖', cls: 'badge-warning' },
  unsupported: { text: '无知识支撑', cls: 'badge-muted' },
  failed: { text: '处理失败', cls: 'badge-danger' },
};

const MAX_UPLOAD_BYTES = 100_000_000;
const ALLOWED_EXTS = ['.pdf', '.docx', '.doc', '.txt', '.md'];

function createSession(title = '新会话') {
  return {
    sessionId: generateUuidV4(),
    title,
    createdAt: new Date().toISOString(),
    turns: [], // { id, requestId, question, streaming, stages, stageTimes, activeStage, answerText, done, frames, error, latencyMs, selectedSourceIdx }
  };
}

function formatSourceShort(src, idx) {
  if (!src) return `[${idx + 1}]`;
  if (src.type === 'faq') {
    return `[${idx + 1}] 标准QA · ${src.faq_id} (${src.version || 'v1'})`;
  }
  const parts = [src.title || src.document_id];
  if (src.section) parts.push(src.section);
  if (src.clause) parts.push(`条款 ${src.clause}`);
  if (src.page) parts.push(`P${src.page}`);
  else if (src.start_line) parts.push(`L${src.start_line}${src.end_line && src.end_line !== src.start_line ? `-${src.end_line}` : ''}`);
  return `[${idx + 1}] ${parts.join(' · ')}`;
}

export function formatQaReadiness(data) {
  if (!data || typeof data !== 'object') {
    return { label: '状态未获取', cls: 'badge-muted', summary: '', detail: '' };
  }
  const faqCount = Number(data.enabled_faq_count ?? 0);
  const activeDocs = Number(data.active_doc_count ?? 0);
  const processingDocs = Number(data.processing_doc_count ?? 0);
  const failedDocs = Number(data.failed_doc_count ?? 0);
  const detail = String(data.detail || '');
  const parts = [`FAQ ${faqCount}`, `生效文档 ${activeDocs}`];
  if (processingDocs > 0) parts.push(`解析中 ${processingDocs}`);
  if (failedDocs > 0) parts.push(`失败 ${failedDocs}`);
  const summary = parts.join(' · ');
  if (data.ready) {
    if (detail === 'faq_only') {
      return { label: '仅 FAQ 就绪', cls: 'badge-warning', summary, detail };
    }
    return { label: '知识就绪', cls: 'badge-success', summary, detail };
  }
  if (detail === 'faq_snapshot_missing') {
    return { label: '未就绪 · FAQ 快照缺失', cls: 'badge-danger', summary, detail };
  }
  if (detail === 'documents_processing') {
    return { label: `未就绪 · 文档解析中 (${processingDocs})`, cls: 'badge-warning', summary, detail };
  }
  if (detail === 'no_active_documents') {
    return { label: '未就绪 · 无生效文档', cls: 'badge-danger', summary, detail };
  }
  return { label: detail ? `未就绪 · ${detail}` : '知识未就绪', cls: 'badge-danger', summary, detail };
}

export function initQaModule(root, { showToast, onHistoryChanged, chunkMaxChars = 600 } = {}) {
  const firstSession = createSession('默认会话 1');

  const state = {
    activeTab: 'chat', // 'chat' | 'library' | 'faqs'
    chunkMaxChars: Math.max(1, Number(chunkMaxChars) || 600),
    presets: { questions: [], faqs: [] },
    readiness: null,
    loadingReadiness: false,

    // Tab 1: Chat
    sessions: [firstSession],
    activeSessionId: firstSession.sessionId,
    draftQuestion: '',
    suggestions: [],
    suggestionIndex: -1,
    suggestionsOpen: false,
    abortController: null,

    // Tab 2: Library & Chunks
    ingestMode: 'upload', // 'upload' | 'url'
    uploadFile: null,
    uploadForm: {
      document_id: '',
      display_name: '',
      category: '运行手册',
      version: 'v1',
      auto_enable: true,
    },
    urlSyncForm: {
      document_id: '',
      operation: 'create',
      version: 'v1',
      file_name: '',
      file_url: '',
      category: '运行手册',
      auto_enable: true,
    },
    uploading: false,
    lastUploadResult: null,
    trackingDocId: '',
    trackingDocVersion: '',
    trackingStatus: null, // { status, error, detail }

    docsConnected: false,
    docsDetail: '',
    documents: [],
    loadingDocs: false,

    selectedDocId: '',
    selectedDocVersion: '',
    chunkQuery: '',
    chunkPage: 1,
    chunkPageSize: 20,
    chunkData: null, // { items, total, filtered_total, max_chars, chunk_max_chars, over_limit, page, page_size }
    loadingChunks: false,
    highlightQuote: '',

    // Tab 3: FAQs
    faqsConnected: false,
    faqsDetail: '',
    dbFaqs: [],
    localFaqs: [],
    loadingFaqs: false,
    faqFormOpen: false,
    faqEditingId: '',
    faqForm: {
      faq_id: '',
      version: 'v1',
      question: '',
      answer: '',
      category: '通用问答',
      keywords: '',
      auto_enable: true,
    },
    faqBatchOpen: false,
    faqBatchText: '',
    lastFaqSyncTrace: null,
  };

  let suggestTimer = null;
  let ingestPollTimer = null;
  let ingestPollBusy = false;
  let streamRenderTimer = null;
  let streamPendingTurn = null;

  function activeSession() {
    return state.sessions.find((s) => s.sessionId === state.activeSessionId) || state.sessions[0];
  }

  // ==================== Data Loaders ====================

  async function loadInitialData() {
    const [res] = await Promise.all([
      api.getQaPresets(),
      refreshReadiness({ silent: true }),
    ]);
    if (res.ok && res.body) {
      state.presets = {
        questions: Array.isArray(res.body.questions) ? res.body.questions : [],
        faqs: Array.isArray(res.body.faqs) ? res.body.faqs : [],
      };
    }
    render();
  }

  async function refreshReadiness({ silent = true } = {}) {
    state.loadingReadiness = true;
    const slot = root.querySelector('#qa-readiness-slot');
    if (!silent && slot) slot.innerHTML = renderReadinessPillHtml();
    try {
      const res = await api.getQaReadiness();
      if (res.ok && res.body && typeof res.body === 'object') {
        state.readiness = res.body;
      } else {
        state.readiness = null;
        if (!silent) {
          showToast(
            res.error || res.body?.message || res.body?.detail || (res.statusCode ? `HTTP ${res.statusCode}` : '刷新知识就绪状态失败'),
            'warning'
          );
        }
      }
    } finally {
      state.loadingReadiness = false;
      const targetSlot = root.querySelector('#qa-readiness-slot');
      if (targetSlot) targetSlot.innerHTML = renderReadinessPillHtml();
    }
  }

  function onActivate() {
    refreshReadiness({ silent: true });
    if (state.activeTab === 'library' && state.documents.length === 0) {
      refreshDocuments();
    } else if (state.activeTab === 'faqs' && state.dbFaqs.length === 0) {
      refreshFaqs();
    }
  }

  async function refreshDocuments({ silent = false } = {}) {
    if (!silent) {
      state.loadingDocs = true;
      render();
    }
    try {
      const res = await api.getLibraryDocuments();
      if (res.body && typeof res.body === 'object') {
        state.docsConnected = Boolean(res.body.connected);
        state.docsDetail = res.body.detail || '';
        if (Number(res.body.chunk_max_chars) > 0) {
          state.chunkMaxChars = Number(res.body.chunk_max_chars);
        }
        state.documents = normalizeArrayPayload(res.body, ['documents', 'items']);
      } else if (!silent) {
        showToast(res.error || '加载知识文档列表失败', 'danger');
      }
    } finally {
      state.loadingDocs = false;
      if (silent && state.activeTab === 'library' && root.querySelector('#qa-docs-tbody')) {
        patchLibraryDocsDom();
      } else {
        render();
      }
    }
  }

  async function loadChunks(docId, version = '', { page = 1, q = '', highlightQuote = '' } = {}) {
    if (!docId) return;
    state.selectedDocId = docId;
    state.selectedDocVersion = version || '';
    state.chunkPage = page;
    state.chunkQuery = q;
    state.highlightQuote = highlightQuote;
    state.loadingChunks = true;
    render();

    try {
      const res = await api.getLibraryChunks({
        document_id: docId,
        version: state.selectedDocVersion,
        page: state.chunkPage,
        page_size: state.chunkPageSize,
        q: state.chunkQuery,
      });
      if (res.ok && res.body) {
        if (Number(res.body.chunk_max_chars) > 0) {
          state.chunkMaxChars = Number(res.body.chunk_max_chars);
        }
        state.chunkData = res.body;
      } else {
        state.chunkData = null;
        showToast(res.error || '加载切片失败', 'danger');
      }
    } finally {
      state.loadingChunks = false;
      render();
    }
  }

  async function refreshFaqs({ silent = false } = {}) {
    if (!silent) {
      state.loadingFaqs = true;
      render();
    }
    try {
      const res = await api.getLibraryFaqs();
      if (res.body && typeof res.body === 'object') {
        state.faqsConnected = Boolean(res.body.connected);
        state.faqsDetail = res.body.detail || '';
        state.dbFaqs = normalizeArrayPayload(res.body, ['items', 'faqs']);
      } else if (!silent) {
        showToast(res.error || '加载 FAQ 列表失败', 'danger');
      }
    } finally {
      state.loadingFaqs = false;
      render();
    }
  }

  // ==================== Tab 1: Ask & Suggestions ====================

  function scheduleSuggestions(query) {
    if (suggestTimer) window.clearTimeout(suggestTimer);
    const trimmed = String(query || '').trim();
    if (!trimmed) {
      state.suggestions = [];
      state.suggestionsOpen = false;
      updateSuggestionsDom();
      return;
    }
    suggestTimer = window.setTimeout(async () => {
      const res = await api.getQaSuggestions(trimmed);
      if (res.ok && res.body) {
        state.suggestions = normalizeArrayPayload(res.body, ['items']);
        state.suggestionIndex = -1;
        state.suggestionsOpen = state.suggestions.length > 0;
        updateSuggestionsDom();
      }
    }, 240);
  }

  function updateSuggestionsDom() {
    const box = root.querySelector('#qa-suggestions-box');
    if (!box) return;
    if (!state.suggestionsOpen || state.suggestions.length === 0) {
      box.classList.add('hidden');
      box.innerHTML = '';
      return;
    }
    box.classList.remove('hidden');
    box.innerHTML = state.suggestions
      .map(
        (item, idx) => `
        <button type="button" class="suggestion-opt ${idx === state.suggestionIndex ? 'active' : ''}" data-pick-suggestion="${idx}">
          <span>${escapeHtml(item.question)}</span>
          <span class="badge badge-purple">标准QA · ${escapeHtml(item.faq_id)}</span>
        </button>
      `
      )
      .join('');
  }

  async function sendQuestion(customText = null) {
    const sess = activeSession();
    const q = String(customText !== null ? customText : state.draftQuestion).trim();
    if (!q) {
      showToast('请输入要提问的内容', 'warning');
      return;
    }
    if (state.abortController) {
      showToast('当前会话有正在进行的问答，请等待完成或先点击停止', 'warning');
      return;
    }

    state.draftQuestion = '';
    state.suggestions = [];
    state.suggestionsOpen = false;
    if (sess.turns.length === 0) {
      sess.title = q.length > 18 ? `${q.slice(0, 18)}…` : q;
    }

    const requestId = generateId('ask');
    const turn = {
      id: requestId,
      requestId,
      question: q,
      streaming: true,
      stages: [],
      stageTimes: {},
      activeStage: 'faq_match',
      answerText: '',
      done: null,
      frames: [],
      error: '',
      latencyMs: null,
      selectedSourceIdx: null,
    };
    sess.turns.push(turn);

    const controller = new AbortController();
    state.abortController = controller;
    render();
    scrollMessagesToBottom();

    try {
      const result = await api.askQaStream(
        {
          session_id: sess.sessionId,
          request_id: requestId,
          question: q,
        },
        {
          signal: controller.signal,
          onEvent: (evt) => {
            turn.frames.push({
              event: evt.event,
              elapsedMs: evt.elapsedMs,
              data: evt.data,
            });
            if (evt.event === 'progress' || evt.event === 'status' || evt.event === 'stage') {
              const stage = evt.data?.stage || evt.data?.status || '';
              if (stage) {
                if (!turn.stages.includes(stage)) turn.stages.push(stage);
                turn.stageTimes[stage] = evt.elapsedMs;
                turn.activeStage = stage;
              }
              updateTurnStagesDom(turn);
            } else if (evt.event === 'delta' || evt.event === 'chunk') {
              const deltaText = evt.data?.text ?? evt.data?.delta ?? '';
              if (deltaText) {
                turn.answerText += String(deltaText);
                scheduleStreamAnswerUpdate(turn);
              } else {
                updateTurnFrameCountDom(turn);
              }
            } else if (evt.event === 'done') {
              clearPendingStreamRender();
              turn.done = evt.data;
              turn.stageTimes.done = evt.elapsedMs;
              if (!turn.stages.includes('done')) turn.stages.push('done');
              turn.activeStage = 'done';
              if (evt.data?.answer) {
                turn.answerText = evt.data.answer;
              }
              updateTurnCardDom(turn);
              scrollMessagesToBottom();
            } else if (evt.event === 'error') {
              clearPendingStreamRender();
              turn.error = evt.data?.message || String(evt.rawData || 'SSE Error');
              updateTurnCardDom(turn);
              scrollMessagesToBottom();
            } else {
              updateTurnFrameCountDom(turn);
            }
          },
        }
      );
      turn.latencyMs = result.latencyMs;
      if (result.done) turn.done = result.done;
    } catch (err) {
      if (err?.name === 'AbortError') {
        turn.error = '已手动中止本轮流式接收。';
      } else {
        turn.error = err?.message || String(err);
        showToast(turn.error, 'danger', 4500);
      }
    } finally {
      clearPendingStreamRender();
      turn.streaming = false;
      state.abortController = null;
      if (state.activeTab === 'chat' && activeSession().sessionId === sess.sessionId) {
        updateTurnCardDom(turn);
        updateChatControlsDom(sess);
        scrollMessagesToBottom();
      } else {
        render();
      }
    }
  }

  function scrollMessagesToBottom() {
    const el = root.querySelector('#qa-messages-scroll');
    if (el) el.scrollTop = el.scrollHeight;
  }

  function clearPendingStreamRender() {
    if (streamRenderTimer) {
      window.clearTimeout(streamRenderTimer);
      streamRenderTimer = null;
    }
    streamPendingTurn = null;
  }

  function populateTurnFramesIfOpen(cardEl, turn) {
    const details = cardEl?.querySelector('details[data-turn-frames]');
    if (!details || !details.open) return;
    const pre = details.querySelector('[data-turn-frames-pre]');
    if (pre) {
      pre.textContent = safeJsonStringify({ request_id: turn.requestId, frames: turn.frames, done: turn.done });
    }
  }

  function updateTurnFrameCountDom(turn) {
    const cardEl = root.querySelector(`[data-turn-card="${turn.id}"]`);
    if (!cardEl) return;
    const countEl = cardEl.querySelector('[data-turn-frame-count]');
    if (countEl) countEl.textContent = String(turn.frames.length);
    populateTurnFramesIfOpen(cardEl, turn);
  }

  function updateTurnStagesDom(turn) {
    const cardEl = root.querySelector(`[data-turn-card="${turn.id}"]`);
    if (!cardEl) return;
    const stagesEl = cardEl.querySelector('[data-turn-stages]');
    if (stagesEl) stagesEl.innerHTML = renderTurnStagesHtml(turn);
    updateTurnFrameCountDom(turn);
  }

  function updateTurnAnswerDom(turn) {
    const cardEl = root.querySelector(`[data-turn-card="${turn.id}"]`);
    if (!cardEl) return;
    const answerEl = cardEl.querySelector('[data-turn-answer]');
    if (answerEl) {
      const sources = Array.isArray(turn.done?.sources) ? turn.done.sources : [];
      answerEl.innerHTML = turn.answerText
        ? renderRichTextSafe(turn.answerText, { enableCitations: sources.length > 0 })
        : '<span class="muted-text">正在检索并生成回答...</span>';
    }
    updateTurnFrameCountDom(turn);
  }

  function scheduleStreamAnswerUpdate(turn) {
    streamPendingTurn = turn;
    if (streamRenderTimer) return;
    streamRenderTimer = window.setTimeout(() => {
      streamRenderTimer = null;
      const pending = streamPendingTurn;
      streamPendingTurn = null;
      if (pending) {
        updateTurnAnswerDom(pending);
        scrollMessagesToBottom();
      }
    }, 40);
  }

  function updateChatControlsDom(sess) {
    const actionSlot = root.querySelector('[data-qa-composer-action]');
    if (actionSlot) {
      actionSlot.innerHTML = state.abortController
        ? '<button type="button" class="btn btn-danger-outline" data-qa-action="abort-ask" style="height:48px;">停止</button>'
        : '<button type="button" class="btn btn-primary" data-qa-action="send-ask" style="height:48px;padding:0 22px;">发送</button>';
    }
    const archiveSlot = root.querySelector('[data-qa-archive-slot]');
    if (archiveSlot) {
      archiveSlot.innerHTML =
        sess && sess.turns.length > 0 && !sess.turns.some((t) => t.streaming)
          ? '<button type="button" class="btn btn-secondary btn-sm" data-qa-action="archive-session">存为标杆</button>'
          : '';
    }
  }

  function updateTurnCardDom(turn) {
    const el = root.querySelector(`[data-turn-card="${turn.id}"]`);
    if (!el) return;
    const wasFramesOpen = Boolean(el.querySelector('details[data-turn-frames]')?.open);
    el.innerHTML = renderAssistantTurnInner(turn);
    if (wasFramesOpen) {
      const nextDetails = el.querySelector('details[data-turn-frames]');
      if (nextDetails) {
        nextDetails.open = true;
        populateTurnFramesIfOpen(el, turn);
      }
    }
  }

  async function jumpToChunkLibrary(src) {
    if (!src || src.type !== 'document') return;
    state.activeTab = 'library';
    // Choose a short reliable search keyword from quote or clause
    const rawQuote = String(src.quote || '').replace(/\s+/g, ' ').trim();
    const searchSeed = rawQuote.length > 18 ? rawQuote.slice(0, 18) : rawQuote || src.clause || '';
    render();
    if (state.documents.length === 0) {
      await refreshDocuments({ silent: true });
    }
    await loadChunks(src.document_id, src.version || '', {
      page: 1,
      q: searchSeed,
      highlightQuote: searchSeed,
    });
    showToast(`已定位到文档「${src.title || src.document_id}」切片库`, 'info');
  }

  // ==================== Tab 2: Upload, URL Sync & Polling ====================

  function stopIngestPolling() {
    if (ingestPollTimer) {
      window.clearInterval(ingestPollTimer);
      ingestPollTimer = null;
    }
    ingestPollBusy = false;
  }

  function patchLibraryDocsDom() {
    if (state.activeTab !== 'library') return;
    const trackingSlot = root.querySelector('#qa-tracking-slot');
    if (trackingSlot) trackingSlot.innerHTML = renderTrackingBannerHtml();
    const statusSlot = root.querySelector('#qa-docs-status-slot');
    if (statusSlot) statusSlot.innerHTML = renderDocsStatusHtml();
    const tbody = root.querySelector('#qa-docs-tbody');
    if (tbody) tbody.innerHTML = renderDocsTableBodyHtml();
  }

  function startIngestPolling(docId, version) {
    stopIngestPolling();
    state.trackingDocId = docId;
    state.trackingDocVersion = version;
    state.trackingStatus = { status: 'processing', error: null, detail: '已提交解析，正在轮询入库状态...' };

    let attempts = 0;
    const check = async () => {
      if (ingestPollBusy) return;
      ingestPollBusy = true;
      try {
        attempts += 1;
        const [docsRes, cbRes] = await Promise.all([
          api.getLibraryDocuments(),
          api.getCallbacks('qa'),
        ]);

        let terminal = false;
        if (docsRes.body && typeof docsRes.body === 'object') {
          state.docsConnected = Boolean(docsRes.body.connected);
          state.docsDetail = docsRes.body.detail || '';
          if (Number(docsRes.body.chunk_max_chars) > 0) {
            state.chunkMaxChars = Number(docsRes.body.chunk_max_chars);
          }
          state.documents = normalizeArrayPayload(docsRes.body, ['documents', 'items']);
          const match = state.documents.find(
            (d) => d.document_id === docId && (!version || d.version === version)
          );
          if (match && (match.status === 'completed' || match.status === 'failed')) {
            terminal = true;
            state.trackingStatus = {
              status: match.status,
              error: match.error,
              detail:
                match.status === 'completed'
                  ? `解析入库完成：共 ${match.chunk_count ?? 0} 个切片，最大 ${match.max_chunk_chars ?? 0} 字`
                  : match.error?.message || match.error || '文档解析失败',
            };
            showToast(
              match.status === 'completed'
                ? `文档「${match.display_name || docId}」入库成功（${match.chunk_count ?? 0} 切片）`
                : `文档解析失败：${state.trackingStatus.detail}`,
              match.status === 'completed' ? 'success' : 'danger',
              5500
            );
          }
        }

        if (!terminal && cbRes.ok) {
          const cbs = normalizeArrayPayload(cbRes.body, ['items']);
          const cbMatch = cbs.find(
            (c) => c.payload?.document_id === docId && (!version || c.payload?.version === version)
          );
          if (cbMatch && (cbMatch.payload.status === 'completed' || cbMatch.payload.status === 'failed')) {
            terminal = true;
            const err = cbMatch.payload.error;
            state.trackingStatus = {
              status: cbMatch.payload.status,
              error: err,
              detail:
                cbMatch.payload.status === 'completed'
                  ? '已收到解析完成回调（completed）'
                  : `${err?.code ? `[${err.code}] ` : ''}${err?.message || '解析失败'}`,
            };
            showToast(
              cbMatch.payload.status === 'completed'
                ? `文档 ${docId} 解析完成`
                : `文档解析失败：${state.trackingStatus.detail}`,
              cbMatch.payload.status === 'completed' ? 'success' : 'danger',
              5500
            );
          }
        }

        if (terminal || attempts >= 60) {
          stopIngestPolling();
        }
        patchLibraryDocsDom();
      } finally {
        ingestPollBusy = false;
      }
    };

    check();
    ingestPollTimer = window.setInterval(check, 1500);
  }

  function selectUploadFile(file) {
    if (!file) return;
    const lower = file.name.toLowerCase();
    if (!ALLOWED_EXTS.some((ext) => lower.endsWith(ext))) {
      showToast(`不支持的文件格式，请上传 ${ALLOWED_EXTS.join(' / ')}`, 'warning');
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      showToast(`文件超过 100MB 限制（当前 ${formatBytes(file.size)}）`, 'danger');
      return;
    }
    state.uploadFile = file;
    if (!state.uploadForm.display_name.trim()) {
      state.uploadForm.display_name = file.name;
    }
    render();
  }

  async function handleUploadSubmit() {
    if (!state.uploadFile) {
      showToast('请先选择或拖拽要上传的知识文档', 'warning');
      return;
    }
    state.uploading = true;
    render();
    try {
      const form = new FormData();
      form.append('file', state.uploadFile);
      if (state.uploadForm.document_id.trim()) form.append('document_id', state.uploadForm.document_id.trim());
      if (state.uploadForm.display_name.trim()) form.append('display_name', state.uploadForm.display_name.trim());
      form.append('category', state.uploadForm.category.trim() || '运行手册');
      form.append('version', state.uploadForm.version.trim() || 'v1');
      form.append('auto_enable', state.uploadForm.auto_enable ? 'true' : 'false');

      const res = await api.uploadQaDocument(form);
      state.lastUploadResult = res.data || res.body;
      if (!res.ok) {
        showToast(`上传或同步失败：${res.error || res.body?.message || res.statusCode}`, 'danger', 5000);
        return;
      }
      const docId = res.data?.document_id || state.uploadForm.document_id;
      const version = res.data?.version || state.uploadForm.version || 'v1';
      state.uploadFile = null;
      state.uploadForm.document_id = '';
      state.uploadForm.display_name = '';
      showToast(`文件已上传并推送解析（${docId} · ${version}），正在追踪入库状态...`, 'success');
      if (docId) {
        startIngestPolling(docId, version);
      }
    } finally {
      state.uploading = false;
      render();
    }
  }

  async function handleUrlSyncSubmit() {
    const f = state.urlSyncForm;
    if (!f.file_name.trim() || !f.file_url.trim()) {
      showToast('请填写文件名（含后缀）与文件下载 URL', 'warning');
      return;
    }
    const docId = f.document_id.trim() || generateId('doc');
    const ver = f.version.trim() || 'v1';
    const items = [
      {
        document_id: docId,
        operation: f.operation || 'create',
        version: ver,
        file_name: f.file_name.trim(),
        file_url: f.file_url.trim(),
        category: f.category.trim() || '运行手册',
      },
    ];
    if (f.auto_enable && f.operation === 'create') {
      items.push({
        document_id: docId,
        operation: 'enable',
        version: nextVersion(ver),
      });
    }
    const res = await api.syncDocuments(items);
    state.lastUploadResult = res.body;
    if (!res.ok) {
      showToast(`URL 同步失败：${res.error || res.statusCode}`, 'danger');
      return;
    }
    showToast(`已提交 URL 知识文档同步（${docId}）`, 'success');
    startIngestPolling(docId, ver);
  }

  async function handleDocStateOp(doc, operation) {
    if (operation === 'delete' && !window.confirm(`确认删除知识文档「${doc.display_name || doc.file_name || doc.document_id}」？`)) {
      return;
    }
    const nextVer = nextVersion(doc.operation_version || doc.version);
    const res = await api.syncDocuments([
      {
        document_id: doc.document_id,
        operation,
        version: nextVer,
      },
    ]);
    if (!res.ok) {
      showToast(`操作失败：${res.error || res.statusCode}`, 'danger');
      return;
    }
    const receipt = res.body?.items?.[0];
    if (receipt?.result === 'retry' && receipt.expected_version) {
      // Automatically retry once with server's expected_version
      const retryRes = await api.syncDocuments([
        {
          document_id: doc.document_id,
          operation,
          version: receipt.expected_version,
        },
      ]);
      if (!retryRes.ok || retryRes.body?.items?.[0]?.result !== 'ok') {
        showToast(`版本重试失败：${retryRes.body?.items?.[0]?.message || retryRes.error || '未知错误'}`, 'danger');
        return;
      }
    } else if (receipt && receipt.result !== 'ok') {
      showToast(`同步回执异常：${receipt.message || receipt.result}`, 'warning');
      return;
    }
    showToast(`文档 ${doc.document_id} 已执行 ${operation}`, 'success');
    await refreshDocuments({ silent: true });
  }

  // ==================== Tab 3: FAQs ====================

  function mergedFaqs() {
    if (state.faqsConnected) return state.dbFaqs;
    const map = new Map();
    for (const item of state.dbFaqs) map.set(item.faq_id, item);
    for (const item of state.localFaqs) map.set(item.faq_id, item);
    return Array.from(map.values());
  }

  function upsertLocalFaqCache(item, enabled = true) {
    const idx = state.localFaqs.findIndex((f) => f.faq_id === item.faq_id);
    const entry = { ...item, enabled };
    if (idx >= 0) state.localFaqs[idx] = { ...state.localFaqs[idx], ...entry };
    else state.localFaqs.unshift(entry);
  }

  async function submitFaqItems(items, successLabel) {
    const res = await api.syncFaqs(items);
    state.lastFaqSyncTrace = { request: { items }, response: res.body, status: res.statusCode };
    if (!res.ok) {
      showToast(`FAQ 同步失败：${res.error || res.statusCode}`, 'danger', 5000);
      render();
      return false;
    }
    const receipts = res.body?.items || [];
    const failed = receipts.filter((r) => r.result !== 'ok');
    if (failed.length) {
      showToast(`部分 FAQ 同步未成功：${failed.map((f) => `${f.faq_id || '?'}:${f.result}${f.expected_version ? `(期望${f.expected_version})` : ''}${f.message || ''}`).join('；')}`, 'warning', 5500);
    } else {
      showToast(successLabel || `已同步 ${items.length} 条 FAQ 操作`, 'success');
    }
    await refreshFaqs({ silent: true });
    render();
    return failed.length === 0;
  }

  async function handleFaqFormSave() {
    const f = state.faqForm;
    if (!f.question.trim() || !f.answer.trim()) {
      showToast('标准问题和标准答案不能为空', 'warning');
      return;
    }
    const isEdit = Boolean(state.faqEditingId);
    const faqId = isEdit ? state.faqEditingId : f.faq_id.trim() || generateId('faq');
    const ver = f.version.trim() || 'v1';
    const keywords = f.keywords
      .split(/[,，、;；]/)
      .map((s) => s.trim())
      .filter(Boolean);

    const payloadItem = {
      faq_id: faqId,
      operation: isEdit ? 'update' : 'create',
      version: ver,
      question: f.question.trim(),
      answer: f.answer.trim(),
    };
    if (f.category.trim()) payloadItem.category = f.category.trim();
    if (keywords.length) payloadItem.keywords = keywords;

    const batch = [payloadItem];
    if (!isEdit && f.auto_enable) {
      batch.push({
        faq_id: faqId,
        operation: 'enable',
        version: nextVersion(ver),
      });
    }

    const ok = await submitFaqItems(batch, isEdit ? `已更新 FAQ ${faqId}` : `已新增 FAQ ${faqId}`);
    if (ok) {
      upsertLocalFaqCache(
        {
          ...payloadItem,
          operation_version: !isEdit && f.auto_enable ? nextVersion(ver) : ver,
        },
        isEdit ? true : f.auto_enable
      );
      state.faqFormOpen = false;
      state.faqEditingId = '';
      render();
    }
  }

  async function handleFaqStateOp(faq, operation) {
    if (operation === 'delete' && !window.confirm(`确认删除标准问答「${faq.question}」？`)) {
      return;
    }
    const ver = nextVersion(faq.operation_version || faq.version);
    const res = await api.syncFaqs([{ faq_id: faq.faq_id, operation, version: ver }]);
    state.lastFaqSyncTrace = {
      request: { items: [{ faq_id: faq.faq_id, operation, version: ver }] },
      response: res.body,
      status: res.statusCode,
    };
    const receipt = res.body?.items?.[0];
    if (res.ok && receipt?.result === 'retry' && receipt.expected_version) {
      await submitFaqItems(
        [{ faq_id: faq.faq_id, operation, version: receipt.expected_version }],
        `FAQ ${faq.faq_id} 已执行 ${operation}`
      );
    } else if (!res.ok || (receipt && receipt.result !== 'ok')) {
      showToast(`FAQ 操作失败：${receipt?.message || res.error || receipt?.result}`, 'danger');
    } else {
      if (operation === 'delete') {
        state.localFaqs = state.localFaqs.filter((x) => x.faq_id !== faq.faq_id);
      } else {
        upsertLocalFaqCache({ ...faq, operation_version: ver }, operation === 'enable');
      }
      showToast(`FAQ ${faq.faq_id} 已执行 ${operation}`, 'success');
      await refreshFaqs({ silent: true });
    }
    render();
  }

  async function handleLoadSampleFaqs() {
    const samples = state.presets.faqs || [];
    if (samples.length === 0) {
      showToast('未获取到示例 FAQ 预设', 'warning');
      return;
    }
    const existingIds = new Set(mergedFaqs().map((f) => f.faq_id));
    const batch = [];
    for (const s of samples) {
      const faqId = existingIds.has(s.faq_id) ? generateId(s.faq_id) : s.faq_id || generateId('faq-sample');
      const createItem = {
        faq_id: faqId,
        operation: 'create',
        version: 'v1',
        question: s.question,
        answer: s.answer,
      };
      if (s.category) createItem.category = s.category;
      if (Array.isArray(s.keywords) && s.keywords.length) createItem.keywords = s.keywords;
      batch.push(createItem, { faq_id: faqId, operation: 'enable', version: 'v2' });
      upsertLocalFaqCache({ ...createItem, operation_version: 'v2' }, true);
    }
    await submitFaqItems(batch, `已导入并启用 ${samples.length} 条示例 FAQ`);
  }

  async function handleFaqBatchImport() {
    let parsed = [];
    try {
      parsed = parseFaqBatchInput(state.faqBatchText);
    } catch (err) {
      showToast(`批量导入格式解析失败：${err.message}`, 'danger');
      return;
    }
    if (parsed.length === 0) {
      showToast('未解析到有效的 FAQ 条目', 'warning');
      return;
    }
    const batch = [];
    for (const item of parsed) {
      const clean = {
        faq_id: item.faq_id,
        operation: item.operation || 'create',
        version: item.version || 'v1',
        question: item.question,
        answer: item.answer,
      };
      if (item.category) clean.category = item.category;
      if (item.keywords?.length) clean.keywords = item.keywords;
      batch.push(clean);
      if (clean.operation === 'create') {
        batch.push({ faq_id: clean.faq_id, operation: 'enable', version: nextVersion(clean.version) });
      }
      upsertLocalFaqCache(
        { ...clean, operation_version: clean.operation === 'create' ? nextVersion(clean.version) : clean.version },
        true
      );
    }
    const ok = await submitFaqItems(batch, `批量导入 ${parsed.length} 条 FAQ 成功`);
    if (ok) {
      state.faqBatchOpen = false;
      state.faqBatchText = '';
      render();
    }
  }

  // ==================== Rendering ====================

  function renderReadinessPillHtml() {
    const info = formatQaReadiness(state.readiness);
    const title = [info.summary, state.readiness?.faq_etag ? `etag: ${state.readiness.faq_etag}` : '']
      .filter(Boolean)
      .join(' | ');
    return `
      <button type="button" class="btn btn-ghost btn-sm" data-qa-action="refresh-readiness" title="${escapeHtml(title || '点击刷新知识库就绪状态')}" style="gap:6px;padding:4px 8px;">
        <span class="badge ${info.cls}">${escapeHtml(state.loadingReadiness ? '检测中...' : info.label)}</span>
        ${info.summary ? `<span class="text-xs muted-text">${escapeHtml(info.summary)}</span>` : ''}
      </button>
    `;
  }

  function renderSubtabs() {
    return `
      <div class="subtabs" style="align-items:center;">
        <button type="button" class="subtab-btn ${state.activeTab === 'chat' ? 'active' : ''}" data-qa-tab="chat">
          问答调试与溯源
        </button>
        <button type="button" class="subtab-btn ${state.activeTab === 'library' ? 'active' : ''}" data-qa-tab="library">
          知识文档与切片库
        </button>
        <button type="button" class="subtab-btn ${state.activeTab === 'faqs' ? 'active' : ''}" data-qa-tab="faqs">
          FAQ 管理
        </button>
        <span id="qa-readiness-slot" style="margin-left:auto;display:inline-flex;align-items:center;">
          ${renderReadinessPillHtml()}
        </span>
      </div>
    `;
  }

  function renderTurnStagesHtml(turn) {
    const done = turn.done;
    const statusInfo = done?.status
      ? Object.hasOwn(STATUS_LABELS, done.status)
        ? STATUS_LABELS[done.status]
        : { text: done.status, cls: 'badge-muted' }
      : null;
    const stageHtml = STAGE_META.map((st, idx) => {
      const seen = turn.stages.includes(st.key);
      const isActive = turn.streaming && turn.activeStage === st.key;
      const isDone = seen && (!turn.streaming || st.key !== turn.activeStage || st.key === 'done');
      const timeMs = turn.stageTimes[st.key];
      const cls = isActive ? 'active' : isDone ? 'done' : '';
      return `
        ${idx > 0 ? '<span class="stage-arrow">→</span>' : ''}
        <span class="stage-pill ${cls}">
          ${isActive ? '<span class="spinner" style="width:10px;height:10px;border-width:1.5px;"></span>' : isDone ? '✓' : '○'}
          ${escapeHtml(st.label)}
          ${timeMs !== undefined ? `<span class="mono">${escapeHtml(formatDurationMs(timeMs))}</span>` : ''}
        </span>
      `;
    }).join('');
    return `
      ${stageHtml}
      <span style="margin-left:auto;display:inline-flex;align-items:center;gap:6px;">
        ${statusInfo ? `<span class="badge ${statusInfo.cls}">${escapeHtml(statusInfo.text)}</span>` : ''}
        ${turn.latencyMs !== null ? `<span class="badge badge-muted mono">总耗时 ${escapeHtml(formatDurationMs(turn.latencyMs))}</span>` : ''}
      </span>
    `;
  }

  function renderAssistantTurnInner(turn) {
    const done = turn.done;
    const sources = Array.isArray(done?.sources) ? done.sources : [];
    const uncovered = Array.isArray(done?.uncovered) ? done.uncovered : [];
    const selectedSrc =
      turn.selectedSourceIdx !== null && sources[turn.selectedSourceIdx] ? sources[turn.selectedSourceIdx] : null;

    const answerHtml = turn.answerText
      ? renderRichTextSafe(turn.answerText, { enableCitations: sources.length > 0 })
      : turn.streaming
        ? '<span class="muted-text">正在检索并生成回答...</span>'
        : '<span class="muted-text">（无正文返回）</span>';

    return `
      <div class="stage-timeline" data-turn-stages>
        ${renderTurnStagesHtml(turn)}
      </div>

      ${turn.error ? `<div class="alert alert-danger mb-12">${escapeHtml(turn.error)}</div>` : ''}
      ${done?.status === 'failed' && done?.error
        ? `<div class="alert alert-danger mb-12"><strong>${escapeHtml(done.error.code || 'ERROR')}：</strong>${escapeHtml(done.error.message || '')}</div>`
        : ''}

      <div class="rich-text" data-turn-id="${escapeHtml(turn.id)}" data-turn-answer>${answerHtml}</div>

      ${uncovered.length > 0
        ? `
          <div class="alert alert-warning mt-12" style="flex-direction:column;gap:5px;">
            <div style="font-weight:700;">⚠ 资料未覆盖问题点（uncovered）</div>
            <ul style="margin:0;padding-left:18px;">
              ${uncovered.map((u) => `<li>${escapeHtml(u)}</li>`).join('')}
            </ul>
          </div>
        `
        : ''}

      ${sources.length > 0
        ? `
          <div class="sources-chips">
            ${sources
              .map(
                (src, idx) => `
                <button type="button" class="source-chip ${turn.selectedSourceIdx === idx ? 'active' : ''}" data-open-source="${escapeHtml(turn.id)}:${idx}">
                  ${escapeHtml(formatSourceShort(src, idx))}
                </button>
              `
              )
              .join('')}
          </div>
        `
        : ''}

      ${selectedSrc
        ? `
          <div class="source-preview-box">
            <div class="toolbar mb-8">
              <div>
                <strong style="color:var(--navy);">${escapeHtml(formatSourceShort(selectedSrc, turn.selectedSourceIdx))}</strong>
                <span class="mono text-xs muted-text" style="margin-left:8px;">
                  ${selectedSrc.type === 'faq' ? `FAQ ID: ${escapeHtml(selectedSrc.faq_id)}` : `${escapeHtml(selectedSrc.document_id)} · ${escapeHtml(selectedSrc.version || '')}`}
                </span>
              </div>
              <div class="toolbar-group">
                ${selectedSrc.type === 'document'
                  ? `<button type="button" class="btn btn-primary btn-sm" data-jump-chunk="${escapeHtml(turn.id)}:${turn.selectedSourceIdx}">在切片库中查看</button>`
                  : ''}
                <button type="button" class="icon-btn" data-close-source="${escapeHtml(turn.id)}" aria-label="关闭引文预览">✕</button>
              </div>
            </div>
            ${selectedSrc.type === 'document'
              ? `
                <div class="evidence-quote" style="background:#ffffff;">
                  <div class="rich-text">${renderRichTextSafe(selectedSrc.quote || '')}</div>
                </div>
                ${selectedSrc.preview_url
                  ? `<div class="text-xs muted-text mt-8">原件 URL：<span class="mono">${escapeHtml(selectedSrc.preview_url)}</span></div>`
                  : ''}
              `
              : `<div class="text-sm">该回答直接命中标准 FAQ（<span class="mono">${escapeHtml(selectedSrc.faq_id)}</span>，版本 <span class="mono">${escapeHtml(selectedSrc.version)}</span>）。</div>`}
          </div>
        `
        : ''}

      <details class="evidence-details mt-12" data-turn-frames="${escapeHtml(turn.id)}">
        <summary>查看原始 SSE 帧 (<span data-turn-frame-count>${turn.frames.length}</span>) 与 Done JSON</summary>
        <pre class="json-viewer mt-8" data-turn-frames-pre></pre>
      </details>
    `;
  }

  function renderChatTab() {
    const sess = activeSession();
    const firstFaqQ = state.presets.faqs?.[0]?.question || '';

    return `
      <div class="qa-chat-layout">
        <aside class="qa-sidebar">
          <div class="card card-pad">
            <div class="toolbar mb-12">
              <h3 class="card-title">调试会话</h3>
              <button type="button" class="btn btn-primary btn-sm" data-qa-action="new-session">+ 新建会话</button>
            </div>
            <div class="session-list">
              ${state.sessions
                .map(
                  (s) => `
                  <div class="session-item ${s.sessionId === sess.sessionId ? 'active' : ''}" data-select-session="${escapeHtml(s.sessionId)}">
                    <div style="min-width:0;flex:1;">
                      <div class="session-item-title">${escapeHtml(s.title)}</div>
                      <div class="text-xs muted-text">${s.turns.length} 轮对话</div>
                    </div>
                    ${state.sessions.length > 1
                      ? `<button type="button" class="icon-btn" data-delete-session="${escapeHtml(s.sessionId)}" title="删除会话" style="width:24px;height:24px;font-size:12px;">✕</button>`
                      : ''}
                  </div>
                `
                )
                .join('')}
            </div>
          </div>

          <div class="card card-pad">
            <h3 class="card-title mb-8">预置验证问题</h3>
            <p class="card-subtitle mb-12">一键发起 Q1 / Q2 / Q3 或标准 FAQ 测试。</p>
            ${state.presets.questions.length
              ? state.presets.questions
                  .map(
                    (q, idx) => `
                    <button type="button" class="qa-preset-item" data-preset-question="${idx}">
                      <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:3px;">
                        <strong class="text-xs" style="color:var(--navy);">${escapeHtml(q.label || q.id)}</strong>
                        ${q.tag ? `<span class="badge badge-primary">${escapeHtml(q.tag)}</span>` : ''}
                      </div>
                      <div class="text-xs muted-text">${escapeHtml(q.question)}</div>
                    </button>
                  `
                  )
                  .join('')
              : '<div class="text-xs muted-text">正在加载预置问题...</div>'}
            ${firstFaqQ
              ? `
                <button type="button" class="qa-preset-item" data-preset-faq-q="${escapeHtml(firstFaqQ)}">
                  <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:3px;">
                    <strong class="text-xs" style="color:var(--navy);">FAQ 命中测试</strong>
                    <span class="badge badge-purple">标准QA</span>
                  </div>
                  <div class="text-xs muted-text">${escapeHtml(firstFaqQ)}</div>
                </button>
              `
              : ''}
          </div>
        </aside>

        <div class="card qa-chat-main">
          <div class="card-header">
            <div>
              <h3 class="card-title">
                ${sess.isHistory ? '<span class="badge badge-pinned">历史回放</span> ' : ''}${escapeHtml(sess.title)}
              </h3>
              <p class="card-subtitle mono">session_id: ${escapeHtml(sess.sessionId)}</p>
            </div>
            <div class="toolbar-group">
              <span data-qa-archive-slot style="display:inline-flex;">
                ${sess.turns.length > 0 && !sess.turns.some((t) => t.streaming)
                  ? '<button type="button" class="btn btn-secondary btn-sm" data-qa-action="archive-session">存为标杆</button>'
                  : ''}
              </span>
              <button type="button" class="btn btn-ghost btn-sm" data-qa-action="copy-session-id">复制 Session ID</button>
              <button type="button" class="btn btn-secondary btn-sm" data-qa-action="clear-session-turns">${sess.isHistory ? '退出回放' : '清空当前消息'}</button>
            </div>
          </div>

          <div id="qa-messages-scroll" class="qa-messages">
            ${sess.turns.length === 0
              ? `
                <div style="margin:auto;text-align:center;max-width:460px;">
                  <div style="font-size:16px;font-weight:700;color:var(--navy);">航前协作智能问答与溯源调试</div>
                  <p class="muted-text mt-8">输入问题时自动触发标准问题联想（/api/qa/suggestions）；发送后实时展示 SSE 阶段流水线、带可点击溯源角标的回答与资料未覆盖提醒。</p>
                </div>
              `
              : sess.turns
                  .map(
                    (turn) => `
                    <div class="msg-user">${escapeHtml(turn.question)}</div>
                    <div class="msg-assistant" data-turn-card="${escapeHtml(turn.id)}">
                      ${renderAssistantTurnInner(turn)}
                    </div>
                  `
                  )
                  .join('')}
          </div>

          <div class="qa-composer">
            <div id="qa-suggestions-box" class="suggestions-dropdown hidden"></div>
            <div class="composer-row">
              <textarea id="qa-question-input" class="textarea" rows="2" style="min-height:48px;max-height:130px;flex:1;" placeholder="输入运行手册、应急处置或标准 QA 问题（Enter 发送，Shift+Enter 换行）...">${escapeHtml(state.draftQuestion)}</textarea>
              <span data-qa-composer-action style="display:inline-flex;">
                ${state.abortController
                  ? '<button type="button" class="btn btn-danger-outline" data-qa-action="abort-ask" style="height:48px;">停止</button>'
                  : '<button type="button" class="btn btn-primary" data-qa-action="send-ask" style="height:48px;padding:0 22px;">发送</button>'}
              </span>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  function renderTrackingBannerHtml() {
    if (!state.trackingStatus) return '';
    return `
      <div class="alert ${state.trackingStatus.status === 'completed' ? 'alert-success' : state.trackingStatus.status === 'failed' ? 'alert-danger' : 'alert-info'} mt-12">
        ${state.trackingStatus.status === 'processing' ? '<span class="spinner"></span>' : ''}
        <div>
          <strong>追踪文档 ${escapeHtml(state.trackingDocId)} (${escapeHtml(state.trackingDocVersion)})：</strong>
          ${escapeHtml(state.trackingStatus.detail)}
        </div>
      </div>
    `;
  }

  function renderDocsStatusHtml() {
    return `
      <h3 class="card-title">
        知识文档库
        <span class="badge ${state.docsConnected ? 'badge-success' : 'badge-warning'}">${state.docsConnected ? '数据库只读已连接' : '数据库未直连'}</span>
      </h3>
      ${state.docsDetail ? `<p class="card-subtitle">${escapeHtml(state.docsDetail)}</p>` : ''}
    `;
  }

  function renderDocsTableBodyHtml() {
    if (!state.documents.length) {
      return `<tr><td colspan="6" class="empty-cell">${state.loadingDocs ? '正在加载文档列表...' : '暂无知识文档，请在上方上传或点击刷新。'}</td></tr>`;
    }
    return state.documents
      .map((doc) => {
        const st = doc.status || 'unknown';
        const stCls = st === 'completed' ? 'badge-success' : st === 'failed' ? 'badge-danger' : 'badge-primary';
        const errMsg = typeof doc.error === 'object' ? doc.error?.message || doc.error?.code : doc.error;
        const maxC = doc.max_chunk_chars;
        const limit = Number(doc.chunk_max_chars || state.chunkMaxChars || 600);
        const overCount = Number(doc.over_limit ?? doc.over_1000 ?? 0);
        const over = overCount > 0 || (maxC !== null && maxC !== undefined && Number(maxC) > limit);
        const isSelected = state.selectedDocId === doc.document_id;
        return `
          <tr style="${isSelected ? 'background:var(--primary-soft);' : ''}">
            <td>
              <div style="font-weight:700;color:var(--ink-strong);">${escapeHtml(doc.display_name || doc.file_name || doc.document_id)}</div>
              <div class="text-xs muted-text">
                <span class="mono">${escapeHtml(doc.document_id)}</span> · ${escapeHtml(doc.category || '—')} · ${escapeHtml(doc.active_version || doc.version || 'v1')}
              </div>
              ${st === 'failed' && errMsg ? `<div class="text-xs" style="color:var(--crimson-dark);margin-top:3px;">${escapeHtml(errMsg)}</div>` : ''}
            </td>
            <td><span class="badge ${stCls}">${escapeHtml(st)}</span></td>
            <td><span class="badge ${doc.enabled ? 'badge-success' : 'badge-muted'}">${doc.enabled ? '启用' : '停用'}</span></td>
            <td class="num mono">${escapeHtml(doc.chunk_count ?? '—')}</td>
            <td class="num">
              ${maxC !== null && maxC !== undefined
                ? `<span class="badge ${over ? 'badge-danger' : 'badge-success'} mono">${escapeHtml(maxC)} ${over ? `>${limit}` : `≤${limit}`}</span>`
                : '<span class="muted-text">—</span>'}
            </td>
            <td>
              <div class="toolbar-group" style="gap:4px;">
                <button type="button" class="btn btn-secondary btn-sm" data-view-chunks="${escapeHtml(doc.document_id)}" data-view-version="${escapeHtml(doc.active_version || doc.version || '')}">切片</button>
                <button type="button" class="btn btn-ghost btn-sm" data-doc-op="${doc.enabled ? 'disable' : 'enable'}" data-doc-id="${escapeHtml(doc.document_id)}">${doc.enabled ? '停用' : '启用'}</button>
                <button type="button" class="btn btn-ghost btn-sm" style="color:var(--crimson-dark);" data-doc-op="delete" data-doc-id="${escapeHtml(doc.document_id)}">删除</button>
              </div>
            </td>
          </tr>
        `;
      })
      .join('');
  }

  function renderLibraryTab() {
    const chunkData = state.chunkData;
    const chunkItems = Array.isArray(chunkData?.items) ? chunkData.items : [];
    const totalFiltered = Number(chunkData?.filtered_total ?? chunkData?.total ?? chunkItems.length);
    const totalPages = Math.max(1, Math.ceil(totalFiltered / state.chunkPageSize));
    const chunkLimit = Number(chunkData?.chunk_max_chars || state.chunkMaxChars || 600);
    const chunkOverCount = Number(chunkData?.over_limit ?? chunkData?.over_1000 ?? 0);

    return `
      <!-- Upload / URL Sync Card -->
      <div class="card card-pad">
        <div class="toolbar">
          <div>
            <h3 class="card-title">知识文档入库与解析测试</h3>
            <p class="card-subtitle">支持直接上传本地文件（≤100MB，经控制台托管并推送给算法解析），或通过外部 URL 同步。</p>
          </div>
          <div class="segmented-control">
            <button type="button" class="seg-opt ${state.ingestMode === 'upload' ? 'active' : ''}" data-ingest-mode="upload">本地文件上传</button>
            <button type="button" class="seg-opt ${state.ingestMode === 'url' ? 'active' : ''}" data-ingest-mode="url">URL 同步文档</button>
          </div>
        </div>

        ${state.ingestMode === 'upload'
          ? `
            <div class="grid-2 mt-12">
              <div class="dropzone" data-qa-dropzone>
                <input type="file" class="hidden" id="qa-upload-file-input" accept=".pdf,.docx,.doc,.txt,.md" />
                ${state.uploadFile
                  ? `
                    <div class="dropzone-title" style="color:var(--primary);">${escapeHtml(state.uploadFile.name)}</div>
                    <div class="dropzone-hint">大小：${escapeHtml(formatBytes(state.uploadFile.size))} · 点击可更换文件</div>
                  `
                  : `
                    <div class="dropzone-title">拖拽知识文档到此处，或点击选择文件</div>
                    <div class="dropzone-hint">支持 .pdf / .docx / .doc / .txt / .md，单文件上限 100MB（扫描件 PDF 将返回中文 PARSE_FAILED 提示）</div>
                  `}
              </div>

              <div class="form-stack">
                <div class="grid-2">
                  <label class="field">
                    <span class="field-label">展示文件名 (display_name)</span>
                    <input type="text" class="input" data-upload-field="display_name" value="${escapeHtml(state.uploadForm.display_name)}" placeholder="默认取原文件名" />
                  </label>
                  <label class="field">
                    <span class="field-label">文档分类 (category)</span>
                    <input type="text" class="input" data-upload-field="category" value="${escapeHtml(state.uploadForm.category)}" placeholder="如 运行手册" />
                  </label>
                </div>
                <div class="grid-2">
                  <label class="field">
                    <span class="field-label">文档 ID (document_id，可选)</span>
                    <input type="text" class="input mono" data-upload-field="document_id" value="${escapeHtml(state.uploadForm.document_id)}" placeholder="留空自动生成" />
                  </label>
                  <label class="field">
                    <span class="field-label">初始版本</span>
                    <input type="text" class="input mono" data-upload-field="version" value="${escapeHtml(state.uploadForm.version)}" />
                  </label>
                </div>
                <div class="toolbar">
                  <label class="checkbox-row">
                    <input type="checkbox" data-upload-check="auto_enable" ${state.uploadForm.auto_enable ? 'checked' : ''} />
                    <span>入库时自动启用（create v1 + enable v2）</span>
                  </label>
                  <button type="button" class="btn btn-primary" data-qa-action="submit-upload" ${state.uploading ? 'disabled' : ''}>
                    ${state.uploading ? '上传并同步中...' : '上传并触发解析'}
                  </button>
                </div>
              </div>
            </div>
          `
          : `
            <div class="form-stack mt-12">
              <div class="grid-3">
                <label class="field">
                  <span class="field-label">文档 ID (留空自动生成)</span>
                  <input type="text" class="input mono" data-url-field="document_id" value="${escapeHtml(state.urlSyncForm.document_id)}" />
                </label>
                <label class="field">
                  <span class="field-label">操作类型</span>
                  <select class="select" data-url-field="operation">
                    <option value="create" ${state.urlSyncForm.operation === 'create' ? 'selected' : ''}>create（新增）</option>
                    <option value="update" ${state.urlSyncForm.operation === 'update' ? 'selected' : ''}>update（更新）</option>
                  </select>
                </label>
                <label class="field">
                  <span class="field-label">版本</span>
                  <input type="text" class="input mono" data-url-field="version" value="${escapeHtml(state.urlSyncForm.version)}" />
                </label>
              </div>
              <div class="grid-3">
                <label class="field">
                  <span class="field-label">文件名（须保留后缀）<span class="req">*</span></span>
                  <input type="text" class="input" data-url-field="file_name" value="${escapeHtml(state.urlSyncForm.file_name)}" placeholder="例如 客舱手册.pdf" />
                </label>
                <label class="field">
                  <span class="field-label">下载地址 file_url <span class="req">*</span></span>
                  <input type="url" class="input" data-url-field="file_url" value="${escapeHtml(state.urlSyncForm.file_url)}" placeholder="http://..." />
                </label>
                <label class="field">
                  <span class="field-label">分类</span>
                  <input type="text" class="input" data-url-field="category" value="${escapeHtml(state.urlSyncForm.category)}" />
                </label>
              </div>
              <div class="toolbar">
                <label class="checkbox-row">
                  <input type="checkbox" data-url-check="auto_enable" ${state.urlSyncForm.auto_enable ? 'checked' : ''} />
                  <span>create 后立即发送 enable</span>
                </label>
                <button type="button" class="btn btn-primary" data-qa-action="submit-url-sync">提交 URL 同步</button>
              </div>
            </div>
          `}

        <div id="qa-tracking-slot">${renderTrackingBannerHtml()}</div>
      </div>

      <!-- Split Pane: Document List & Chunk Browser -->
      <div class="library-split mt-16">
        <div class="card card-pad">
          <div class="toolbar mb-12">
            <div id="qa-docs-status-slot">
              ${renderDocsStatusHtml()}
            </div>
            <button type="button" class="btn btn-secondary btn-sm" data-qa-action="refresh-docs" ${state.loadingDocs ? 'disabled' : ''}>
              ${state.loadingDocs ? '刷新中...' : '刷新列表'}
            </button>
          </div>

          <div class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>文档名称 / ID</th>
                  <th>状态</th>
                  <th>启用</th>
                  <th class="num">切片</th>
                  <th class="num">最大字数</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody id="qa-docs-tbody">
                ${renderDocsTableBodyHtml()}
              </tbody>
            </table>
          </div>
        </div>

        <!-- Chunk Browser -->
        <div class="card card-pad">
          <div class="toolbar mb-12">
            <div>
              <h3 class="card-title">切片浏览器</h3>
              <p class="card-subtitle">${state.selectedDocId ? `文档 ${escapeHtml(state.selectedDocId)}${state.selectedDocVersion ? ` (${escapeHtml(state.selectedDocVersion)})` : ''}` : '从左侧文档点击「切片」即可检视切分质量与表格渲染'}</p>
            </div>
            ${chunkData
              ? `
                <div class="toolbar-group">
                  <span class="badge badge-navy">总切片 ${escapeHtml(chunkData.total ?? 0)}</span>
                  <span class="badge badge-primary">最大 ${escapeHtml(chunkData.max_chars ?? 0)} 字</span>
                  <span class="badge ${chunkOverCount > 0 ? 'badge-danger' : 'badge-success'}">超${escapeHtml(chunkLimit)}: ${escapeHtml(chunkOverCount)}</span>
                </div>
              `
              : ''}
          </div>

          ${state.selectedDocId
            ? `
              <div class="input-group mb-12">
                <input type="search" id="qa-chunk-search-input" class="input input-sm" value="${escapeHtml(state.chunkQuery)}" placeholder="在切片正文/章节/条款中搜索关键词..." />
                <button type="button" class="btn btn-primary btn-sm" data-qa-action="search-chunks">搜索</button>
                ${state.chunkQuery ? '<button type="button" class="btn btn-ghost btn-sm" data-qa-action="clear-chunk-search">清除</button>' : ''}
              </div>
              ${state.loadingChunks
                ? '<div class="empty-cell">正在加载切片...</div>'
                : chunkItems.length
                  ? `
                    <div style="max-height:580px;overflow-y:auto;padding-right:4px;">
                      ${chunkItems
                        .map((c) => {
                          const loc = c.locator || {};
                          const isHit =
                            state.highlightQuote &&
                            String(c.quote || '').includes(state.highlightQuote);
                          const charLen = c.char_len ?? (c.quote ? c.quote.length : 0);
                          return `
                            <div class="chunk-card ${isHit ? 'highlighted' : ''}">
                              <div class="chunk-head">
                                <div class="toolbar-group" style="gap:5px;">
                                  <span class="badge badge-navy mono">#${escapeHtml(c.position ?? '—')}</span>
                                  <span class="mono text-xs muted-text">${escapeHtml(c.chunk_id)}</span>
                                  ${loc.section ? `<span class="badge badge-primary">${escapeHtml(loc.section)}</span>` : ''}
                                  ${loc.clause ? `<span class="badge badge-muted">条款 ${escapeHtml(loc.clause)}</span>` : ''}
                                  ${loc.page ? `<span class="badge badge-purple">P${escapeHtml(loc.page)}</span>` : ''}
                                  ${loc.start_line ? `<span class="badge badge-muted">L${escapeHtml(loc.start_line)}-${escapeHtml(loc.end_line ?? loc.start_line)}</span>` : ''}
                                </div>
                                <span class="badge ${charLen > chunkLimit ? 'badge-danger' : 'badge-success'} mono">${escapeHtml(charLen)} 字</span>
                              </div>
                              <div class="rich-text text-sm">${renderRichTextSafe(c.quote || '', { highlightTerm: state.chunkQuery })}</div>
                            </div>
                          `;
                        })
                        .join('')}
                    </div>
                    <div class="toolbar mt-12">
                      <span class="text-xs muted-text">共 ${totalFiltered} 条匹配，第 ${state.chunkPage} / ${totalPages} 页</span>
                      <div class="toolbar-group">
                        <button type="button" class="btn btn-secondary btn-sm" data-chunk-page="${state.chunkPage - 1}" ${state.chunkPage <= 1 ? 'disabled' : ''}>上一页</button>
                        <button type="button" class="btn btn-secondary btn-sm" data-chunk-page="${state.chunkPage + 1}" ${state.chunkPage >= totalPages ? 'disabled' : ''}>下一页</button>
                      </div>
                    </div>
                  `
                  : '<div class="empty-cell">当前筛选条件下无匹配切片。</div>'}
            `
            : '<div class="empty-cell">请选择左侧任意已解析文档查看切片详情。</div>'}
        </div>
      </div>
    `;
  }

  function renderFaqsTab() {
    const list = mergedFaqs();
    return `
      <div class="card card-pad">
        <div class="toolbar">
          <div>
            <h3 class="card-title">
              标准问答（FAQ）管理
              <span class="badge ${state.faqsConnected ? 'badge-success' : 'badge-warning'}">${state.faqsConnected ? '数据库只读已连接' : '使用本地同步缓存'}</span>
            </h3>
            <p class="card-subtitle">通过 POST /api/qa/sync/faqs 推送增删改与启停操作，支持联想检索与问答优先命中。</p>
          </div>
          <div class="toolbar-group">
            <button type="button" class="btn btn-secondary btn-sm" data-qa-action="refresh-faqs" ${state.loadingFaqs ? 'disabled' : ''}>刷新</button>
            <button type="button" class="btn btn-secondary btn-sm" data-qa-action="load-sample-faqs">一键导入示例 FAQ</button>
            <button type="button" class="btn btn-secondary btn-sm" data-qa-action="toggle-faq-batch">批量导入</button>
            <button type="button" class="btn btn-primary btn-sm" data-qa-action="open-new-faq">+ 新增 FAQ</button>
          </div>
        </div>

        ${state.faqFormOpen
          ? `
            <div class="info-banner mt-16">
              <div class="toolbar mb-12">
                <strong style="color:var(--navy);">${state.faqEditingId ? `编辑 FAQ (${escapeHtml(state.faqEditingId)})` : '新增标准 FAQ'}</strong>
                <button type="button" class="icon-btn" data-qa-action="close-faq-form">✕</button>
              </div>
              <div class="form-stack">
                <div class="grid-3">
                  <label class="field">
                    <span class="field-label">FAQ ID（留空自动生成）</span>
                    <input type="text" class="input mono" data-faq-field="faq_id" value="${escapeHtml(state.faqForm.faq_id)}" ${state.faqEditingId ? 'disabled' : ''} />
                  </label>
                  <label class="field">
                    <span class="field-label">分类</span>
                    <input type="text" class="input" data-faq-field="category" value="${escapeHtml(state.faqForm.category)}" />
                  </label>
                  <label class="field">
                    <span class="field-label">操作版本</span>
                    <input type="text" class="input mono" data-faq-field="version" value="${escapeHtml(state.faqForm.version)}" />
                  </label>
                </div>
                <label class="field">
                  <span class="field-label">标准问题 <span class="req">*</span></span>
                  <input type="text" class="input" data-faq-field="question" value="${escapeHtml(state.faqForm.question)}" placeholder="请输入标准问法" />
                </label>
                <label class="field">
                  <span class="field-label">标准答案 <span class="req">*</span></span>
                  <textarea class="textarea" rows="3" data-faq-field="answer" placeholder="请输入标准回答正文">${escapeHtml(state.faqForm.answer)}</textarea>
                </label>
                <label class="field">
                  <span class="field-label">关键词标签（逗号分隔，用于候选召回）</span>
                  <input type="text" class="input" data-faq-field="keywords" value="${escapeHtml(state.faqForm.keywords)}" placeholder="例如 登机牌, 证照, 航前检查" />
                </label>
                <div class="toolbar">
                  ${!state.faqEditingId
                    ? `
                      <label class="checkbox-row">
                        <input type="checkbox" data-faq-check="auto_enable" ${state.faqForm.auto_enable ? 'checked' : ''} />
                        <span>创建后立即启用（create + enable）</span>
                      </label>
                    `
                    : '<span></span>'}
                  <div class="toolbar-group">
                    <button type="button" class="btn btn-ghost btn-sm" data-qa-action="close-faq-form">取消</button>
                    <button type="button" class="btn btn-primary btn-sm" data-qa-action="save-faq">保存并同步</button>
                  </div>
                </div>
              </div>
            </div>
          `
          : ''}

        ${state.faqBatchOpen
          ? `
            <div class="info-banner mt-16">
              <div class="toolbar mb-8">
                <strong style="color:var(--navy);">批量导入 FAQ（支持 JSON 数组或每行 “问题 || 答案 || 分类 || 关键词1,关键词2”）</strong>
                <button type="button" class="icon-btn" data-qa-action="toggle-faq-batch">✕</button>
              </div>
              <textarea class="textarea mono text-xs" rows="5" data-faq-batch-input placeholder="航前检查带什么证件？ || 需携带有效乘务员执照、体检合格证及空勤登机证。 || 航前准备 || 证件,执照">${escapeHtml(state.faqBatchText)}</textarea>
              <div class="toolbar mt-8">
                <span class="text-xs muted-text">新增条目会自动附带 enable 操作。</span>
                <button type="button" class="btn btn-primary btn-sm" data-qa-action="submit-faq-batch">执行批量同步</button>
              </div>
            </div>
          `
          : ''}

        <div class="table-wrap mt-16">
          <table class="data-table">
            <thead>
              <tr>
                <th>FAQ ID / 版本</th>
                <th>问题与答案</th>
                <th>分类 / 关键词</th>
                <th>状态</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              ${list.length
                ? list
                    .map(
                      (item) => `
                      <tr>
                        <td class="mono text-xs">
                          <div>${escapeHtml(item.faq_id)}</div>
                          <div class="muted-text">${escapeHtml(item.operation_version || item.version || 'v1')}</div>
                        </td>
                        <td>
                          <div style="font-weight:700;color:var(--ink-strong);">${escapeHtml(item.question)}</div>
                          <div class="text-xs muted-text mt-8" style="white-space:pre-wrap;">${escapeHtml(item.answer)}</div>
                        </td>
                        <td>
                          ${item.category ? `<span class="badge badge-navy">${escapeHtml(item.category)}</span>` : ''}
                          <div class="mt-8" style="display:flex;flex-wrap:wrap;gap:4px;">
                            ${(item.keywords || []).map((k) => `<span class="badge badge-muted">${escapeHtml(k)}</span>`).join('')}
                          </div>
                        </td>
                        <td><span class="badge ${item.enabled !== false ? 'badge-success' : 'badge-muted'}">${item.enabled !== false ? '已启用' : '已停用'}</span></td>
                        <td>
                          <div class="toolbar-group" style="gap:4px;">
                            <button type="button" class="btn btn-secondary btn-sm" data-faq-edit="${escapeHtml(item.faq_id)}">编辑</button>
                            <button type="button" class="btn btn-ghost btn-sm" data-faq-op="${item.enabled !== false ? 'disable' : 'enable'}" data-faq-id="${escapeHtml(item.faq_id)}">${item.enabled !== false ? '停用' : '启用'}</button>
                            <button type="button" class="btn btn-ghost btn-sm" style="color:var(--crimson-dark);" data-faq-op="delete" data-faq-id="${escapeHtml(item.faq_id)}">删除</button>
                          </div>
                        </td>
                      </tr>
                    `
                    )
                    .join('')
                : `<tr><td colspan="5" class="empty-cell">${state.loadingFaqs ? '正在加载 FAQ...' : '暂无 FAQ 记录，可点击右上角「一键导入示例 FAQ」或「新增 FAQ」。'}</td></tr>`}
            </tbody>
          </table>
        </div>

        ${state.lastFaqSyncTrace
          ? `
            <details class="evidence-details mt-16">
              <summary>查看最近一次 FAQ 同步请求与回执 JSON（HTTP ${escapeHtml(state.lastFaqSyncTrace.status)}）</summary>
              <pre class="json-viewer mt-8">${escapeHtml(safeJsonStringify(state.lastFaqSyncTrace))}</pre>
            </details>
          `
          : ''}
      </div>
    `;
  }

  function render() {
    let tabHtml = '';
    if (state.activeTab === 'chat') tabHtml = renderChatTab();
    else if (state.activeTab === 'library') tabHtml = renderLibraryTab();
    else tabHtml = renderFaqsTab();

    root.innerHTML = `${renderSubtabs()}${tabHtml}`;
    if (state.activeTab === 'chat') {
      updateSuggestionsDom();
    }
  }

  // ==================== Event Delegation ====================

  root.addEventListener('click', async (e) => {
    // Inline citation badge click inside rendered answer text
    const citeBtn = e.target.closest('.cite-badge');
    if (citeBtn) {
      const turnWrap = citeBtn.closest('[data-turn-id]');
      const turnId = turnWrap?.dataset.turnId;
      const idx = Number(citeBtn.dataset.citationIndex) - 1;
      const turn = activeSession().turns.find((t) => t.id === turnId);
      if (turn && idx >= 0 && turn.done?.sources?.[idx]) {
        turn.selectedSourceIdx = turn.selectedSourceIdx === idx ? null : idx;
        updateTurnCardDom(turn);
      }
      return;
    }

    const target = e.target.closest('button, [data-select-session], [data-qa-dropzone]');
    if (!target) return;

    if (target.dataset.qaTab) {
      state.activeTab = target.dataset.qaTab;
      render();
      if (state.activeTab === 'library' && state.documents.length === 0) await refreshDocuments();
      if (state.activeTab === 'faqs' && state.dbFaqs.length === 0) await refreshFaqs();
      return;
    }

    if (target.dataset.deleteSession) {
      e.stopPropagation();
      const id = target.dataset.deleteSession;
      if (state.sessions.length <= 1) return;
      state.sessions = state.sessions.filter((s) => s.sessionId !== id);
      if (state.activeSessionId === id) {
        state.activeSessionId = state.sessions[0].sessionId;
      }
      render();
      return;
    }

    if (target.dataset.selectSession) {
      state.activeSessionId = target.dataset.selectSession;
      render();
      return;
    }

    if (target.dataset.presetQuestion !== undefined) {
      const q = state.presets.questions[Number(target.dataset.presetQuestion)];
      if (q?.question) await sendQuestion(q.question);
      return;
    }

    if (target.dataset.presetFaqQ) {
      await sendQuestion(target.dataset.presetFaqQ);
      return;
    }

    if (target.dataset.pickSuggestion !== undefined) {
      const s = state.suggestions[Number(target.dataset.pickSuggestion)];
      if (s?.question) {
        state.draftQuestion = s.question;
        state.suggestionsOpen = false;
        const input = root.querySelector('#qa-question-input');
        if (input) {
          input.value = s.question;
          input.focus();
        }
        updateSuggestionsDom();
      }
      return;
    }

    if (target.dataset.openSource) {
      const [turnId, idxStr] = target.dataset.openSource.split(':');
      const idx = Number(idxStr);
      const turn = activeSession().turns.find((t) => t.id === turnId);
      if (turn) {
        turn.selectedSourceIdx = turn.selectedSourceIdx === idx ? null : idx;
        updateTurnCardDom(turn);
      }
      return;
    }

    if (target.dataset.closeSource) {
      const turn = activeSession().turns.find((t) => t.id === target.dataset.closeSource);
      if (turn) {
        turn.selectedSourceIdx = null;
        updateTurnCardDom(turn);
      }
      return;
    }

    if (target.dataset.jumpChunk) {
      const [turnId, idxStr] = target.dataset.jumpChunk.split(':');
      const turn = activeSession().turns.find((t) => t.id === turnId);
      const src = turn?.done?.sources?.[Number(idxStr)];
      if (src) await jumpToChunkLibrary(src);
      return;
    }

    if (target.dataset.ingestMode) {
      state.ingestMode = target.dataset.ingestMode;
      render();
      return;
    }

    if (target.hasAttribute('data-qa-dropzone') && !e.target.matches('input[type="file"]')) {
      root.querySelector('#qa-upload-file-input')?.click();
      return;
    }

    if (target.dataset.viewChunks) {
      await loadChunks(target.dataset.viewChunks, target.dataset.viewVersion || '', { page: 1, q: '' });
      return;
    }

    if (target.dataset.docOp) {
      const doc = state.documents.find((d) => d.document_id === target.dataset.docId);
      if (doc) await handleDocStateOp(doc, target.dataset.docOp);
      return;
    }

    if (target.dataset.chunkPage) {
      const nextPage = Number(target.dataset.chunkPage);
      if (nextPage >= 1) {
        await loadChunks(state.selectedDocId, state.selectedDocVersion, {
          page: nextPage,
          q: state.chunkQuery,
          highlightQuote: state.highlightQuote,
        });
      }
      return;
    }

    if (target.dataset.faqEdit) {
      const faq = mergedFaqs().find((f) => f.faq_id === target.dataset.faqEdit);
      if (faq) {
        state.faqEditingId = faq.faq_id;
        state.faqForm = {
          faq_id: faq.faq_id,
          version: nextVersion(faq.operation_version || faq.version),
          question: faq.question || '',
          answer: faq.answer || '',
          category: faq.category || '',
          keywords: Array.isArray(faq.keywords) ? faq.keywords.join(', ') : '',
          auto_enable: false,
        };
        state.faqFormOpen = true;
        render();
      }
      return;
    }

    if (target.dataset.faqOp) {
      const faq = mergedFaqs().find((f) => f.faq_id === target.dataset.faqId);
      if (faq) await handleFaqStateOp(faq, target.dataset.faqOp);
      return;
    }

    switch (target.dataset.qaAction) {
      case 'new-session': {
        const s = createSession(`会话 ${state.sessions.length + 1}`);
        state.sessions.unshift(s);
        state.activeSessionId = s.sessionId;
        render();
        break;
      }
      case 'copy-session-id':
        try {
          await navigator.clipboard.writeText(activeSession().sessionId);
          showToast('已复制 Session ID', 'success');
        } catch {
          showToast('当前环境不支持自动剪贴板', 'warning');
        }
        break;
      case 'archive-session': {
        const sess = activeSession();
        if (!sess.turns.length) {
          showToast('当前会话暂无问答记录可归档', 'warning');
          break;
        }
        const turnsPayload = sess.turns.map((t) => ({
          request_id: t.requestId || generateId('req'),
          question: t.question || '',
          status: t.done?.status || (t.error ? 'failed' : 'supported'),
          answer: t.done?.answer ?? t.answerText ?? '',
          sources: Array.isArray(t.done?.sources) ? t.done.sources : [],
          uncovered: Array.isArray(t.done?.uncovered) ? t.done.uncovered : [],
          error: t.done?.error || (t.error ? { code: 'ERROR', message: t.error } : null),
          latency_ms: t.latencyMs ?? null,
        }));
        const res = await api.archiveQaHistory({
          snapshot: {
            schema_version: 1,
            module: 'qa',
            session_id: sess.sessionId,
            title: sess.title,
            turns: turnsPayload,
          },
          title: sess.title,
          pinned: true,
        });
        if (!res.ok) {
          showToast(`存为 QA 标杆失败：${res.error || res.statusCode}`, 'danger');
        } else {
          showToast('已将当前 QA 会话存为置顶标杆', 'success');
          onHistoryChanged?.();
        }
        break;
      }
      case 'clear-session-turns': {
        const sess = activeSession();
        if (sess.isHistory) {
          exitHistoricalRecord();
        } else {
          sess.turns = [];
          render();
        }
        break;
      }
      case 'send-ask':
        await sendQuestion();
        break;
      case 'abort-ask':
        state.abortController?.abort();
        break;
      case 'submit-upload':
        await handleUploadSubmit();
        break;
      case 'submit-url-sync':
        await handleUrlSyncSubmit();
        break;
      case 'refresh-readiness':
        await refreshReadiness({ silent: false });
        break;
      case 'refresh-docs':
        await refreshDocuments();
        refreshReadiness({ silent: true });
        break;
      case 'search-chunks': {
        const qVal = root.querySelector('#qa-chunk-search-input')?.value?.trim() || '';
        await loadChunks(state.selectedDocId, state.selectedDocVersion, { page: 1, q: qVal });
        break;
      }
      case 'clear-chunk-search':
        await loadChunks(state.selectedDocId, state.selectedDocVersion, { page: 1, q: '' });
        break;
      case 'refresh-faqs':
        await refreshFaqs();
        refreshReadiness({ silent: true });
        break;
      case 'load-sample-faqs':
        await handleLoadSampleFaqs();
        break;
      case 'open-new-faq':
        state.faqEditingId = '';
        state.faqForm = {
          faq_id: '',
          version: 'v1',
          question: '',
          answer: '',
          category: '通用问答',
          keywords: '',
          auto_enable: true,
        };
        state.faqFormOpen = true;
        render();
        break;
      case 'close-faq-form':
        state.faqFormOpen = false;
        state.faqEditingId = '';
        render();
        break;
      case 'save-faq':
        await handleFaqFormSave();
        break;
      case 'toggle-faq-batch':
        state.faqBatchOpen = !state.faqBatchOpen;
        render();
        break;
      case 'submit-faq-batch':
        await handleFaqBatchImport();
        break;
      default:
        break;
    }
  });

  root.addEventListener('input', (e) => {
    const el = e.target;
    if (el.id === 'qa-question-input') {
      state.draftQuestion = el.value;
      scheduleSuggestions(el.value);
      return;
    }
    if (el.id === 'qa-chunk-search-input') {
      state.chunkQuery = el.value;
      return;
    }
    if (el.dataset.uploadField) {
      state.uploadForm[el.dataset.uploadField] = el.value;
      return;
    }
    if (el.dataset.urlField) {
      state.urlSyncForm[el.dataset.urlField] = el.value;
      return;
    }
    if (el.dataset.faqField) {
      state.faqForm[el.dataset.faqField] = el.value;
      return;
    }
    if (el.hasAttribute('data-faq-batch-input')) {
      state.faqBatchText = el.value;
    }
  });

  root.addEventListener('change', (e) => {
    const el = e.target;
    if (el.id === 'qa-upload-file-input' && el.files?.[0]) {
      selectUploadFile(el.files[0]);
      el.value = '';
      return;
    }
    if (el.dataset.uploadCheck) {
      state.uploadForm[el.dataset.uploadCheck] = el.checked;
      return;
    }
    if (el.dataset.urlCheck) {
      state.urlSyncForm[el.dataset.urlCheck] = el.checked;
      return;
    }
    if (el.dataset.faqCheck) {
      state.faqForm[el.dataset.faqCheck] = el.checked;
    }
  });

  root.addEventListener('keydown', async (e) => {
    const el = e.target;
    if (el.id === 'qa-question-input') {
      if (state.suggestionsOpen && state.suggestions.length > 0) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          state.suggestionIndex = (state.suggestionIndex + 1) % state.suggestions.length;
          updateSuggestionsDom();
          return;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          state.suggestionIndex = (state.suggestionIndex - 1 + state.suggestions.length) % state.suggestions.length;
          updateSuggestionsDom();
          return;
        }
        if (e.key === 'Escape') {
          state.suggestionsOpen = false;
          updateSuggestionsDom();
          return;
        }
        if (e.key === 'Enter' && !e.shiftKey && state.suggestionIndex >= 0) {
          e.preventDefault();
          const chosen = state.suggestions[state.suggestionIndex];
          if (chosen?.question) {
            state.draftQuestion = chosen.question;
            el.value = chosen.question;
          }
          state.suggestionsOpen = false;
          updateSuggestionsDom();
          return;
        }
      }
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        await sendQuestion();
      }
      return;
    }
    if (el.id === 'qa-chunk-search-input' && e.key === 'Enter') {
      e.preventDefault();
      await loadChunks(state.selectedDocId, state.selectedDocVersion, { page: 1, q: el.value.trim() });
    }
  });

  root.addEventListener('dragover', (e) => {
    const dz = e.target.closest('[data-qa-dropzone]');
    if (!dz) return;
    e.preventDefault();
    dz.classList.add('dragover');
  });

  root.addEventListener('dragleave', (e) => {
    const dz = e.target.closest('[data-qa-dropzone]');
    if (!dz) return;
    dz.classList.remove('dragover');
  });

  root.addEventListener('drop', (e) => {
    const dz = e.target.closest('[data-qa-dropzone]');
    if (!dz) return;
    e.preventDefault();
    dz.classList.remove('dragover');
    const file = e.dataTransfer?.files?.[0];
    if (file) selectUploadFile(file);
  });

  // Lazily serialize raw SSE frames JSON only when user opens the <details> panel.
  root.addEventListener(
    'toggle',
    (e) => {
      const details = e.target;
      if (!details?.matches?.('details[data-turn-frames]') || !details.open) return;
      const turnId = details.dataset.turnFrames;
      const turn = activeSession().turns.find((t) => t.id === turnId);
      const pre = details.querySelector('[data-turn-frames-pre]');
      if (turn && pre) {
        pre.textContent = safeJsonStringify({ request_id: turn.requestId, frames: turn.frames, done: turn.done });
      }
    },
    true
  );

  function loadHistoricalRecord(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return;
    const sid = String(snapshot.session_id || generateUuidV4());
    const rawTurns = Array.isArray(snapshot.turns) ? snapshot.turns : [];
    const mappedTurns = rawTurns.map((item, idx) => ({
      id: generateId(`hist-${idx + 1}`),
      requestId: item.request_id || `hist-req-${idx + 1}`,
      question: String(item.question || ''),
      streaming: false,
      stages: ['done'],
      stageTimes: {},
      activeStage: '',
      answerText: String(item.answer || ''),
      done: {
        request_id: item.request_id || `hist-req-${idx + 1}`,
        status: item.status || 'supported',
        answer: String(item.answer || ''),
        sources: Array.isArray(item.sources) ? item.sources : [],
        uncovered: Array.isArray(item.uncovered) ? item.uncovered : [],
        error: item.error || null,
      },
      frames: [],
      error: item.status === 'failed' ? item.error?.message || '处理失败' : '',
      latencyMs: item.latency_ms ?? null,
      selectedSourceIdx: -1,
    }));
    const existingIdx = state.sessions.findIndex((s) => s.sessionId === sid && s.isHistory);
    const histSession = {
      sessionId: sid,
      title: String(snapshot.title || mappedTurns[0]?.question || sid).slice(0, 40),
      createdAt: snapshot.created_at || new Date().toISOString(),
      turns: mappedTurns,
      isHistory: true,
      historyRecordId: snapshot.record_id || '',
    };
    if (existingIdx >= 0) {
      state.sessions[existingIdx] = histSession;
    } else {
      state.sessions.unshift(histSession);
    }
    state.activeTab = 'chat';
    state.activeSessionId = histSession.sessionId;
    render();
  }

  function exitHistoricalRecord() {
    const idx = state.sessions.findIndex((s) => s.sessionId === state.activeSessionId && s.isHistory);
    if (idx >= 0) {
      state.sessions.splice(idx, 1);
    }
    if (!state.sessions.length) {
      state.sessions.push(createSession('默认会话 1'));
    }
    state.activeSessionId = state.sessions[0].sessionId;
    render();
  }

  render();
  return { loadInitialData, onActivate, loadHistoricalRecord, exitHistoricalRecord };
}
