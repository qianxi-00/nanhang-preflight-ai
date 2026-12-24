// Application shell: bootstrap, passcode auth, module navigation, environment modal, HiAgent logs & history drawers.
import * as api from './api.mjs';
import { downloadSnapshotJson, escapeHtml, formatDateTime, formatDurationMs } from './utils.mjs';
import { initMeetingModule } from './meeting.mjs';
import { initQaModule } from './qa.mjs';
import { initRiskModule } from './risk.mjs';

const state = {
  config: null,
  activeModule: 'meeting',
  meetingApi: null,
  qaApi: null,
  riskApi: null,
  hiagentTimer: null,
  envDraftMode: 'same',
  history: {
    module: 'sop', // 'sop' | 'qa' | 'risk'
    q: '',
    source: 'all',
    hasMinutes: false,
    status: '',
    items: [],
    total: 0,
    archivedCount: 0,
    dbCount: 0,
    dbConnected: true,
    dbDetail: '',
    counts: { sop: 0, qa: 0, risk: 0 },
    debounceTimer: null,
  },
};

export function showToast(message, type = 'info', durationMs = 3400) {
  const container = document.getElementById('toast-container');
  if (!container) return;
  const el = document.createElement('div');
  el.className = `toast toast-${type}`;
  el.textContent = String(message);
  container.appendChild(el);
  window.setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity 0.2s ease';
    window.setTimeout(() => el.remove(), 220);
  }, durationMs);
}

function setActiveModule(moduleName) {
  state.activeModule = moduleName === 'qa' || moduleName === 'risk' ? moduleName : 'meeting';
  document.querySelectorAll('.switcher-btn').forEach((btn) => {
    const active = btn.dataset.module === state.activeModule;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.getElementById('module-meeting')?.classList.toggle('active', state.activeModule === 'meeting');
  document.getElementById('module-qa')?.classList.toggle('active', state.activeModule === 'qa');
  document.getElementById('risk-view')?.classList.toggle('active', state.activeModule === 'risk');
  if (state.activeModule === 'qa') {
    state.qaApi?.onActivate?.();
  } else if (state.activeModule === 'risk') {
    state.riskApi?.onActivate?.();
  }
}

function updateEnvPill() {
  const cfg = api.getEnvConfig();
  const label = document.getElementById('env-pill-label');
  const dot = document.getElementById('env-status-dot');
  if (!label || !dot) return;
  if (cfg.mode === 'custom' && cfg.targetUrl) {
    let host = cfg.targetUrl;
    try {
      host = new URL(cfg.targetUrl).host;
    } catch {
      // Keep raw URL
    }
    label.textContent = `自定义: ${host}`;
    dot.className = 'status-dot dot-warn';
  } else {
    label.textContent = '当前同环境';
    dot.className = 'status-dot dot-ok';
  }
}

function renderEnvModalMode(mode) {
  state.envDraftMode = mode === 'custom' ? 'custom' : 'same';
  document.querySelectorAll('#env-mode-segment .seg-opt').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.envMode === state.envDraftMode);
  });
  document.getElementById('env-same-info')?.classList.toggle('hidden', state.envDraftMode === 'custom');
  document.getElementById('env-custom-fields')?.classList.toggle('hidden', state.envDraftMode !== 'custom');
}

function openEnvModal() {
  const cfg = api.getEnvConfig();
  renderEnvModalMode(cfg.mode);
  const urlInput = document.getElementById('env-target-url');
  const sopInput = document.getElementById('env-sop-token');
  const qaInput = document.getElementById('env-qa-token');
  const riskInput = document.getElementById('env-risk-token');
  const tlsCheckbox = document.getElementById('env-ignore-tls');
  const asrInput = document.getElementById('env-asr-url');
  const asrHint = document.getElementById('env-asr-default-hint');
  if (urlInput) urlInput.value = cfg.targetUrl || '';
  if (sopInput) sopInput.value = cfg.sopToken || '';
  if (qaInput) qaInput.value = cfg.qaToken || '';
  if (riskInput) riskInput.value = cfg.riskToken || '';
  if (tlsCheckbox) tlsCheckbox.checked = !cfg.verifyTls;
  if (asrInput) asrInput.value = cfg.asrBaseUrl || '';

  const sameDetail = document.getElementById('env-same-detail');
  const def = state.config?.default_env || {};
  if (asrHint) {
    if (def.asr_base_url) {
      asrHint.textContent = `服务端默认：${def.asr_base_url}（留空即使用服务端默认，支持填写自定义内网地址覆盖）`;
    } else if (def.has_asr) {
      asrHint.textContent = '服务端已配置默认 ASR 地址（留空即沿用服务端默认，也可填写自定义地址覆盖）';
    } else {
      asrHint.textContent = '服务端未配置默认 ASR 地址，可直接填写内网 ASR 地址（如 http://192.168.16.105:18080）';
    }
  }
  if (sameDetail && state.config) {
    const target = def.api_base_url || state.config.default_target_url || '未配置默认目标 API';
    const extras = [
      def.has_risk_token ? 'Risk Token 已配置' : 'Risk Token 未配置',
      def.has_db ? '只读库已配置' : '只读库未配置',
      def.has_hiagent_mock ? 'HiAgent日志已配置' : 'HiAgent日志未配置',
      def.asr_base_url ? `离线ASR ${def.asr_base_url}` : def.has_asr ? '离线ASR已配置' : '离线ASR未配置',
      def.file_host_origin ? `文件源 ${def.file_host_origin}` : null,
    ].filter(Boolean);
    sameDetail.textContent = `默认转发地址：${target}（${extras.join(' · ')}）`;
  }
  document.getElementById('env-modal')?.classList.remove('hidden');
}

function closeModal(id) {
  document.getElementById(id)?.classList.add('hidden');
}

function readDraftEnvFromForm() {
  return {
    mode: state.envDraftMode,
    targetUrl: document.getElementById('env-target-url')?.value?.trim() || '',
    sopToken: document.getElementById('env-sop-token')?.value?.trim() || '',
    qaToken: document.getElementById('env-qa-token')?.value?.trim() || '',
    riskToken: document.getElementById('env-risk-token')?.value?.trim() || '',
    verifyTls: !(document.getElementById('env-ignore-tls')?.checked),
    asrBaseUrl: document.getElementById('env-asr-url')?.value?.trim().replace(/\/+$/, '') || '',
  };
}

