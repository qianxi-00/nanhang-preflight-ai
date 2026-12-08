// Module 3: AI 风险解读（同步调试、并发压测与历史标杆归档）
import * as api from './api.mjs';
import {
  escapeHtml,
  formatDateTime,
  formatDurationMs,
  generateId,
  safeJsonStringify,
} from './utils.mjs';

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

function deepClone(obj) {
  if (obj === null || obj === undefined) return obj;
  return JSON.parse(JSON.stringify(obj));
}

function isNonBlankString(val) {
  return typeof val === 'string' && val.trim().length > 0;
}

// ==================== Exported Pure Helpers ====================

export function generateRiskRequestId(prefix = 'risk') {
  return generateId(prefix);
}

/**
 * Client-side contract check mirroring docs/modules/risk_interpretation/openapi.json.
 * Returns `{ valid: boolean, errors: string[] }`.
 */
export function validateRiskPayload(payload) {
  const errors = [];
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return { valid: false, errors: ['请求体须为 JSON 对象。'] };
  }

  if (payload.request_id !== undefined && payload.request_id !== null) {
    if (!isNonBlankString(payload.request_id) || payload.request_id.length > 128) {
      errors.push('request_id 须为非空白且不超过 128 字符的字符串。');
    }
  }

  const flight = payload.flight;
  if (!flight || typeof flight !== 'object' || Array.isArray(flight)) {
    errors.push('缺少 flight 对象。');
  } else {
    if (!isNonBlankString(flight.flight_no)) errors.push('flight.flight_no 不能为空。');
    if (!isNonBlankString(flight.flight_date) || !DATE_RE.test(flight.flight_date.trim())) {
      errors.push('flight.flight_date 须为 YYYY-MM-DD 格式。');
    }
  }

  const rule = payload.rule;
  if (!rule || typeof rule !== 'object' || Array.isArray(rule)) {
    errors.push('缺少 rule 对象。');
  } else {
    if (!isNonBlankString(rule.rule_id)) errors.push('rule.rule_id 不能为空。');
    if (!isNonBlankString(rule.rule_name)) errors.push('rule.rule_name 不能为空。');
    if (!isNonBlankString(rule.ai_prompt)) errors.push('rule.ai_prompt 不能为空。');
    if (
      rule.combination_logic !== undefined &&
      rule.combination_logic !== null &&
      rule.combination_logic !== 'AND' &&
      rule.combination_logic !== 'OR'
    ) {
      errors.push('rule.combination_logic 仅允许 AND、OR 或省略（单因子）。');
    }
  }

  const factors = payload.factors;
  if (!Array.isArray(factors) || factors.length === 0) {
    errors.push('factors 须为非空数组（1–20 项）。');
  } else {
    if (factors.length > 20) errors.push('factors 最多支持 20 项。');
    factors.forEach((f, idx) => {
      if (!f || typeof f !== 'object' || Array.isArray(f)) {
        errors.push(`factors[${idx}] 须为对象。`);
        return;
      }
      if (!isNonBlankString(f.factor_name)) {
        errors.push(`factors[${idx}].factor_name 不能为空。`);
      }
      const sd = f.source_data;
      const validArray = Array.isArray(sd) && sd.length > 0;
      const validObject =
        sd !== null && typeof sd === 'object' && !Array.isArray(sd) && Object.keys(sd).length > 0;
      if (!validArray && !validObject) {
        errors.push(`factors[${idx}].source_data 须为非空对象或非空数组。`);
      }
    });
  }

  return { valid: errors.length === 0, errors };
}

/**
 * Extracts editable visual form fields from a RiskInterpretRequest payload.
 */
export function extractFormFieldsFromPayload(payload) {
  const src = payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : {};
  const flight = src.flight && typeof src.flight === 'object' ? src.flight : {};
  const rule = src.rule && typeof src.rule === 'object' ? src.rule : {};
  return {
    request_id: typeof src.request_id === 'string' ? src.request_id : '',
    flight_no: typeof flight.flight_no === 'string' ? flight.flight_no : '',
    flight_date: typeof flight.flight_date === 'string' ? flight.flight_date : '',
    aircraft_type: typeof flight.aircraft_type === 'string' ? flight.aircraft_type : '',
    rule_name: typeof rule.rule_name === 'string' ? rule.rule_name : '',
    combination_logic: rule.combination_logic === 'AND' || rule.combination_logic === 'OR' ? rule.combination_logic : '',
    ai_prompt: typeof rule.ai_prompt === 'string' ? rule.ai_prompt : '',
    knowledge_content: typeof rule.knowledge_content === 'string' ? rule.knowledge_content : '',
  };
}

/**
 * Applies a visual form patch onto a RiskInterpretRequest payload (returns a new object).
 * Keeps optional fields clean against openapi.json (`combination_logic` omitted for single-factor,
 * blank `knowledge_content` stored as `null`).
 */
export function applyFormPatchToPayload(payload, patch) {
  const next = deepClone(
    payload && typeof payload === 'object' && !Array.isArray(payload)
      ? payload
      : { flight: {}, rule: {}, factors: [] }
  );
  if (!next.flight || typeof next.flight !== 'object' || Array.isArray(next.flight)) next.flight = {};
  if (!next.rule || typeof next.rule !== 'object' || Array.isArray(next.rule)) next.rule = {};
  if (!Array.isArray(next.factors)) next.factors = [];

  if ('request_id' in patch) {
    const val = String(patch.request_id ?? '').trim();
    if (val) next.request_id = val;
    else delete next.request_id;
  }
  if ('flight_no' in patch) next.flight.flight_no = String(patch.flight_no ?? '');
  if ('flight_date' in patch) next.flight.flight_date = String(patch.flight_date ?? '');
  if ('aircraft_type' in patch) {
    const val = String(patch.aircraft_type ?? '').trim();
    if (val) next.flight.aircraft_type = val;
    else delete next.flight.aircraft_type;
  }
  if ('rule_name' in patch) next.rule.rule_name = String(patch.rule_name ?? '');
  if ('combination_logic' in patch) {
    const logic = String(patch.combination_logic ?? '').trim();
    if (logic === 'AND' || logic === 'OR') next.rule.combination_logic = logic;
    else delete next.rule.combination_logic;
  }
  if ('ai_prompt' in patch) next.rule.ai_prompt = String(patch.ai_prompt ?? '');
  if ('knowledge_content' in patch) {
    const text = String(patch.knowledge_content ?? '');
    next.rule.knowledge_content = text.trim() ? text : null;
  }
  return next;
}

