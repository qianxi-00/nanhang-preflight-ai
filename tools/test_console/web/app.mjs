// Application shell: bootstrap, passcode auth, module navigation, environment modal, HiAgent logs drawer.
import * as api from './api.mjs';
import { escapeHtml, formatDateTime, formatDurationMs } from './utils.mjs';
import { initMeetingModule } from './meeting.mjs';
import { initQaModule } from './qa.mjs';

const state = {
  config: null,
  activeModule: 'meeting',
  meetingApi: null,
  qaApi: null,
  hiagentTimer: null,
  envDraftMode: 'same',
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
  state.activeModule = moduleName === 'qa' ? 'qa' : 'meeting';
  document.querySelectorAll('.switcher-btn').forEach((btn) => {
    const active = btn.dataset.module === state.activeModule;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.getElementById('module-meeting')?.classList.toggle('active', state.activeModule === 'meeting');
  document.getElementById('module-qa')?.classList.toggle('active', state.activeModule === 'qa');
  if (state.activeModule === 'qa') {
    state.qaApi?.onActivate?.();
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
  const tlsCheckbox = document.getElementById('env-ignore-tls');
  if (urlInput) urlInput.value = cfg.targetUrl || '';
  if (sopInput) sopInput.value = cfg.sopToken || '';
  if (qaInput) qaInput.value = cfg.qaToken || '';
  if (tlsCheckbox) tlsCheckbox.checked = !cfg.verifyTls;

  const sameDetail = document.getElementById('env-same-detail');
  if (sameDetail && state.config) {
    const def = state.config.default_env || {};
    const target = def.api_base_url || state.config.default_target_url || '未配置默认目标 API';
    const extras = [
      def.has_db ? '只读库已配置' : '只读库未配置',
      def.has_hiagent_mock ? 'HiAgent日志已配置' : 'HiAgent日志未配置',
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
    verifyTls: !(document.getElementById('env-ignore-tls')?.checked),
  };
}

function renderHealthResult(data) {
  const container = document.getElementById('env-health-result');
  if (!container) return;
  const items = [
    { key: 'api', label: '算法 API', info: data?.api },
    { key: 'db', label: 'PostgreSQL 只读', info: data?.db },
    { key: 'hiagent_mock', label: 'HiAgent Mock', info: data?.hiagent_mock },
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

function closeHiAgentDrawer() {
  document.getElementById('hiagent-drawer')?.classList.add('hidden');
  stopHiAgentAutoRefresh();
  const autoBox = document.getElementById('hiagent-auto-refresh');
  if (autoBox) autoBox.checked = false;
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
  if (!state.meetingApi && meetingRoot) {
    try {
      state.meetingApi = initMeetingModule(meetingRoot, { showToast });
    } catch (err) {
      meetingRoot.innerHTML = `<div class="card card-pad"><div class="alert alert-danger">会议流程模块初始化失败：${escapeHtml(err?.message || String(err))}</div></div>`;
      console.error('initMeetingModule failed:', err);
    }
  }
  if (!state.qaApi && qaRoot) {
    try {
      state.qaApi = initQaModule(qaRoot, { showToast });
    } catch (err) {
      qaRoot.innerHTML = `<div class="card card-pad"><div class="alert alert-danger">智能问答模块初始化失败：${escapeHtml(err?.message || String(err))}</div></div>`;
      console.error('initQaModule failed:', err);
    }
  }
  await Promise.allSettled([
    state.meetingApi?.loadInitialData?.(),
    state.qaApi?.loadInitialData?.(),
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
  document.getElementById('env-health-btn')?.addEventListener('click', runEnvHealthCheck);
  document.getElementById('env-save-btn')?.addEventListener('click', () => {
    const draft = readDraftEnvFromForm();
    if (draft.mode === 'custom' && !draft.targetUrl) {
      showToast('自定义目标环境必须填写 API Base URL', 'warning');
      return;
    }
    api.saveEnvConfig(draft);
    updateEnvPill();
    closeModal('env-modal');
    showToast(draft.mode === 'custom' ? `已切换至自定义环境：${draft.targetUrl}` : '已切换回当前同环境', 'success');
  });

  // Modal close buttons & backdrop clicks
  document.querySelectorAll('[data-close-modal]').forEach((btn) => {
    btn.addEventListener('click', () => closeModal(btn.dataset.closeModal));
  });
  document.getElementById('env-modal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeModal('env-modal');
  });

  // HiAgent drawer
  document.getElementById('hiagent-logs-btn')?.addEventListener('click', openHiAgentDrawer);
  document.querySelectorAll('[data-close-drawer]').forEach((btn) => {
    btn.addEventListener('click', closeHiAgentDrawer);
  });
  document.getElementById('hiagent-drawer')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeHiAgentDrawer();
  });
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
    showToast('已退出登录', 'info');
    await checkConfigAndBoot();
  });

  // Escape key closes open dialogs/drawers
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    closeModal('env-modal');
    closeHiAgentDrawer();
  });

  // Handle mid-session 401
  api.onAuthRequired(() => {
    if (state.config?.auth_required) {
      showAuthOverlay(true);
    }
  });
}

document.addEventListener('DOMContentLoaded', () => {
  updateEnvPill();
  bindGlobalEvents();
  checkConfigAndBoot();
});