function renderHealthResult(data) {
  const container = document.getElementById('env-health-result');
  if (!container) return;
  const items = [
    { key: 'api', label: '算法 API', info: data?.api },
    { key: 'db', label: '数据库只读 (MySQL/OceanBase)', info: data?.db },
    { key: 'hiagent_mock', label: 'HiAgent Mock', info: data?.hiagent_mock },
    { key: 'asr', label: 'ASR 服务', info: data?.asr },
  ];

  container.innerHTML = items
    .map(({ label, info }) => {
      if (!info) {
        return `<div class="health-card"><span class="health-name">${escapeHtml(label)}</span><span class="badge badge-muted">未返回</span></div>`;
      }
      const ok = Boolean(info.ok);
      const badgeCls = ok ? 'badge-success' : 'badge-danger';
      const statusText = ok
        ? info.latency_ms !== undefined && info.latency_ms !== null
          ? `正常 · ${formatDurationMs(info.latency_ms)}`
          : '已连通'
        : `异常${info.status ? ` (${info.status})` : ''}`;
      const detail = info.detail ? `<div class="text-xs muted-text" title="${escapeHtml(info.detail)}">${escapeHtml(String(info.detail).slice(0, 68))}</div>` : '';
      return `
        <div class="health-card">
          <span class="health-name">${escapeHtml(label)}</span>
          <div><span class="badge ${badgeCls}">${escapeHtml(statusText)}</span></div>
          ${detail}
        </div>
      `;
    })
    .join('');
}

async function runEnvHealthCheck() {
  const btn = document.getElementById('env-health-btn');
  const draft = readDraftEnvFromForm();
  if (draft.mode === 'custom' && !draft.targetUrl) {
    showToast('请先填写自定义环境的 API Base URL', 'warning');
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = '检测中...';
  }
  try {
    const res = await api.checkEnvHealth(draft);
    if (res.body && typeof res.body === 'object') {
      renderHealthResult(res.body);
      const apiOk = res.body.api?.ok;
      const dot = document.getElementById('env-status-dot');
      if (dot) {
        dot.className = `status-dot ${apiOk ? 'dot-ok' : 'dot-err'}`;
      }
      showToast(apiOk ? '目标环境测通成功' : '目标环境 API 测通失败，请检查地址或 TLS 配置', apiOk ? 'success' : 'danger');
    } else {
      showToast(res.error || '健康检测失败', 'danger');
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '一键测通 /healthz';
    }
  }
}

// ==================== HiAgent Proxy Logs Drawer ====================

function stopHiAgentAutoRefresh() {
  if (state.hiagentTimer) {
    window.clearInterval(state.hiagentTimer);
    state.hiagentTimer = null;
  }
}

function renderHiAgentLogs(payload) {
  const summaryEl = document.getElementById('hiagent-summary-strip');
  const tbody = document.getElementById('hiagent-logs-tbody');
  const updatedEl = document.getElementById('hiagent-updated-at');
  if (!summaryEl || !tbody) return;

  const summary = payload?.summary || {};
  const items = Array.isArray(payload?.items) ? payload.items : [];
  const thinkingSummary = summary.by_thinking
    ? `开 ${summary.by_thinking.enabled ?? 0} / 关 ${summary.by_thinking.disabled ?? 0}`
    : '—';

  summaryEl.innerHTML = `
    <div class="kpi-card kpi-primary"><span class="kpi-label">总调用</span><span class="kpi-value kpi-value-sm">${escapeHtml(summary.total ?? items.length)}</span></div>
    <div class="kpi-card kpi-emerald"><span class="kpi-label">成功</span><span class="kpi-value kpi-value-sm">${escapeHtml(summary.success ?? 0)}</span></div>
    <div class="kpi-card kpi-amber"><span class="kpi-label">中止</span><span class="kpi-value kpi-value-sm">${escapeHtml(summary.stopped ?? 0)}</span></div>
    <div class="kpi-card kpi-crimson"><span class="kpi-label">失败</span><span class="kpi-value kpi-value-sm">${escapeHtml(summary.failed ?? 0)}</span></div>
    <div class="kpi-card"><span class="kpi-label">平均耗时</span><span class="kpi-value kpi-value-sm">${escapeHtml(formatDurationMs(summary.avg_cost_ms))}</span></div>
    <div class="kpi-card"><span class="kpi-label">总 Token</span><span class="kpi-value kpi-value-sm">${escapeHtml((summary.total_tokens ?? 0).toLocaleString())}</span><span class="kpi-sub">Thinking: ${escapeHtml(thinkingSummary)}</span></div>
  `;

  if (updatedEl) {
    updatedEl.textContent = `最近更新：${formatDateTime(new Date())}`;
  }

  if (items.length === 0) {
    tbody.innerHTML = '<tr><td colspan="8" class="empty-cell">暂无匹配的 HiAgent 代理日志记录</td></tr>';
    return;
  }

  tbody.innerHTML = items
    .map((row) => {
      const status = String(row.status || 'unknown');
      const statusCls =
        status === 'succeeded' || status === 'success'
          ? 'badge-success'
          : status === 'stopped'
            ? 'badge-warning'
            : status === 'failed'
              ? 'badge-danger'
              : 'badge-muted';
      const thinkingVal = String(row.thinking || 'disabled');
      const thinkingCls = thinkingVal === 'enabled' ? 'badge-purple' : 'badge-muted';
      const cap = row.capability || '—';
      const runId = row.run_id || '—';
      return `
        <tr>
          <td class="mono text-xs">${escapeHtml(formatDateTime(row.timestamp))}</td>
          <td class="mono text-xs" title="${escapeHtml(runId)}">${escapeHtml(runId.length > 22 ? `${runId.slice(0, 22)}…` : runId)}</td>
          <td><span class="badge badge-navy">${escapeHtml(cap)}</span></td>
          <td><span class="badge ${thinkingCls}">${escapeHtml(thinkingVal)}</span></td>
          <td><span class="badge ${statusCls}">${escapeHtml(status)}</span></td>
          <td class="num mono">${escapeHtml(formatDurationMs(row.cost_ms))}</td>
          <td class="num mono">${escapeHtml(row.cost_token ?? '—')}</td>
          <td class="mono text-xs">${row.error_code ? `<span class="badge badge-danger">${escapeHtml(row.error_code)}</span>` : '<span class="muted-text">—</span>'}</td>
        </tr>
      `;
    })
    .join('');
}