/**
 * Normalizes error details from a failed interpretRisk() response.
 */
export function formatRiskErrorInfo(res) {
  const body = res?.body && typeof res.body === 'object' ? res.body : {};
  const statusCode = Number(res?.statusCode ?? res?.httpStatus ?? 0) || 0;
  const code = String(body.code || (statusCode ? `HTTP_${statusCode}` : 'NETWORK_ERROR'));
  const message = String(body.message || body.detail || res?.error || '请求风险解读失败，请检查配置或稍后重试。');
  const requestId = typeof body.request_id === 'string' ? body.request_id : '';
  const retryable =
    typeof body.retryable === 'boolean'
      ? body.retryable
      : statusCode === 429 || statusCode >= 500 || statusCode === 0;
  return { statusCode, code, message, requestId, retryable };
}

/**
 * Formats a risk execution entry into display status metadata.
 */
export function formatRiskStatus(entry) {
  if (!entry || entry.status === 'idle') {
    return {
      state: 'idle',
      label: '待触发',
      badgeClass: 'badge-muted',
      code: '',
      retryable: false,
    };
  }
  if (entry.status === 'running') {
    return {
      state: 'running',
      label: '生成中…',
      badgeClass: 'badge-primary',
      code: '',
      retryable: false,
    };
  }
  if (entry.status === 'success') {
    return {
      state: 'success',
      label: '200 成功',
      badgeClass: 'badge-success',
      code: 'OK',
      retryable: false,
    };
  }
  const err = entry.error || formatRiskErrorInfo(entry.rawResponse);
  return {
    state: 'error',
    label: err.statusCode ? `${err.statusCode} ${err.code}` : err.code,
    badgeClass: err.retryable ? 'badge-warning' : 'badge-danger',
    code: err.code,
    retryable: err.retryable,
  };
}

/**
 * Aggregates metrics across a concurrent batch of risk interpretation entries.
 */
export function summarizeBatchResults(entries, totalWallMs = 0) {
  const list = Array.isArray(entries) ? entries : [];
  let succeeded = 0;
  let failed = 0;
  let running = 0;
  let latencySum = 0;
  let latencyCount = 0;
  let processingSum = 0;
  let processingCount = 0;
  let truncatedCount = 0;

  for (const item of list) {
    if (item?.status === 'running') {
      running += 1;
    } else if (item?.status === 'success') {
      succeeded += 1;
      if (item.responseBody?.knowledge_truncated === true) truncatedCount += 1;
      const proc = item.responseBody?.processing_duration_ms;
      if (typeof proc === 'number' && Number.isFinite(proc)) {
        processingSum += proc;
        processingCount += 1;
      }
    } else if (item?.status === 'error') {
      failed += 1;
    }
    if (typeof item?.latencyMs === 'number' && Number.isFinite(item.latencyMs)) {
      latencySum += item.latencyMs;
      latencyCount += 1;
    }
  }

  return {
    total: list.length,
    succeeded,
    failed,
    running,
    totalWallMs: Number.isFinite(Number(totalWallMs)) ? Math.max(0, Number(totalWallMs)) : 0,
    avgLatencyMs: latencyCount > 0 ? Math.round((latencySum / latencyCount) * 10) / 10 : null,
    avgProcessingMs: processingCount > 0 ? Math.round(processingSum / processingCount) : null,
    truncatedCount,
  };
}

export function buildHistoricalRiskRun(snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return null;
  const reqBody =
    snapshot.request_payload && typeof snapshot.request_payload === 'object'
      ? deepClone(snapshot.request_payload)
      : {};
  const ok = snapshot.status === 'succeeded';
  const respBody =
    snapshot.response_payload && typeof snapshot.response_payload === 'object'
      ? deepClone(snapshot.response_payload)
      : null;
  return {
    id: generateRiskRequestId('hist'),
    label: snapshot.title || snapshot.rule_name || snapshot.rule_id || '历史风险解读',
    logicLabel: reqBody?.rule?.combination_logic || 'SINGLE',
    status: ok ? 'success' : 'error',
    requestBody: reqBody,
    responseBody: respBody,
    rawResponse: { ok, statusCode: snapshot.http_status || (ok ? 200 : 500), body: respBody },
    error: ok
      ? null
      : {
          code: snapshot.error_code || respBody?.code || `HTTP_${snapshot.http_status || 500}`,
          message: respBody?.message || '历史调用失败，点击「重试」可重新发起请求。',
          requestId: snapshot.request_id || respBody?.request_id || '',
          retryable: snapshot.retryable !== false,
          statusCode: snapshot.http_status || 500,
        },
    statusCode: snapshot.http_status || (ok ? 200 : 500),
    latencyMs: snapshot.processing_duration_ms ?? null,
    presetId: '',
    historyRecordId: snapshot.record_id || '',
    historyRunId: snapshot.run_id || '',
  };
}

// ==================== Module UI Controller ====================