async function fetchHiAgentLogs() {
  const errBox = document.getElementById('hiagent-error-box');
  const capability = document.getElementById('hiagent-filter-capability')?.value || '';
  const status = document.getElementById('hiagent-filter-status')?.value || '';
  const limit = Number(document.getElementById('hiagent-filter-limit')?.value || 50);

  errBox?.classList.add('hidden');
  const res = await api.getHiAgentLogs({ limit, capability, status });
  if (!res.ok) {
    if (errBox) {
      errBox.textContent = res.error || res.body?.detail || '无法获取 HiAgent 代理日志（可能未配置代理或目标不可达）。';
      errBox.classList.remove('hidden');
    }
    return;
  }
  renderHiAgentLogs(res.body);
}

function openHiAgentDrawer() {
  document.getElementById('hiagent-drawer')?.classList.remove('hidden');
  fetchHiAgentLogs();
}

function closeDrawer(id) {
  if (!id) return;
  document.getElementById(id)?.classList.add('hidden');
  if (id === 'hiagent-drawer') {
    stopHiAgentAutoRefresh();
    const autoBox = document.getElementById('hiagent-auto-refresh');
    if (autoBox) autoBox.checked = false;
  }
}

// ==================== Unified 3-Module History Records Drawer ====================

const HISTORY_SEARCH_PLACEHOLDERS = {
  sop: '搜索标题 / 航班号 / 会议ID / 乘务长...',
  qa: '搜索标题 / 问题内容 / Session ID...',
  risk: '搜索标题 / 航班号 / 规则名 / 错误码 / Request ID...',
};

const HISTORY_STATUS_OPTIONS = {
  qa: [
    ['', '全部状态'],
    ['supported', '完整支撑'],
    ['partially_supported', '部分覆盖'],
    ['faq_answered', '标准 QA 命中'],
    ['unsupported', '无知识支撑'],
    ['failed', '处理失败'],
  ],
  risk: [
    ['', '全部状态'],
    ['succeeded', '200 成功'],
    ['failed', '失败/报错'],
  ],
};

function updateHistoryCountBadge(total) {
  const badge = document.getElementById('history-count-badge');
  if (!badge) return;
  const n = Number(total);
  if (Number.isFinite(n) && n > 0) {
    badge.textContent = String(n);
    badge.classList.remove('hidden');
  } else {
    badge.textContent = '0';
    badge.classList.add('hidden');
  }
}

function updateHistoryTabCounts() {
  const { sop, qa, risk } = state.history.counts;
  const setTabCount = (mod, val) => {
    const el = document.getElementById(`history-tab-count-${mod}`);
    if (el) el.textContent = val > 0 ? `(${val})` : '';
  };
  setTabCount('sop', sop);
  setTabCount('qa', qa);
  setTabCount('risk', risk);
  updateHistoryCountBadge(sop + qa + risk);
}

function syncHistoryToolbarForModule() {
  const mod = state.history.module;
  document.querySelectorAll('#history-module-segment .seg-opt').forEach((btn) => {
    const active = btn.dataset.historyModule === mod;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  const searchInput = document.getElementById('history-search-input');
  if (searchInput) {
    searchInput.placeholder = HISTORY_SEARCH_PLACEHOLDERS[mod] || HISTORY_SEARCH_PLACEHOLDERS.sop;
  }
  const minutesWrap = document.getElementById('history-sop-minutes-wrap');
  if (minutesWrap) {
    minutesWrap.classList.toggle('hidden', mod !== 'sop');
  }
  const statusSelect = document.getElementById('history-status-filter');
  if (statusSelect) {
    const opts = HISTORY_STATUS_OPTIONS[mod];
    if (opts) {
      statusSelect.innerHTML = opts
        .map(([val, label]) => `<option value="${escapeHtml(val)}"${state.history.status === val ? ' selected' : ''}>${escapeHtml(label)}</option>`)
        .join('');
      statusSelect.classList.remove('hidden');
    } else {
      statusSelect.innerHTML = '';
      statusSelect.classList.add('hidden');
    }
  }
}

function setHistoryModule(mod, { fetchNow = true } = {}) {
  const normalized = mod === 'qa' || mod === 'risk' ? mod : 'sop';
  state.history.module = normalized;
  state.history.status = '';
  syncHistoryToolbarForModule();
  if (fetchNow) {
    fetchHistoryList();
  }
}

function resetHistoryState() {
  if (state.history.debounceTimer) {
    window.clearTimeout(state.history.debounceTimer);
    state.history.debounceTimer = null;
  }
  state.history.module = 'sop';
  state.history.q = '';
  state.history.source = 'all';
  state.history.hasMinutes = false;
  state.history.status = '';
  state.history.items = [];
  state.history.total = 0;
  state.history.archivedCount = 0;
  state.history.dbCount = 0;
  state.history.dbConnected = true;
  state.history.dbDetail = '';
  state.history.counts = { sop: 0, qa: 0, risk: 0 };

  const searchInput = document.getElementById('history-search-input');
  if (searchInput) searchInput.value = '';
  const minutesBox = document.getElementById('history-has-minutes');
  if (minutesBox) minutesBox.checked = false;
  document.querySelectorAll('#history-source-segment .seg-opt').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.historySource === 'all');
  });
  syncHistoryToolbarForModule();
  document.getElementById('history-error-box')?.classList.add('hidden');
  const metaBar = document.getElementById('history-meta-bar');
  if (metaBar) metaBar.innerHTML = '';
  const listEl = document.getElementById('history-list');
  if (listEl) listEl.innerHTML = '<div class="empty-cell">打开抽屉后自动加载历史测试记录</div>';
  updateHistoryTabCounts();
}

function renderHistoryMetaBar() {
  const metaBar = document.getElementById('history-meta-bar');
  if (!metaBar) return;
  const { total, archivedCount, dbCount, dbConnected, dbDetail } = state.history;
  const dbBadge = dbConnected
    ? '<span class="badge badge-success">实时库已连接</span>'
    : '<span class="badge badge-warning">实时库未连接</span>';
  const detailText = dbDetail
    ? `<span class="text-xs muted-text" title="${escapeHtml(dbDetail)}">${escapeHtml(dbDetail)}</span>`
    : '';
  metaBar.innerHTML = `
    <div class="toolbar-group">
      <span>共 <strong>${escapeHtml(total)}</strong> 条</span>
      <span class="badge badge-primary">已归档标杆 ${escapeHtml(archivedCount)}</span>
      <span class="badge badge-navy">实时库 ${escapeHtml(dbCount)}</span>
    </div>
    <div class="toolbar-group">
      ${dbBadge}
      ${detailText}
    </div>
  `;
}

function formatCovBadge(label, covText, msValue) {
  const hasCov = Boolean(covText);
  const dur = msValue !== null && msValue !== undefined ? ` · ${formatDurationMs(msValue)}` : '';
  return `<span class="badge ${hasCov ? 'badge-primary' : 'badge-muted'}">${escapeHtml(label)} ${escapeHtml(covText || '-')}${escapeHtml(dur)}</span>`;
}

function renderQaHistoryCard(item) {
  const recordId = String(item.record_id || '');
  const sessionId = String(item.session_id || '');
  const isPinned = Boolean(item.pinned);
  const isArchived = item.source === 'archived';
  const title = item.title || item.first_question || sessionId || recordId;
  const statusMap = {
    supported: ['完整支撑', 'badge-success'],
    partially_supported: ['部分覆盖', 'badge-warning'],
    faq_answered: ['标准 QA 命中', 'badge-purple'],
    unsupported: ['无知识支撑', 'badge-muted'],
    failed: ['处理失败', 'badge-danger'],
  };
  const [stLabel, stCls] = Object.hasOwn(statusMap, item.status)
    ? statusMap[item.status]
    : [item.status || '未知', 'badge-muted'];
  return `
    <div class="history-card ${isPinned ? 'is-pinned' : ''}" data-record-id="${escapeHtml(recordId)}">
      <div class="history-card-head">
        <div class="history-card-title-row">
          ${isPinned ? '<span class="badge badge-pinned">📌 置顶标杆</span>' : ''}
          <span class="badge ${isArchived ? 'badge-primary' : 'badge-navy'}">${isArchived ? '已归档' : '实时库'}</span>
          <span class="badge ${stCls}">${escapeHtml(stLabel)}</span>
          <span class="history-card-title">${escapeHtml(title)}</span>
        </div>
        <span class="text-xs muted-text">更新于 ${escapeHtml(formatDateTime(item.updated_at))}</span>
      </div>
      <div class="history-card-meta">
        <span>共 ${escapeHtml(item.turn_count ?? 0)} 轮对话</span>
        <span>引用来源 ${escapeHtml(item.source_count ?? 0)} 条</span>
        <span class="mono text-xs muted-text">${escapeHtml(sessionId)}</span>
      </div>
      ${item.notes ? `<div class="history-card-notes">${escapeHtml(item.notes)}</div>` : ''}
      <div class="history-card-footer">
        <div class="history-card-metrics">
          ${item.last_question ? `<span class="text-xs muted-text">末问：${escapeHtml(String(item.last_question).slice(0, 48))}</span>` : ''}
        </div>
        <div class="history-card-actions">
          <button type="button" class="btn btn-primary btn-sm" data-history-action="view" data-record-id="${escapeHtml(recordId)}">回放</button>
          ${!isArchived
            ? `<button type="button" class="btn btn-secondary btn-sm" data-history-action="archive" data-record-id="${escapeHtml(recordId)}" data-db-id="${escapeHtml(sessionId)}" data-title="${escapeHtml(title)}">设为标杆</button>`
            : ''}
          <button type="button" class="btn btn-secondary btn-sm" data-history-action="export" data-record-id="${escapeHtml(recordId)}" data-db-id="${escapeHtml(sessionId)}">导出 JSON</button>
          ${isArchived
            ? `<button type="button" class="btn btn-danger-outline btn-sm" data-history-action="delete" data-record-id="${escapeHtml(recordId)}" data-title="${escapeHtml(title)}">删除归档</button>`
            : ''}
        </div>
      </div>
    </div>
  `;
}

function renderRiskHistoryCard(item) {
  const recordId = String(item.record_id || '');
  const runId = String(item.run_id || '');
  const isPinned = Boolean(item.pinned);
  const isArchived = item.source === 'archived';
  const title = item.title || item.rule_name || item.rule_id || recordId;
  const ok = item.status === 'succeeded';
  const statusBadge = ok
    ? `<span class="badge badge-success">200 OK</span>`
    : `<span class="badge badge-danger">${escapeHtml(item.http_status || 'ERR')} ${escapeHtml(item.error_code || 'FAILED')}</span>`;
  const logic = item.combination_logic || 'SINGLE';
  return `
    <div class="history-card ${isPinned ? 'is-pinned' : ''}" data-record-id="${escapeHtml(recordId)}">
      <div class="history-card-head">
        <div class="history-card-title-row">
          ${isPinned ? '<span class="badge badge-pinned">📌 置顶标杆</span>' : ''}
          <span class="badge ${isArchived ? 'badge-primary' : 'badge-navy'}">${isArchived ? '已归档' : '实时库'}</span>
          ${statusBadge}
          <span class="badge badge-muted">${escapeHtml(logic)}</span>
          <span class="history-card-title">${escapeHtml(title)}</span>
        </div>
        <span class="text-xs muted-text">${escapeHtml(formatDateTime(item.updated_at))}</span>
      </div>
      <div class="history-card-meta">
        ${item.flight_no ? `<span>航班 ${escapeHtml(item.flight_no)}</span>` : ''}
        ${item.flight_date ? `<span>${escapeHtml(item.flight_date)}</span>` : ''}
        <span>因子 ${escapeHtml(item.factor_count ?? 0)} 项</span>
        ${item.processing_duration_ms !== null && item.processing_duration_ms !== undefined
          ? `<span>耗时 ${escapeHtml(formatDurationMs(item.processing_duration_ms))}</span>`
          : ''}
        <span class="mono text-xs muted-text">${escapeHtml(item.request_id || runId)}</span>
      </div>
      ${item.notes ? `<div class="history-card-notes">${escapeHtml(item.notes)}</div>` : ''}
      <div class="history-card-footer">
        <div class="history-card-metrics">
          ${ok
            ? `<span class="badge badge-primary">宣讲要点 ${escapeHtml(item.point_count ?? 0)} 条</span>
               <span class="badge badge-muted">手册依据 ${escapeHtml(item.reference_count ?? 0)} 条</span>`
            : `<span class="badge ${item.retryable ? 'badge-warning' : 'badge-danger'}">retryable: ${item.retryable ? 'true' : 'false'}</span>`}
          ${item.knowledge_truncated ? '<span class="badge badge-warning">知识已裁剪</span>' : ''}
        </div>
        <div class="history-card-actions">
          <button type="button" class="btn btn-primary btn-sm" data-history-action="view" data-record-id="${escapeHtml(recordId)}">${ok ? '回放/重测' : '查看/重试'}</button>
          ${!isArchived
            ? `<button type="button" class="btn btn-secondary btn-sm" data-history-action="archive" data-record-id="${escapeHtml(recordId)}" data-db-id="${escapeHtml(runId)}" data-title="${escapeHtml(title)}">设为标杆</button>`
            : ''}
          <button type="button" class="btn btn-secondary btn-sm" data-history-action="export" data-record-id="${escapeHtml(recordId)}" data-db-id="${escapeHtml(runId)}">导出 JSON</button>
          ${isArchived
            ? `<button type="button" class="btn btn-danger-outline btn-sm" data-history-action="delete" data-record-id="${escapeHtml(recordId)}" data-title="${escapeHtml(title)}">删除归档</button>`
            : ''}
        </div>
      </div>
    </div>
  `;
}