export function initRiskModule(root, { showToast, onHistoryChanged } = {}) {
  const state = {
    presets: [],
    selectedPresetId: '',
    payload: null,
    jsonText: '',
    jsonError: '',
    submitting: false,
    batchRunning: false,
    activeRun: null, // { id, label, logicLabel, status, requestBody, responseBody, error, statusCode, latencyMs, presetId, historyRecordId }
    batch: null, // { startedAt, totalWallMs, items: [...], selectedIndex: 0 }
    viewMode: 'single', // 'single' | 'batch'
  };

  root.innerHTML = `
    <div class="risk-module">
      <div class="card card-pad risk-hero">
        <div class="risk-hero-left">
          <div class="risk-hero-title-row">
            <h2 class="card-title">AI 风险解读调试台</h2>
            <span class="badge badge-navy">POST /api/v1/risk/interpret</span>
            <span class="badge badge-muted">自动留痕 · 支持标杆归档</span>
          </div>
          <p class="card-subtitle">
            支持 4 组多样化合成风险示例（AND / SINGLE / OR / 省略 factor_code）、可视化字段与完整 JSON 双向编辑、并发压测及 iPad 弹窗预览。
          </p>
        </div>
        <div class="risk-hero-actions">
          <button type="button" id="risk-batch-run-btn" class="btn btn-navy">
            ⚡ 并发测全部 4 组示例
          </button>
          <button type="button" id="risk-send-top-btn" class="btn btn-primary">
            发送当前解读请求
          </button>
        </div>
      </div>

      <div id="risk-batch-strip" class="card card-pad mt-12 hidden"></div>

      <div class="risk-workspace mt-12">
        <!-- Left Column: Presets + Visual Editor + Full JSON -->
        <div class="risk-left-col">
          <div class="card card-pad">
            <div class="risk-section-head">
              <div>
                <h3 class="risk-section-title">合成风险示例预设</h3>
                <p class="card-subtitle">点击卡片一键填充请求载荷，并自动生成唯一 request_id。</p>
              </div>
              <span id="risk-preset-count" class="badge badge-primary">0 组示例</span>
            </div>
            <div id="risk-preset-grid" class="risk-preset-grid mt-12">
              <div class="empty-cell">正在加载预设示例…</div>
            </div>
          </div>

          <div class="card card-pad mt-12">
            <div class="risk-section-head">
              <div>
                <h3 class="risk-section-title">常用字段可视化编辑</h3>
                <p class="card-subtitle">修改以下字段将实时同步至下方完整请求 JSON。</p>
              </div>
              <button type="button" id="risk-gen-reqid-btn" class="btn btn-secondary btn-sm">生成新 request_id</button>
            </div>

            <div class="form-stack mt-12">
              <div class="grid-3">
                <label class="field">
                  <span class="field-label">航班号 <span class="req">*</span></span>
                  <input type="text" id="risk-field-flight-no" class="input input-sm mono" placeholder="如 SYN3102" />
                </label>
                <label class="field">
                  <span class="field-label">航班日期 <span class="req">*</span></span>
                  <input type="text" id="risk-field-flight-date" class="input input-sm mono" placeholder="YYYY-MM-DD" />
                </label>
                <label class="field">
                  <span class="field-label">执飞机型</span>
                  <input type="text" id="risk-field-aircraft" class="input input-sm" placeholder="如 A330-300" />
                </label>
              </div>

              <div class="grid-3">
                <label class="field">
                  <span class="field-label">规则名称 <span class="req">*</span></span>
                  <input type="text" id="risk-field-rule-name" class="input input-sm" placeholder="风险规则名称" />
                </label>
                <label class="field">
                  <span class="field-label">组合逻辑</span>
                  <select id="risk-field-logic" class="select select-sm">
                    <option value="">单因子（省略 combination_logic）</option>
                    <option value="AND">AND（全部因子命中）</option>
                    <option value="OR">OR（任一因子命中）</option>
                  </select>
                </label>
                <label class="field">
                  <span class="field-label">request_id</span>
                  <input type="text" id="risk-field-request-id" class="input input-sm mono" placeholder="自动生成唯一追踪 ID" />
                </label>
              </div>

              <label class="field">
                <span class="field-label">AI 提示词（ai_prompt） <span class="req">*</span></span>
                <textarea id="risk-field-ai-prompt" class="textarea risk-textarea-sm" rows="3" placeholder="后台规则配置的 AI 表达要求"></textarea>
              </label>

              <label class="field">
                <span class="field-label">关联知识内容（knowledge_content，留空则为 null）</span>
                <textarea id="risk-field-knowledge" class="textarea risk-textarea-sm" rows="4" placeholder="留空表示无关联手册依据，模型仅据源数据生成且不编造条款号"></textarea>
              </label>
            </div>
          </div>

          <div class="card card-pad mt-12">
            <div class="risk-section-head">
              <div class="toolbar-group">
                <h3 class="risk-section-title">完整请求 JSON</h3>
                <span id="risk-json-badge" class="badge badge-muted">未加载</span>
              </div>
              <div class="toolbar-group">
                <button type="button" id="risk-format-json-btn" class="btn btn-secondary btn-sm">格式化</button>
                <button type="button" id="risk-send-btn" class="btn btn-primary btn-sm">发送请求</button>
              </div>
            </div>
            <textarea
              id="risk-json-editor"
              class="textarea mono risk-json-editor mt-12"
              rows="14"
              spellcheck="false"
              aria-label="完整风险解读请求 JSON"
            ></textarea>
            <div id="risk-validation-box" class="mt-8"></div>
          </div>
        </div>

        <!-- Right Column: iPad Preview Card + Raw JSON + Session Trace -->
        <div class="risk-right-col">
          <div id="risk-preview-host"></div>

          <details id="risk-raw-details" class="card risk-collapsible mt-12">
            <summary class="risk-collapsible-summary">
              <span>原始请求 / 响应 JSON</span>
              <span id="risk-raw-hint" class="text-xs muted-text">展开查看完整报文</span>
            </summary>
            <div id="risk-raw-body" class="risk-collapsible-body"></div>
          </details>

          <details id="risk-trace-details" class="card risk-collapsible mt-12">
            <summary class="risk-collapsible-summary">
              <span>本会话 Risk 调用记录（Trace）</span>
              <span id="risk-trace-count" class="badge badge-muted">0 条</span>
            </summary>
            <div id="risk-trace-body" class="risk-collapsible-body"></div>
          </details>
        </div>
      </div>
    </div>
  `;

  const els = {
    batchRunBtn: root.querySelector('#risk-batch-run-btn'),
    sendTopBtn: root.querySelector('#risk-send-top-btn'),
    sendBtn: root.querySelector('#risk-send-btn'),
    formatBtn: root.querySelector('#risk-format-json-btn'),
    genReqIdBtn: root.querySelector('#risk-gen-reqid-btn'),
    batchStrip: root.querySelector('#risk-batch-strip'),
    presetCount: root.querySelector('#risk-preset-count'),
    presetGrid: root.querySelector('#risk-preset-grid'),
    flightNo: root.querySelector('#risk-field-flight-no'),
    flightDate: root.querySelector('#risk-field-flight-date'),
    aircraft: root.querySelector('#risk-field-aircraft'),
    ruleName: root.querySelector('#risk-field-rule-name'),
    logic: root.querySelector('#risk-field-logic'),
    requestId: root.querySelector('#risk-field-request-id'),
    aiPrompt: root.querySelector('#risk-field-ai-prompt'),
    knowledge: root.querySelector('#risk-field-knowledge'),
    jsonBadge: root.querySelector('#risk-json-badge'),
    jsonEditor: root.querySelector('#risk-json-editor'),
    validationBox: root.querySelector('#risk-validation-box'),
    previewHost: root.querySelector('#risk-preview-host'),
    rawBody: root.querySelector('#risk-raw-body'),
    rawHint: root.querySelector('#risk-raw-hint'),
    traceDetails: root.querySelector('#risk-trace-details'),
    traceCount: root.querySelector('#risk-trace-count'),
    traceBody: root.querySelector('#risk-trace-body'),
  };

  function getDisplayedRun() {
    if (state.viewMode === 'batch' && state.batch && state.batch.items.length > 0) {
      const idx = Math.min(Math.max(0, state.batch.selectedIndex), state.batch.items.length - 1);
      return state.batch.items[idx];
    }
    return state.activeRun;
  }

  function syncFormInputsFromPayload() {
    const fields = extractFormFieldsFromPayload(state.payload);
    els.flightNo.value = fields.flight_no;
    els.flightDate.value = fields.flight_date;
    els.aircraft.value = fields.aircraft_type;
    els.ruleName.value = fields.rule_name;
    els.logic.value = fields.combination_logic;
    els.requestId.value = fields.request_id;
    els.aiPrompt.value = fields.ai_prompt;
    els.knowledge.value = fields.knowledge_content;
  }

  function syncJsonTextareaFromPayload() {
    state.jsonText = safeJsonStringify(state.payload, 2);
    state.jsonError = '';
    els.jsonEditor.value = state.jsonText;
    renderValidationStatus();
  }

  function renderValidationStatus() {
    if (state.jsonError) {
      els.jsonBadge.className = 'badge badge-danger';
      els.jsonBadge.textContent = 'JSON 语法错误';
      els.validationBox.innerHTML = `<div class="alert alert-danger">${escapeHtml(state.jsonError)}</div>`;
      return;
    }
    const check = validateRiskPayload(state.payload);
    if (check.valid) {
      const factorCount = Array.isArray(state.payload?.factors) ? state.payload.factors.length : 0;
      const bytes = new TextEncoder().encode(state.jsonText || '').length;
      els.jsonBadge.className = 'badge badge-success';
      els.jsonBadge.textContent = `契约通过 · ${factorCount} 因子 · ${bytes} B`;
      els.validationBox.innerHTML = '';
    } else {
      els.jsonBadge.className = 'badge badge-warning';
      els.jsonBadge.textContent = `${check.errors.length} 项待修正`;
      els.validationBox.innerHTML = `<div class="alert alert-warning"><div>${check.errors.map((e) => `<div>• ${escapeHtml(e)}</div>`).join('')}</div></div>`;
    }
  }

  function updateActionButtons() {
    const busy = state.submitting || state.batchRunning;
    els.batchRunBtn.disabled = busy || state.presets.length === 0;
    els.sendTopBtn.disabled = busy;
    els.sendBtn.disabled = busy;
    els.batchRunBtn.textContent = state.batchRunning
      ? '并发执行中…'
      : `⚡ 并发测全部 ${state.presets.length || 4} 组示例`;
    els.sendTopBtn.textContent = state.submitting ? '解读生成中…' : '发送当前解读请求';
    els.sendBtn.textContent = state.submitting ? '生成中…' : '发送请求';
  }

  let fieldDebounceTimer = null;
  let pendingFieldPatch = null;
  let jsonDebounceTimer = null;

  function cancelPendingFieldPatch() {
    if (fieldDebounceTimer) {
      window.clearTimeout(fieldDebounceTimer);
      fieldDebounceTimer = null;
    }
    pendingFieldPatch = null;
  }

  function cancelPendingJsonEdit() {
    if (jsonDebounceTimer) {
      window.clearTimeout(jsonDebounceTimer);
      jsonDebounceTimer = null;
    }
  }

  function cancelPendingEdits() {
    cancelPendingFieldPatch();
    cancelPendingJsonEdit();
  }

  function selectPreset(presetId, { silent = false } = {}) {
    const preset = state.presets.find((p) => p.id === presetId) || state.presets[0];
    if (!preset) return;
    cancelPendingEdits();
    state.selectedPresetId = preset.id;
    const cloned = deepClone(preset.payload);
    cloned.request_id = generateRiskRequestId('risk');
    state.payload = cloned;
    syncFormInputsFromPayload();
    syncJsonTextareaFromPayload();
    renderPresets();
    if (!silent) {
      showToast(`已填充示例：${preset.name}`, 'info', 2000);
    }
  }

  function renderPresets() {
    els.presetCount.textContent = `${state.presets.length} 组示例`;
    if (!state.presets.length) {
      els.presetGrid.innerHTML = '<div class="empty-cell">暂未加载到风险示例预设</div>';
      return;
    }
    els.presetGrid.innerHTML = state.presets
      .map((preset) => {
        const active = preset.id === state.selectedPresetId;
        const logic = String(preset.logic_label || preset.payload?.rule?.combination_logic || 'SINGLE');
        const logicCls =
          logic === 'AND' ? 'badge-primary' : logic === 'OR' ? 'badge-purple' : 'badge-navy';
        const tags = Array.isArray(preset.tags) ? preset.tags : [];
        return `
          <button type="button" class="risk-preset-card ${active ? 'active' : ''}" data-preset-id="${escapeHtml(preset.id)}">
            <div class="risk-preset-head">
              <span class="risk-preset-name">${escapeHtml(preset.name)}</span>
              <span class="badge ${logicCls}">${escapeHtml(logic)}</span>
            </div>
            <div class="risk-preset-desc">${escapeHtml(preset.description || '')}</div>
            <div class="risk-preset-tags">
              ${tags.map((t) => `<span class="badge badge-muted">${escapeHtml(t)}</span>`).join('')}
            </div>
          </button>
        `;
      })
      .join('');
  }

  function renderBatchStrip() {
    if (!state.batch || !state.batch.items.length) {
      els.batchStrip.classList.add('hidden');
      els.batchStrip.innerHTML = '';
      return;
    }
    els.batchStrip.classList.remove('hidden');
    const summary = summarizeBatchResults(state.batch.items, state.batch.totalWallMs);
    const doneCount = summary.succeeded + summary.failed;
    const isRunning = summary.running > 0;
    els.batchStrip.innerHTML = `
      <div class="risk-batch-header">
        <div class="toolbar-group">
          <span class="risk-section-title">并发压测总览（Promise.allSettled）</span>
          <span class="badge ${isRunning ? 'badge-primary' : summary.failed === 0 ? 'badge-success' : 'badge-warning'}">
            ${isRunning ? `进行中 ${doneCount}/${summary.total}` : `${summary.succeeded}/${summary.total} 成功`}
          </span>
          ${summary.failed > 0 ? `<span class="badge badge-danger">失败 ${summary.failed}</span>` : ''}
          ${summary.truncatedCount > 0 ? `<span class="badge badge-warning">知识裁剪 ${summary.truncatedCount}</span>` : ''}
        </div>
        <div class="risk-batch-metrics text-xs muted-text">
          <span>并发总耗时：<strong>${escapeHtml(formatDurationMs(summary.totalWallMs))}</strong></span>
          <span>平均端到端：<strong>${escapeHtml(formatDurationMs(summary.avgLatencyMs))}</strong></span>
          <span>平均算法耗时：<strong>${escapeHtml(formatDurationMs(summary.avgProcessingMs))}</strong></span>
        </div>
      </div>
      <div class="risk-batch-cards mt-12">
        ${state.batch.items
          .map((item, idx) => {
            const st = formatRiskStatus(item);
            const selected = state.viewMode === 'batch' && state.batch.selectedIndex === idx;
            return `
              <button type="button" class="risk-batch-item ${selected ? 'active' : ''} is-${escapeHtml(st.state)}" data-batch-index="${idx}">
                <div class="risk-batch-item-top">
                  <span class="risk-batch-item-title">${escapeHtml(item.label)}</span>
                  <span class="badge ${st.badgeClass}">${escapeHtml(st.label)}</span>
                </div>
                <div class="risk-batch-item-meta">
                  <span class="badge badge-muted">${escapeHtml(item.logicLabel)}</span>
                  <span class="mono text-xs muted-text">${escapeHtml(formatDurationMs(item.latencyMs))}</span>
                </div>
              </button>
            `;
          })
          .join('')}
      </div>
    `;
  }

  function renderPreview() {
    const run = getDisplayedRun();
    if (!run) {
      els.previewHost.innerHTML = `
        <div class="risk-ipad-card">
          <div class="risk-ipad-topbar">
            <div>
              <div class="risk-ipad-eyebrow">iPad 航前协作前台预览</div>
              <h3 class="risk-ipad-title">AI 风险解读卡片</h3>
            </div>
            <span class="badge badge-muted">待请求</span>
          </div>
          <div class="risk-ipad-empty">
            <div class="risk-ipad-empty-title">尚未触发风险解读</div>
            <p class="muted-text text-sm">
              在左侧选择任意合成预设并点击「发送请求」，或点击顶部「并发测全部 4 组示例」一次验证 4 类风险组合。
            </p>
          </div>
        </div>
      `;
      renderRawJson(null);
      return;
    }

    const st = formatRiskStatus(run);
    const reqFlight = run.requestBody?.flight || {};
    const reqRule = run.requestBody?.rule || {};
    const resp = run.responseBody || {};
    const flightNo = resp.flight_no || reqFlight.flight_no || '—';
    const flightDate = resp.flight_date || reqFlight.flight_date || '';
    const ruleName = reqRule.rule_name || run.label || '风险规则';
    const dataAsOf = resp.data_as_of ?? reqFlight.data_as_of ?? null;
    const logic = reqRule.combination_logic || 'SINGLE';

    let bodyHtml = '';
    if (run.status === 'running') {
      bodyHtml = `
        <div class="risk-ipad-empty">
          <div class="toolbar-group"><span class="spinner"></span><strong>正在同步调用 AI 风险解读接口…</strong></div>
          <p class="muted-text text-xs mt-8">规则：${escapeHtml(ruleName)} · 常规响应约 2–5 秒</p>
        </div>
      `;
    } else if (run.status === 'success') {
      const points = Array.isArray(resp.briefing_points) ? resp.briefing_points : [];
      const refs = Array.isArray(resp.references) ? resp.references : [];
      const truncated = Boolean(resp.knowledge_truncated);

      bodyHtml = `
        <div class="risk-meta-strip">
          <span class="badge badge-success">200 OK</span>
          <span class="risk-meta-chip">端到端 <strong>${escapeHtml(formatDurationMs(run.latencyMs))}</strong></span>
          <span class="risk-meta-chip">算法耗时 <strong>${escapeHtml(formatDurationMs(resp.processing_duration_ms))}</strong></span>
          <span class="badge ${truncated ? 'badge-warning' : 'badge-muted'}">
            ${truncated ? 'knowledge_truncated: 已按边界裁剪' : 'knowledge_truncated: 未裁剪'}
          </span>
          <span class="mono text-xs muted-text" title="request_id">${escapeHtml(resp.request_id || run.requestBody?.request_id || '')}</span>
        </div>

        <div class="risk-ipad-block mt-12">
          <div class="risk-ipad-block-label">AI 风险解读</div>
          <div class="risk-summary-box">${escapeHtml(resp.risk_summary || '（模型未返回摘要文本）')}</div>
        </div>

        <div class="risk-ipad-block mt-12">
          <div class="risk-ipad-block-label">建议宣讲要点（${points.length} 条）</div>
          ${
            points.length > 0
              ? `<ol class="risk-briefing-list">${points
                  .map((pt) => `<li>${escapeHtml(pt)}</li>`)
                  .join('')}</ol>`
              : '<div class="muted-text text-sm">暂无宣讲要点</div>'
          }
        </div>

        <div class="risk-ipad-block mt-12">
          <div class="risk-ipad-block-label">手册依据</div>
          ${
            refs.length > 0
              ? `<div class="risk-ref-tags">${refs
                  .map((ref) => `<span class="badge badge-primary risk-ref-tag">${escapeHtml(ref)}</span>`)
                  .join('')}</div>`
              : '<div class="risk-no-ref-hint">无手册依据（未配置关联知识或知识不含条款号，仅依据已确认源数据生成）</div>'
          }
        </div>
      `;
    } else {
      const err = run.error || formatRiskErrorInfo(run.rawResponse);
      bodyHtml = `
        <div class="risk-meta-strip">
          <span class="badge ${st.badgeClass}">${escapeHtml(st.label)}</span>
          <span class="risk-meta-chip">端到端 <strong>${escapeHtml(formatDurationMs(run.latencyMs))}</strong></span>
          <span class="badge ${err.retryable ? 'badge-warning' : 'badge-danger'}">
            retryable: ${err.retryable ? 'true（可重试）' : 'false（需修正配置或请求）'}
          </span>
        </div>

        <div class="risk-error-card mt-12">
          <div class="risk-error-head">
            <div>
              <div class="risk-error-code mono">${escapeHtml(err.code)}</div>
              <div class="risk-error-msg">${escapeHtml(err.message)}</div>
              ${err.requestId ? `<div class="mono text-xs muted-text mt-8">request_id: ${escapeHtml(err.requestId)}</div>` : ''}
            </div>
            <button type="button" id="risk-retry-btn" class="btn btn-primary btn-sm">重试</button>
          </div>
          ${
            err.code === 'UNAUTHENTICATED' || err.statusCode === 401
              ? '<div class="text-xs muted-text mt-8">提示：鉴权失败，请检查服务端 CONSOLE_RISK_TOKEN / CONSOLE_SOP_TOKEN 或右上角环境设置中的服务 Token。</div>'
              : ''
          }
        </div>
      `;
    }

    els.previewHost.innerHTML = `
      <div class="risk-ipad-card">
        <div class="risk-ipad-topbar">
          <div>
            <div class="risk-ipad-eyebrow">
              <span>${escapeHtml(flightNo)}</span>
              ${flightDate ? `<span>· ${escapeHtml(flightDate)}</span>` : ''}
              ${reqFlight.aircraft_type ? `<span>· ${escapeHtml(reqFlight.aircraft_type)}</span>` : ''}
              ${dataAsOf ? `<span class="mono">· data_as_of ${escapeHtml(dataAsOf)}</span>` : ''}
            </div>
            <h3 class="risk-ipad-title">${escapeHtml(ruleName)}</h3>
          </div>
          <div class="toolbar-group">
            ${run.historyRecordId ? '<span class="badge badge-pinned">历史回放</span>' : ''}
            <span class="badge badge-navy">${escapeHtml(logic)}</span>
            <span class="badge ${st.badgeClass}">${escapeHtml(st.label)}</span>
            ${run.status !== 'running'
              ? '<button type="button" id="risk-archive-btn" class="btn btn-secondary btn-sm">存为标杆</button>'
              : ''}
          </div>
        </div>
        <div class="risk-ipad-body">${bodyHtml}</div>
      </div>
    `;

    const retryBtn = els.previewHost.querySelector('#risk-retry-btn');
    retryBtn?.addEventListener('click', () => retryRun(run));

    const archiveBtn = els.previewHost.querySelector('#risk-archive-btn');
    archiveBtn?.addEventListener('click', () => archiveCurrentRun(run, archiveBtn));

    renderRawJson(run);
  }

  async function archiveCurrentRun(run, btn) {
    if (!run || !run.requestBody) {
      showToast('当前记录缺少请求体，无法归档', 'warning');
      return;
    }
    if (btn) btn.disabled = true;
    try {
      const reqFlight = run.requestBody.flight || {};
      const reqRule = run.requestBody.rule || {};
      const ok = run.status === 'success';
      const title = `${reqFlight.flight_no || ''} · ${reqRule.rule_name || run.label || 'AI 风险解读'}`.replace(/^ · /, '');
      const res = await api.archiveRiskHistory({
        snapshot: {
          schema_version: 1,
          module: 'risk',
          run_id: run.historyRunId || run.requestBody.request_id || generateRiskRequestId('risk'),
          request_id: run.requestBody.request_id || '',
          rule_id: reqRule.rule_id || '-',
          rule_name: reqRule.rule_name || '',
          flight_no: reqFlight.flight_no || '',
          flight_date: reqFlight.flight_date || '',
          status: ok ? 'succeeded' : 'failed',
          http_status: run.statusCode || (ok ? 200 : 500),
          error_code: ok ? null : run.error?.code || run.responseBody?.code || null,
          retryable: ok ? null : Boolean(run.error?.retryable ?? run.responseBody?.retryable),
          knowledge_truncated: Boolean(run.responseBody?.knowledge_truncated),
          processing_duration_ms: run.responseBody?.processing_duration_ms ?? null,
          request_payload: run.requestBody,
          response_payload: run.responseBody || null,
          title,
        },
        title,
        pinned: true,
      });
      if (!res.ok) {
        showToast(`存为标杆失败：${res.error || res.statusCode}`, 'danger');
      } else {
        showToast('已将当前 AI 风险解读记录存为置顶标杆', 'success');
        onHistoryChanged?.();
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function renderRawJson(run) {
    if (!run) {
      els.rawHint.textContent = '暂无报文';
      els.rawBody.innerHTML = '<div class="muted-text text-sm">发送请求后在此查看原始请求与响应 JSON。</div>';
      return;
    }
    els.rawHint.textContent = `HTTP ${run.statusCode || '—'} · ${formatDurationMs(run.latencyMs)}`;
    const reqJson = safeJsonStringify(run.requestBody ?? {}, 2);
    const respJson = safeJsonStringify(run.responseBody ?? run.error ?? {}, 2);
    els.rawBody.innerHTML = `
      <div class="risk-raw-grid">
        <div>
          <div class="risk-raw-head">
            <span class="field-label">Request JSON</span>
            <button type="button" class="btn btn-ghost btn-sm" data-copy-kind="req">复制</button>
          </div>
          <pre class="risk-json-pre mono">${escapeHtml(reqJson)}</pre>
        </div>
        <div>
          <div class="risk-raw-head">
            <span class="field-label">Response JSON</span>
            <button type="button" class="btn btn-ghost btn-sm" data-copy-kind="resp">复制</button>
          </div>
          <pre class="risk-json-pre mono">${escapeHtml(respJson)}</pre>
        </div>
      </div>
    `;
    els.rawBody.querySelectorAll('[data-copy-kind]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const text = btn.dataset.copyKind === 'req' ? reqJson : respJson;
        try {
          await navigator.clipboard?.writeText(text);
          showToast('已复制到剪贴板', 'success', 1800);
        } catch {
          showToast('浏览器未授权剪贴板写入', 'warning');
        }
      });
    });
  }

  function renderTraceList({ forceBody = false } = {}) {
    const list = api.getTraces('risk');
    els.traceCount.textContent = `${list.length} 条`;
    if (!forceBody && !els.traceDetails?.open) {
      return;
    }
    if (!list.length) {
      els.traceBody.innerHTML = '<div class="muted-text text-sm">本会话暂无 Risk 调用记录。</div>';
      return;
    }
    els.traceBody.innerHTML = `
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>时间</th>
              <th>request_id</th>
              <th>状态</th>
              <th class="num">端到端</th>
              <th class="num">算法耗时</th>
            </tr>
          </thead>
          <tbody>
            ${list
              .slice(0, 20)
              .map((t) => {
                const ok = t.status >= 200 && t.status < 300;
                const reqId = t.request_body?.request_id || t.response_body?.request_id || '—';
                return `
                  <tr>
                    <td class="mono text-xs">${escapeHtml(formatDateTime(t.timestamp))}</td>
                    <td class="mono text-xs">${escapeHtml(reqId)}</td>
                    <td><span class="badge ${ok ? 'badge-success' : 'badge-danger'}">${escapeHtml(t.status || 'ERR')}</span></td>
                    <td class="num mono text-xs">${escapeHtml(formatDurationMs(t.latency_ms))}</td>
                    <td class="num mono text-xs">${escapeHtml(formatDurationMs(t.processing_duration_ms))}</td>
                  </tr>
                `;
              })
              .join('')}
          </tbody>
        </table>
      </div>
    `;
  }

  async function executeSinglePayload(payload, meta = {}) {
    const reqBody = deepClone(payload);
    if (!isNonBlankString(reqBody.request_id)) {
      reqBody.request_id = generateRiskRequestId('risk');
    }
    const runEntry = {
      id: generateRiskRequestId('run'),
      label: meta.label || reqBody.rule?.rule_name || '风险解读',
      logicLabel: meta.logicLabel || reqBody.rule?.combination_logic || 'SINGLE',
      presetId: meta.presetId || '',
      status: 'running',
      requestBody: reqBody,
      responseBody: null,
      error: null,
      rawResponse: null,
      statusCode: 0,
      latencyMs: null,
    };

    const res = await api.interpretRisk(reqBody);
    runEntry.rawResponse = res;
    runEntry.statusCode = res.statusCode || res.httpStatus || 0;
    runEntry.latencyMs = res.latencyMs;
    runEntry.responseBody = res.body;

    if (res.ok && res.body && typeof res.body === 'object') {
      runEntry.status = 'success';
      runEntry.error = null;
    } else {
      runEntry.status = 'error';
      runEntry.error = formatRiskErrorInfo(res);
    }
    return runEntry;
  }

  async function runCurrentRequest({ forceNewRequestId = false } = {}) {
    flushPendingEdits();
    if (state.jsonError) {
      showToast(`请先修复 JSON 语法错误：${state.jsonError}`, 'danger');
      return;
    }
    const check = validateRiskPayload(state.payload);
    if (!check.valid) {
      showToast(`请求参数校验未通过：${check.errors[0]}`, 'warning', 4000);
      return;
    }

    const reqPayload = deepClone(state.payload);
    if (forceNewRequestId || !isNonBlankString(reqPayload.request_id)) {
      reqPayload.request_id = generateRiskRequestId('risk');
      state.payload = reqPayload;
      syncFormInputsFromPayload();
      syncJsonTextareaFromPayload();
    }

    state.submitting = true;
    state.viewMode = 'single';
    state.activeRun = {
      id: generateRiskRequestId('run'),
      label: reqPayload.rule?.rule_name || '单条风险解读',
      logicLabel: reqPayload.rule?.combination_logic || 'SINGLE',
      presetId: state.selectedPresetId,
      status: 'running',
      requestBody: reqPayload,
      responseBody: null,
      error: null,
      rawResponse: null,
      statusCode: 0,
      latencyMs: null,
    };
    updateActionButtons();
    renderBatchStrip();
    renderPreview();

    try {
      const doneEntry = await executeSinglePayload(reqPayload, {
        label: reqPayload.rule?.rule_name || '单条风险解读',
        logicLabel: reqPayload.rule?.combination_logic || 'SINGLE',
        presetId: state.selectedPresetId,
      });
      state.activeRun = doneEntry;
      if (doneEntry.status === 'success') {
        showToast(`风险解读完成（${formatDurationMs(doneEntry.latencyMs)}）`, 'success', 2400);
      } else {
        showToast(`风险解读失败：${doneEntry.error?.code || doneEntry.statusCode}`, 'danger', 3600);
      }
    } finally {
      state.submitting = false;
      updateActionButtons();
      renderPreview();
      renderTraceList();
      onHistoryChanged?.();
    }
  }

  async function runAllPresetsConcurrently() {
    if (!state.presets.length || state.batchRunning || state.submitting) return;

    state.batchRunning = true;
    state.viewMode = 'batch';
    const wallStart = performance.now();

    const items = state.presets.map((preset) => {
      const cloned = deepClone(preset.payload);
      cloned.request_id = generateRiskRequestId('risk');
      return {
        id: generateRiskRequestId('batch'),
        label: preset.name,
        logicLabel: preset.logic_label || cloned.rule?.combination_logic || 'SINGLE',
        presetId: preset.id,
        status: 'running',
        requestBody: cloned,
        responseBody: null,
        error: null,
        rawResponse: null,
        statusCode: 0,
        latencyMs: null,
      };
    });

    state.batch = {
      startedAt: Date.now(),
      totalWallMs: 0,
      items,
      selectedIndex: 0,
    };
    updateActionButtons();
    renderBatchStrip();
    renderPreview();

    try {
      await Promise.allSettled(
        items.map(async (item, idx) => {
          const result = await executeSinglePayload(item.requestBody, {
            label: item.label,
            logicLabel: item.logicLabel,
            presetId: item.presetId,
          });
          state.batch.items[idx] = result;
          state.batch.totalWallMs = Math.round((performance.now() - wallStart) * 10) / 10;
          renderBatchStrip();
          if (state.viewMode === 'batch' && state.batch.selectedIndex === idx) {
            renderPreview();
          }
        })
      );

      state.batch.totalWallMs = Math.round((performance.now() - wallStart) * 10) / 10;
      const summary = summarizeBatchResults(state.batch.items, state.batch.totalWallMs);
      showToast(
        `并发测试完成：${summary.succeeded}/${summary.total} 成功，总耗时 ${formatDurationMs(summary.totalWallMs)}`,
        summary.failed === 0 ? 'success' : 'warning',
        3800
      );
    } finally {
      state.batchRunning = false;
      updateActionButtons();
      renderBatchStrip();
      renderPreview();
      renderTraceList();
    }
  }

  async function retryRun(run) {
    if (!run || state.submitting || state.batchRunning) return;
    const reqPayload = deepClone(run.requestBody || state.payload);
    reqPayload.request_id = generateRiskRequestId('risk');

    if (state.viewMode === 'batch' && state.batch) {
      const idx = state.batch.items.indexOf(run);
      if (idx !== -1) {
        state.submitting = true;
        state.batch.items[idx] = { ...run, status: 'running', requestBody: reqPayload, error: null };
        updateActionButtons();
        renderBatchStrip();
        renderPreview();
        try {
          const updated = await executeSinglePayload(reqPayload, {
            label: run.label,
            logicLabel: run.logicLabel,
            presetId: run.presetId,
          });
          state.batch.items[idx] = updated;
          showToast(
            updated.status === 'success' ? '重试成功' : `重试失败：${updated.error?.code || updated.statusCode}`,
            updated.status === 'success' ? 'success' : 'danger'
          );
        } finally {
          state.submitting = false;
          updateActionButtons();
          renderBatchStrip();
          renderPreview();
          renderTraceList();
        }
        return;
      }
    }

    state.payload = reqPayload;
    syncFormInputsFromPayload();
    syncJsonTextareaFromPayload();
    await runCurrentRequest({ forceNewRequestId: false });
  }

  // ==================== Event Bindings ====================

  els.presetGrid.addEventListener('click', (e) => {
    const card = e.target.closest('[data-preset-id]');
    if (card) selectPreset(card.dataset.presetId);
  });

  els.batchStrip.addEventListener('click', (e) => {
    const itemBtn = e.target.closest('[data-batch-index]');
    if (!itemBtn || !state.batch) return;
    const idx = Number(itemBtn.dataset.batchIndex);
    if (!Number.isInteger(idx) || idx < 0 || idx >= state.batch.items.length) return;
    state.viewMode = 'batch';
    state.batch.selectedIndex = idx;
    renderBatchStrip();
    renderPreview();
  });

  function applyPendingFieldPatch() {
    if (fieldDebounceTimer) {
      window.clearTimeout(fieldDebounceTimer);
      fieldDebounceTimer = null;
    }
    if (pendingFieldPatch) {
      const patch = pendingFieldPatch;
      pendingFieldPatch = null;
      state.payload = applyFormPatchToPayload(state.payload, patch);
      syncJsonTextareaFromPayload();
    }
  }

  function applyJsonEditorText() {
    if (jsonDebounceTimer) {
      window.clearTimeout(jsonDebounceTimer);
      jsonDebounceTimer = null;
    }
    const raw = els.jsonEditor.value;
    state.jsonText = raw;
    try {
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        state.jsonError = '根节点须为 JSON 对象。';
      } else {
        state.jsonError = '';
        state.payload = parsed;
        syncFormInputsFromPayload();
      }
    } catch (err) {
      state.jsonError = `JSON 解析失败：${err.message}`;
    }
    renderValidationStatus();
  }

  function flushPendingEdits() {
    if (fieldDebounceTimer || pendingFieldPatch) {
      applyPendingFieldPatch();
    }
    if (jsonDebounceTimer) {
      applyJsonEditorText();
    }
  }

  const bindField = (el, key, evtName = 'input') => {
    el.addEventListener(evtName, () => {
      cancelPendingJsonEdit();
      if (evtName === 'change') {
        applyPendingFieldPatch();
        state.payload = applyFormPatchToPayload(state.payload, { [key]: el.value });
        syncJsonTextareaFromPayload();
        return;
      }
      pendingFieldPatch = { ...(pendingFieldPatch || {}), [key]: el.value };
      if (fieldDebounceTimer) window.clearTimeout(fieldDebounceTimer);
      fieldDebounceTimer = window.setTimeout(applyPendingFieldPatch, 180);
    });
  };
  bindField(els.flightNo, 'flight_no');
  bindField(els.flightDate, 'flight_date');
  bindField(els.aircraft, 'aircraft_type');
  bindField(els.ruleName, 'rule_name');
  bindField(els.logic, 'combination_logic', 'change');
  bindField(els.requestId, 'request_id');
  bindField(els.aiPrompt, 'ai_prompt');
  bindField(els.knowledge, 'knowledge_content');

  els.genReqIdBtn.addEventListener('click', () => {
    flushPendingEdits();
    const nextId = generateRiskRequestId('risk');
    state.payload = applyFormPatchToPayload(state.payload, { request_id: nextId });
    els.requestId.value = nextId;
    syncJsonTextareaFromPayload();
  });

  els.jsonEditor.addEventListener('input', () => {
    cancelPendingFieldPatch();
    state.jsonText = els.jsonEditor.value;
    if (jsonDebounceTimer) window.clearTimeout(jsonDebounceTimer);
    jsonDebounceTimer = window.setTimeout(applyJsonEditorText, 180);
  });

  els.formatBtn.addEventListener('click', () => {
    flushPendingEdits();
    if (state.jsonError) {
      showToast('请先修正 JSON 语法错误再格式化', 'warning');
      return;
    }
    syncJsonTextareaFromPayload();
  });

  els.sendBtn.addEventListener('click', () => runCurrentRequest());
  els.sendTopBtn.addEventListener('click', () => runCurrentRequest());
  els.batchRunBtn.addEventListener('click', () => runAllPresetsConcurrently());

  els.traceDetails?.addEventListener('toggle', () => {
    if (els.traceDetails.open) {
      renderTraceList({ forceBody: true });
    }
  });

  api.onTraceChange(() => {
    if (!root.classList.contains('active')) return;
    renderTraceList();
  });

  async function loadInitialData() {
    const res = await api.getRiskPresets();
    if (res.ok && Array.isArray(res.body?.presets)) {
      state.presets = res.body.presets;
      renderPresets();
      if (state.presets.length > 0 && !state.payload) {
        selectPreset(state.presets[0].id, { silent: true });
      }
    } else {
      els.presetGrid.innerHTML = `<div class="alert alert-danger">加载风险示例失败：${escapeHtml(res.error || res.statusCode)}</div>`;
    }
    updateActionButtons();
    renderPreview();
    renderTraceList();
  }

  function onActivate() {
    if (!state.presets.length) {
      loadInitialData();
    } else {
      renderTraceList();
    }
  }

  function loadHistoricalRecord(snapshot) {
    const run = buildHistoricalRiskRun(snapshot);
    if (!run) return;
    cancelPendingEdits();
    if (run.requestBody && Object.keys(run.requestBody).length > 0) {
      state.selectedPresetId = '';
      state.payload = deepClone(run.requestBody);
      state.jsonError = '';
      syncFormInputsFromPayload();
      syncJsonTextareaFromPayload();
      renderPresets();
      renderValidationStatus();
    }
    state.batch = null;
    state.viewMode = 'single';
    state.activeRun = run;
    renderBatchStrip();
    renderPreview();
    updateActionButtons();
  }

  function exitHistoricalRecord() {
    if (state.activeRun?.historyRecordId) {
      state.activeRun = null;
      renderPreview();
    }
  }

  return { loadInitialData, onActivate, loadHistoricalRecord, exitHistoricalRecord };
}