function renderHistoryList() {
  const listEl = document.getElementById('history-list');
  if (!listEl) return;
  const items = state.history.items;
  if (!items.length) {
    listEl.innerHTML = '<div class="empty-cell">暂无匹配的历史测试记录（可尝试切换筛选条件或导入快照 JSON）</div>';
    return;
  }
  if (state.history.module === 'qa') {
    listEl.innerHTML = items.map(renderQaHistoryCard).join('');
    return;
  }
  if (state.history.module === 'risk') {
    listEl.innerHTML = items.map(renderRiskHistoryCard).join('');
    return;
  }

  listEl.innerHTML = items
    .map((item) => {
      const recordId = String(item.record_id || '');
      const meetingId = String(item.meeting_id || '');
      const isPinned = Boolean(item.pinned);
      const isArchived = item.source === 'archived';
      const title = item.title || item.flight_no || meetingId || recordId;
      const flightMeta = [
        item.flight_no ? `航班 ${item.flight_no}` : '',
        item.route || '',
        item.aircraft_type || '',
        item.flight_date || '',
        item.crew_leader_name ? `乘务长 ${item.crew_leader_name}` : '',
      ].filter(Boolean);
      const segText = `主会 ${item.main_segment_count ?? 0} / 补录 ${item.supplement_segment_count ?? 0} 段`;
      const statusBadge = item.has_minutes
        ? '<span class="badge badge-success">已生成纪要</span>'
        : item.status
          ? `<span class="badge badge-muted">${escapeHtml(item.status)}</span>`
          : '';

      return `
        <div class="history-card ${isPinned ? 'is-pinned' : ''}" data-record-id="${escapeHtml(recordId)}">
          <div class="history-card-head">
            <div class="history-card-title-row">
              ${isPinned ? '<span class="badge badge-pinned">📌 置顶标杆</span>' : ''}
              <span class="badge ${isArchived ? 'badge-primary' : 'badge-navy'}">${isArchived ? '已归档' : '实时库'}</span>
              ${statusBadge}
              <span class="history-card-title">${escapeHtml(title)}</span>
              <span class="mono text-xs muted-text">${escapeHtml(meetingId)}</span>
            </div>
            <span class="text-xs muted-text">更新于 ${escapeHtml(formatDateTime(item.updated_at))}</span>
          </div>

          <div class="history-card-meta">
            ${flightMeta.map((m) => `<span>${escapeHtml(m)}</span>`).join('')}
            <span>${escapeHtml(segText)}</span>
          </div>

          ${item.notes ? `<div class="history-card-notes">${escapeHtml(item.notes)}</div>` : ''}

          <div class="history-card-footer">
            <div class="history-card-metrics">
              ${formatCovBadge('主会', item.main_cov, item.main_ms)}
              ${formatCovBadge('补录', item.supplement_cov, item.supplement_ms)}
              ${formatCovBadge('纪要', item.final_cov, item.minutes_ms)}
            </div>
            <div class="history-card-actions">
              <button type="button" class="btn btn-primary btn-sm" data-history-action="view" data-record-id="${escapeHtml(recordId)}">查看</button>
              ${!isArchived
                ? `<button type="button" class="btn btn-secondary btn-sm" data-history-action="archive" data-record-id="${escapeHtml(recordId)}" data-db-id="${escapeHtml(meetingId)}" data-meeting-id="${escapeHtml(meetingId)}" data-title="${escapeHtml(title)}">归档收藏</button>`
                : ''}
              <button type="button" class="btn btn-secondary btn-sm" data-history-action="export" data-record-id="${escapeHtml(recordId)}" data-db-id="${escapeHtml(meetingId)}" data-meeting-id="${escapeHtml(meetingId)}">导出 JSON</button>
              ${isArchived
                ? `<button type="button" class="btn btn-danger-outline btn-sm" data-history-action="delete" data-record-id="${escapeHtml(recordId)}" data-title="${escapeHtml(title)}">删除归档</button>`
                : ''}
            </div>
          </div>
        </div>
      `;
    })
    .join('');
}

async function fetchHistoryList({ silent = false } = {}) {
  const errBox = document.getElementById('history-error-box');
  errBox?.classList.add('hidden');
  const mod = state.history.module;
  let res;
  if (mod === 'qa') {
    res = await api.listQaHistory(
      { q: state.history.q, source: state.history.source, status: state.history.status, limit: 100 },
      { record: !silent }
    );
  } else if (mod === 'risk') {
    res = await api.listRiskHistory(
      { q: state.history.q, source: state.history.source, status: state.history.status, limit: 100 },
      { record: !silent }
    );
  } else {
    res = await api.listSopHistory(
      { q: state.history.q, source: state.history.source, has_minutes: state.history.hasMinutes, limit: 100 },
      { record: !silent }
    );
  }
  if (!res.ok || !res.body || typeof res.body !== 'object') {
    if (!silent && errBox) {
      errBox.textContent = res.error || res.body?.detail || '获取历史测试记录失败。';
      errBox.classList.remove('hidden');
    }
    return false;
  }

  const body = res.body;
  state.history.items = Array.isArray(body.items) ? body.items : [];
  state.history.total = Number(body.total ?? state.history.items.length) || 0;
  state.history.archivedCount = Number(body.archived_count ?? 0) || 0;
  state.history.dbCount = Number(body.db_count ?? 0) || 0;
  state.history.dbConnected = body.db_connected !== false;
  state.history.dbDetail = String(body.db_detail || '');

  if (!state.history.q && state.history.source === 'all' && !state.history.hasMinutes && !state.history.status) {
    state.history.counts[mod] = state.history.total;
    updateHistoryTabCounts();
  }
  renderHistoryMetaBar();
  renderHistoryList();
  return true;
}

async function preloadHistoryCount() {
  const res = await api.getHistoryCounts({ record: false });
  if (res?.ok && res.body && typeof res.body === 'object') {
    state.history.counts = {
      sop: Number(res.body.sop ?? 0) || 0,
      qa: Number(res.body.qa ?? 0) || 0,
      risk: Number(res.body.risk ?? 0) || 0,
    };
    updateHistoryTabCounts();
    return;
  }
  const [sopRes, qaRes, riskRes] = await Promise.all([
    api.listSopHistory({ limit: 100 }, { record: false }),
    api.listQaHistory({ limit: 100 }, { record: false }),
    api.listRiskHistory({ limit: 100 }, { record: false }),
  ]);
  const extractTotal = (r) => (r?.ok && r.body ? Number(r.body.total ?? r.body.items?.length ?? 0) || 0 : 0);
  state.history.counts = {
    sop: extractTotal(sopRes),
    qa: extractTotal(qaRes),
    risk: extractTotal(riskRes),
  };
  updateHistoryTabCounts();
}

function openHistoryDrawer() {
  const autoMod = state.activeModule === 'qa' ? 'qa' : state.activeModule === 'risk' ? 'risk' : 'sop';
  setHistoryModule(autoMod, { fetchNow: false });
  document.getElementById('history-drawer')?.classList.remove('hidden');
  fetchHistoryList();
}

async function handleImportHistoryFile(file) {
  if (!file) return;
  let parsed;
  try {
    const rawText = await file.text();
    parsed = JSON.parse(rawText);
  } catch {
    showToast('导入失败：文件不是有效的 JSON 格式', 'danger');
    return;
  }

  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    showToast('导入失败：JSON 根节点必须为对象', 'danger');
    return;
  }

  const rawSnap =
    parsed.snapshot && typeof parsed.snapshot === 'object' && !Array.isArray(parsed.snapshot)
      ? parsed.snapshot
      : parsed;

  let targetMod = state.history.module;
  if (rawSnap.module === 'qa' || (rawSnap.session_id && Array.isArray(rawSnap.turns))) {
    targetMod = 'qa';
  } else if (rawSnap.module === 'risk' || rawSnap.request_payload) {
    targetMod = 'risk';
  } else if (rawSnap.meeting_id) {
    targetMod = 'sop';
  }

  const cleanedSnapshot = { ...rawSnap };
  if (typeof cleanedSnapshot.record_id === 'string' && cleanedSnapshot.record_id.startsWith('db:')) {
    delete cleanedSnapshot.record_id;
  }
  cleanedSnapshot.source = 'archived';

  const payload = {
    snapshot: cleanedSnapshot,
    pinned: parsed.pinned !== undefined ? Boolean(parsed.pinned) : true,
  };
  if (typeof parsed.record_id === 'string' && parsed.record_id && !parsed.record_id.startsWith('db:')) {
    payload.record_id = parsed.record_id;
  }
  if (typeof parsed.title === 'string' && parsed.title.trim()) {
    payload.title = parsed.title.trim();
  }
  if (typeof parsed.notes === 'string' && parsed.notes.trim()) {
    payload.notes = parsed.notes.trim();
  }

  let res;
  if (targetMod === 'qa') {
    res = await api.archiveQaHistory(payload);
  } else if (targetMod === 'risk') {
    res = await api.archiveRiskHistory(payload);
  } else {
    if (!rawSnap.meeting_id || typeof rawSnap.meeting_id !== 'string') {
      showToast('导入失败：快照缺少有效的 meeting_id / session_id / request_payload 字段', 'danger');
      return;
    }
    res = await api.archiveSopHistory(payload);
  }
  if (!res.ok) {
    showToast(`导入快照失败：${res.error || res.body?.detail || res.statusCode}`, 'danger', 5000);
    return;
  }
  showToast('快照已成功导入并归档', 'success');
  if (targetMod !== state.history.module) {
    setHistoryModule(targetMod, { fetchNow: false });
  }
  await Promise.all([fetchHistoryList(), preloadHistoryCount()]);
}

async function handleHistoryCardAction(btn) {
  const mod = state.history.module;
  const action = btn.dataset.historyAction;
  const recordId = btn.dataset.recordId || '';
  const dbId = btn.dataset.dbId || btn.dataset.meetingId || '';
  const title = btn.dataset.title || dbId || recordId;
  if (!action || !recordId) return;

  const detailFn =
    mod === 'qa' ? api.getQaHistoryDetail : mod === 'risk' ? api.getRiskHistoryDetail : api.getSopHistoryDetail;
  const deleteFn =
    mod === 'qa' ? api.deleteQaHistory : mod === 'risk' ? api.deleteRiskHistory : api.deleteSopHistory;

  if (action === 'view') {
    btn.disabled = true;
    try {
      const res = await detailFn(recordId);
      if (!res.ok || !res.body) {
        showToast(`加载历史详情失败：${res.error || res.body?.detail || res.statusCode}`, 'danger');
        return;
      }
      if (mod === 'qa') {
        if (!state.qaApi?.loadHistoricalRecord) {
          showToast('智能问答模块尚未就绪', 'danger');
          return;
        }
        state.qaApi.loadHistoricalRecord(res.body);
        setActiveModule('qa');
      } else if (mod === 'risk') {
        if (!state.riskApi?.loadHistoricalRecord) {
          showToast('AI 风险解读模块尚未就绪', 'danger');
          return;
        }
        state.riskApi.loadHistoricalRecord(res.body);
        setActiveModule('risk');
      } else {
        if (!state.meetingApi?.loadHistoricalRecord) {
          showToast('会议工作台模块尚未就绪', 'danger');
          return;
        }
        state.meetingApi.loadHistoricalRecord(res.body);
        setActiveModule('meeting');
      }
      closeDrawer('history-drawer');
      showToast(`已载入历史记录：${res.body.title || dbId || recordId}`, 'info');
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (action === 'archive') {
    btn.disabled = true;
    try {
      let res;
      if (mod === 'qa') {
        res = await api.archiveQaHistory({ from_db_session_id: dbId, title: title || undefined, pinned: true });
      } else if (mod === 'risk') {
        res = await api.archiveRiskHistory({ from_db_run_id: dbId, title: title || undefined, pinned: true });
      } else {
        res = await api.archiveSopHistory({ from_db_meeting_id: dbId, title: title || undefined, pinned: false });
      }
      if (!res.ok) {
        showToast(`归档收藏失败：${res.error || res.body?.detail || res.statusCode}`, 'danger');
        return;
      }
      showToast(mod === 'sop' ? '已归档收藏为本地快照' : '已设为置顶标杆快照', 'success');
      if (mod === 'sop' && state.meetingApi?.getCurrentSnapshot?.()?.record_id === recordId) {
        state.meetingApi?.markHistoryArchived?.(res.body);
      }
      await Promise.all([fetchHistoryList(), preloadHistoryCount()]);
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (action === 'export') {
    btn.disabled = true;
    try {
      const res = await detailFn(recordId);
      if (!res.ok || !res.body) {
        showToast(`导出失败：${res.error || res.body?.detail || res.statusCode}`, 'danger');
        return;
      }
      downloadSnapshotJson(res.body, `${mod}-${dbId || recordId}`);
      showToast('快照 JSON 已开始下载', 'success');
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (action === 'delete') {
    const confirmed = window.confirm(`确认删除已归档历史记录「${title}」吗？此操作不可撤销。`);
    if (!confirmed) return;
    btn.disabled = true;
    try {
      const res = await deleteFn(recordId);
      if (!res.ok) {
        showToast(`删除归档失败：${res.error || res.body?.detail || res.statusCode}`, 'danger');
        return;
      }
      showToast('已删除归档记录', 'success');
      await Promise.all([fetchHistoryList(), preloadHistoryCount()]);
    } finally {
      btn.disabled = false;
    }
  }
}

// ==================== Auth ====================

function showAuthOverlay(show) {
  const el = document.getElementById('auth-overlay');
  el?.classList.toggle('hidden', !show);
  if (show) {
    const input = document.getElementById('auth-passcode');
    if (input) {
      input.value = '';
      window.setTimeout(() => input.focus(), 50);
    }
  }
}

async function bootstrapModules() {
  const meetingRoot = document.getElementById('module-meeting');
  const qaRoot = document.getElementById('module-qa');
  const riskRoot = document.getElementById('risk-view');
  const notifyHistoryChanged = () => {
    preloadHistoryCount();
    const drawer = document.getElementById('history-drawer');
    if (drawer && !drawer.classList.contains('hidden')) {
      fetchHistoryList({ silent: true });
    }
  };
  if (!state.meetingApi && meetingRoot) {
    try {
      const envCfg = api.getEnvConfig();
      const hasAsr = Boolean(envCfg.asrBaseUrl || state.config?.default_env?.has_asr);
      state.meetingApi = initMeetingModule(meetingRoot, {
        showToast,
        onHistoryChanged: notifyHistoryChanged,
        hasAsr,
      });
    } catch (err) {
      meetingRoot.innerHTML = `<div class="card card-pad"><div class="alert alert-danger">会议流程模块初始化失败：${escapeHtml(err?.message || String(err))}</div></div>`;
      console.error('initMeetingModule failed:', err);
    }
  }
  if (!state.qaApi && qaRoot) {
    try {
      const chunkMaxChars = Number(
        state.config?.qa_chunk_max_chars || state.config?.default_env?.qa_chunk_max_chars || 600
      );
      state.qaApi = initQaModule(qaRoot, {
        showToast,
        onHistoryChanged: notifyHistoryChanged,
        chunkMaxChars,
      });
    } catch (err) {
      qaRoot.innerHTML = `<div class="card card-pad"><div class="alert alert-danger">智能问答模块初始化失败：${escapeHtml(err?.message || String(err))}</div></div>`;
      console.error('initQaModule failed:', err);
    }
  }
  if (!state.riskApi && riskRoot) {
    try {
      state.riskApi = initRiskModule(riskRoot, { showToast, onHistoryChanged: notifyHistoryChanged });
    } catch (err) {
      riskRoot.innerHTML = `<div class="card card-pad"><div class="alert alert-danger">AI 风险解读模块初始化失败：${escapeHtml(err?.message || String(err))}</div></div>`;
      console.error('initRiskModule failed:', err);
    }
  }
  await Promise.allSettled([
    state.meetingApi?.loadInitialData?.(),
    state.qaApi?.loadInitialData?.(),
    state.riskApi?.loadInitialData?.(),
    preloadHistoryCount(),
  ]);
}

async function checkConfigAndBoot() {
  const res = await api.getConfig();
  state.config = res.body || {};
  const authRequired = Boolean(state.config.auth_required);
  const authenticated = Boolean(state.config.authenticated);

  document.getElementById('logout-btn')?.classList.toggle('hidden', !authRequired || !authenticated);

  if (authRequired && !authenticated) {
    showAuthOverlay(true);
    return;
  }
  showAuthOverlay(false);
  await bootstrapModules();
}

function bindGlobalEvents() {
  // Module switcher
  document.querySelectorAll('.switcher-btn').forEach((btn) => {
    btn.addEventListener('click', () => setActiveModule(btn.dataset.module));
  });

  // Environment modal
  document.getElementById('env-pill-btn')?.addEventListener('click', openEnvModal);
  document.querySelectorAll('#env-mode-segment .seg-opt').forEach((btn) => {
    btn.addEventListener('click', () => renderEnvModalMode(btn.dataset.envMode));
  });
  document.getElementById('env-asr-reset-btn')?.addEventListener('click', () => {
    const asrInput = document.getElementById('env-asr-url');
    if (asrInput) asrInput.value = '';
    showToast('已清空自定义 ASR 地址，保存后将恢复服务端默认', 'info');
  });
  document.getElementById('env-health-btn')?.addEventListener('click', runEnvHealthCheck);
  document.getElementById('env-save-btn')?.addEventListener('click', () => {
    const draft = readDraftEnvFromForm();
    if (draft.mode === 'custom' && !draft.targetUrl) {
      showToast('自定义目标环境必须填写 API Base URL', 'warning');
      return;
    }
    if (draft.asrBaseUrl && !/^https?:\/\/[^/\s]+/i.test(draft.asrBaseUrl)) {
      showToast('ASR 服务地址必须以 http:// 或 https:// 开头', 'warning');
      return;
    }
    api.saveEnvConfig(draft);
    const effectiveHasAsr = Boolean(draft.asrBaseUrl || state.config?.default_env?.has_asr);
    state.meetingApi?.setAsrEnabled?.(effectiveHasAsr);
    updateEnvPill();
    closeModal('env-modal');
    preloadHistoryCount();
    const historyDrawer = document.getElementById('history-drawer');
    if (historyDrawer && !historyDrawer.classList.contains('hidden')) {
      fetchHistoryList();
    }
    const asrNote = draft.asrBaseUrl ? ` · ASR: ${draft.asrBaseUrl}` : '';
    showToast(
      draft.mode === 'custom'
        ? `已切换至自定义环境：${draft.targetUrl}${asrNote}`
        : `已保存环境配置（当前同环境${asrNote}）`,
      'success'
    );
  });

  // Modal close buttons & backdrop clicks
  document.querySelectorAll('[data-close-modal]').forEach((btn) => {
    btn.addEventListener('click', () => closeModal(btn.dataset.closeModal));
  });
  document.getElementById('env-modal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeModal('env-modal');
  });

  // Drawers (generic close by data-close-drawer + backdrop click)
  document.querySelectorAll('[data-close-drawer]').forEach((btn) => {
    btn.addEventListener('click', () => closeDrawer(btn.dataset.closeDrawer));
  });
  document.querySelectorAll('.drawer-backdrop').forEach((backdrop) => {
    backdrop.addEventListener('click', (e) => {
      if (e.target === e.currentTarget) closeDrawer(backdrop.id);
    });
  });

  // HiAgent drawer
  document.getElementById('hiagent-logs-btn')?.addEventListener('click', openHiAgentDrawer);
  document.getElementById('hiagent-refresh-btn')?.addEventListener('click', fetchHiAgentLogs);
  ['hiagent-filter-capability', 'hiagent-filter-status', 'hiagent-filter-limit'].forEach((id) => {
    document.getElementById(id)?.addEventListener('change', fetchHiAgentLogs);
  });
  document.getElementById('hiagent-auto-refresh')?.addEventListener('change', (e) => {
    stopHiAgentAutoRefresh();
    if (e.target.checked) {
      state.hiagentTimer = window.setInterval(fetchHiAgentLogs, 5000);
    }
  });

  // History records drawer
  document.getElementById('history-btn')?.addEventListener('click', openHistoryDrawer);
  document.getElementById('history-refresh-btn')?.addEventListener('click', () => fetchHistoryList());
  document.querySelectorAll('#history-module-segment .seg-opt').forEach((btn) => {
    btn.addEventListener('click', () => {
      setHistoryModule(btn.dataset.historyModule || 'sop');
    });
  });
  document.getElementById('history-status-filter')?.addEventListener('change', (e) => {
    state.history.status = e.target.value || '';
    fetchHistoryList();
  });
  document.getElementById('history-search-input')?.addEventListener('input', (e) => {
    state.history.q = e.target.value;
    if (state.history.debounceTimer) window.clearTimeout(state.history.debounceTimer);
    state.history.debounceTimer = window.setTimeout(() => {
      state.history.debounceTimer = null;
      fetchHistoryList();
    }, 260);
  });
  document.querySelectorAll('#history-source-segment .seg-opt').forEach((btn) => {
    btn.addEventListener('click', () => {
      const nextSource = btn.dataset.historySource || 'all';
      state.history.source = nextSource;
      document.querySelectorAll('#history-source-segment .seg-opt').forEach((opt) => {
        opt.classList.toggle('active', opt.dataset.historySource === nextSource);
      });
      fetchHistoryList();
    });
  });
  document.getElementById('history-has-minutes')?.addEventListener('change', (e) => {
    state.history.hasMinutes = Boolean(e.target.checked);
    fetchHistoryList();
  });
  document.getElementById('history-import-btn')?.addEventListener('click', () => {
    document.getElementById('history-import-input')?.click();
  });
  document.getElementById('history-import-input')?.addEventListener('change', async (e) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (file) {
      await handleImportHistoryFile(file);
    }
  });
  document.getElementById('history-list')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-history-action]');
    if (btn) {
      handleHistoryCardAction(btn);
    }
  });

  // Auth form & logout
  document.getElementById('auth-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const input = document.getElementById('auth-passcode');
    const errEl = document.getElementById('auth-error');
    const btn = document.getElementById('auth-submit-btn');
    const passcode = input?.value || '';
    errEl?.classList.add('hidden');
    if (btn) btn.disabled = true;
    try {
      const res = await api.login(passcode);
      if (!res.ok) {
        if (errEl) {
          errEl.textContent = res.error || '访问口令错误，请重试。';
          errEl.classList.remove('hidden');
        }
        return;
      }
      showToast('身份验证通过', 'success');
      await checkConfigAndBoot();
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById('logout-btn')?.addEventListener('click', async () => {
    await api.logout();
    closeDrawer('history-drawer');
    closeDrawer('hiagent-drawer');
    resetHistoryState();
    state.meetingApi?.exitHistoricalRecord?.({ silent: true, onlyIfHistory: true });
    showToast('已退出登录', 'info');
    await checkConfigAndBoot();
  });

  // Escape key closes open dialogs/drawers
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    closeModal('env-modal');
    closeDrawer('hiagent-drawer');
    closeDrawer('history-drawer');
  });

  // Handle mid-session 401
  api.onAuthRequired(() => {
    if (state.config?.auth_required) {
      closeDrawer('history-drawer');
      closeDrawer('hiagent-drawer');
      resetHistoryState();
      showAuthOverlay(true);
    }
  });
}

document.addEventListener('DOMContentLoaded', () => {
  updateEnvPill();
  bindGlobalEvents();
  checkConfigAndBoot();
});
