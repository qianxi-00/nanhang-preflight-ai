// Module 1: 会议流程（SOP 审查 + 补录 + 协作会议纪要 + Trace/回调检视）
import * as api from './api.mjs';
import {
  computeSopStats,
  downloadSnapshotJson,
  escapeHtml,
  formatAudioMs,
  formatDateTime,
  formatDurationMs,
  formatTimestamp,
  generateId,
  normalizeArrayPayload,
  safeJsonStringify,
  splitWaveIntoBatches,
} from './utils.mjs';

export { downloadSnapshotJson };

const TERMINAL_TASK_STATUSES = new Set(['succeeded', 'failed', 'cancelled', 'superseded']);
const READ_ONLY_HINT = '当前为历史回放只读模式，点击顶部“退出历史 / 开始新测试”后可新建测试';

export const COVERAGE_STAGES = [
  { key: 'main_final', label: '主会末检' },
  { key: 'supplement_final', label: '补录末检' },
  { key: 'minutes_final', label: '纪要终审' },
];

function normalizeStageKey(stage) {
  if (stage === 'minutes_generate') return 'minutes_final';
  if (stage === 'main_final' || stage === 'supplement_final' || stage === 'minutes_final') {
    return stage;
  }
  return 'main_final';
}

function isCoverageObject(candidate) {
  return Boolean(
    candidate &&
      typeof candidate === 'object' &&
      (Array.isArray(candidate.rules) || candidate.total_rule_count !== undefined || candidate.covered_rule_count !== undefined)
  );
}

/**
 * Pure extractor for a specific SOP evaluation stage (`main_final` | `supplement_final` | `minutes_final`).
 * Accepts either workbench state or a `schema_version: 1` history snapshot. Zero DOM access.
 */
export function extractStageCoverage(stage, context = {}) {
  const stageKey = normalizeStageKey(stage);
  const meta = COVERAGE_STAGES.find((s) => s.key === stageKey) || COVERAGE_STAGES[0];
  const rawTasks = context?.tasks && !(context.tasks instanceof Map) && typeof context.tasks === 'object'
    ? context.tasks
    : context || {};

  let task = null;
  let coverage = null;

  if (stageKey === 'main_final') {
    task = context?.mainFinalTask ?? rawTasks?.main_final ?? null;
    if (isCoverageObject(task?.result)) {
      coverage = task.result;
    }
  } else if (stageKey === 'supplement_final') {
    task = context?.supplementFinalTask ?? rawTasks?.supplement_final ?? null;
    if (isCoverageObject(task?.result)) {
      coverage = task.result;
    }
  } else if (stageKey === 'minutes_final') {
    task = context?.minutesTask ?? rawTasks?.minutes_generate ?? null;
    const minutesResult = context?.minutesResult ?? task?.result ?? null;
    const candidate =
      minutesResult?.final_sop_coverage ??
      minutesResult?.sop_coverage ??
      minutesResult?.sop_review ??
      null;
    if (isCoverageObject(candidate)) {
      coverage = candidate;
    }
  }

  const stats = computeSopStats(coverage);
  const available = Boolean(coverage);
  const rawDuration = task?.processing_duration_ms ?? coverage?.processing_duration_ms ?? null;
  const durationMs =
    rawDuration !== null && rawDuration !== undefined && Number.isFinite(Number(rawDuration))
      ? Number(rawDuration)
      : null;
  const rules = Array.isArray(coverage?.rules) ? coverage.rules : [];
  const missingRules = available ? rules.filter((r) => r.status !== 'covered') : [];

  return {
    stage: stageKey,
    label: meta.label,
    available,
    task,
    coverage,
    stats,
    durationMs,
    badgeText: available ? `${stats.coveredCount}/${stats.totalCount}` : '无数据',
    missingRules,
  };
}

export function normalizeCoverageForStage(stage, context = {}) {
  return extractStageCoverage(stage, context);
}

export function getAllStageCoverages(context = {}) {
  return COVERAGE_STAGES.map((s) => extractStageCoverage(s.key, context));
}

export function pickDefaultCoverageStage(context = {}) {
  for (const key of ['minutes_final', 'supplement_final', 'main_final']) {
    if (extractStageCoverage(key, context).available) return key;
  }
  return 'main_final';
}

export function formatSegmentsAsText(segments) {
  if (!Array.isArray(segments) || segments.length === 0) return '';
  return segments
    .map((seg) => {
      const speaker = seg?.speaker_id || seg?.speaker || 'speaker';
      const ts = formatAudioMs(seg?.audio_start_ms);
      const prefix = ts ? `[${ts}] ${speaker}` : speaker;
      return `${prefix}: ${String(seg?.text || '').trim()}`;
    })
    .join('\n');
}

function serializeSnapshotTask(task) {
  if (!task || typeof task !== 'object') return null;
  return {
    task_id: task.task_id || '',
    kind: task.kind || '',
    status: task.status || 'succeeded',
    processing_duration_ms: task.processing_duration_ms ?? null,
    ...(task.created_at ? { created_at: task.created_at } : {}),
    ...(task.started_at ? { started_at: task.started_at } : {}),
    ...(task.ended_at ? { ended_at: task.ended_at } : {}),
    ...(task.error_code ? { error_code: task.error_code } : {}),
    result: task.result ?? null,
  };
}

/**
 * Pure builder producing a `schema_version: 1` SOP history snapshot from workbench state.
 */
export function formatHistorySnapshot(sourceState = {}, overrides = {}) {
  const hr = sourceState.historyRecord && typeof sourceState.historyRecord === 'object' ? sourceState.historyRecord : null;
  const meetingId = String(overrides.meeting_id ?? sourceState.meetingId ?? hr?.meeting_id ?? '').trim();
  const rawInfo = sourceState.meetingInfo || hr?.meeting_info || {};
  const meetingInfo = {
    flight_no: String(rawInfo.flight_no || '').trim(),
    flight_date: String(rawInfo.flight_date || '').trim(),
    aircraft_type: String(rawInfo.aircraft_type || '').trim(),
    departure: String(rawInfo.departure || '').trim(),
    arrival: String(rawInfo.arrival || '').trim(),
    crew_leader_name: String(rawInfo.crew_leader_name || '').trim(),
    crew_leader_employee_no: String(rawInfo.crew_leader_employee_no || '').trim(),
    department: String(rawInfo.department || '').trim(),
  };
  const route = [meetingInfo.departure, meetingInfo.arrival].filter(Boolean).join('-');
  const defaultTitle =
    sourceState.minutesResult?.minutes?.title ||
    [meetingInfo.flight_no || meetingId, route].filter(Boolean).join(' · ') ||
    meetingId;

  const rulesSrc = Array.isArray(sourceState.rules) ? sourceState.rules : Array.isArray(hr?.rules) ? hr.rules : [];
  const enabledRules = rulesSrc.filter((r) => r && r.enabled !== false);
  const snapshotRules = (sourceState.historyMode ? rulesSrc : enabledRules.length ? enabledRules : rulesSrc).map((r) => ({
    ...r,
    enabled: r.enabled !== false,
  }));

  const mainSegs = Array.isArray(sourceState.main?.segments)
    ? sourceState.main.segments
    : Array.isArray(sourceState.main_segments)
      ? sourceState.main_segments
      : Array.isArray(hr?.main_segments)
        ? hr.main_segments
        : [];
  const suppSegs = Array.isArray(sourceState.supplement?.segments)
    ? sourceState.supplement.segments
    : Array.isArray(sourceState.supplement_segments)
      ? sourceState.supplement_segments
      : Array.isArray(hr?.supplement_segments)
        ? hr.supplement_segments
        : [];

  const plainTasks =
    sourceState.tasks && !(sourceState.tasks instanceof Map) && typeof sourceState.tasks === 'object'
      ? sourceState.tasks
      : {};

  const tasks = {
    main_final: serializeSnapshotTask(sourceState.mainFinalTask ?? plainTasks.main_final ?? hr?.tasks?.main_final ?? null),
    supplement_final: serializeSnapshotTask(
      sourceState.supplementFinalTask ?? plainTasks.supplement_final ?? hr?.tasks?.supplement_final ?? null
    ),
    minutes_generate: serializeSnapshotTask(
      sourceState.minutesTask ??
        plainTasks.minutes_generate ??
        hr?.tasks?.minutes_generate ??
        (sourceState.minutesResult
          ? {
              task_id: `minutes-${meetingId || 'snapshot'}`,
              kind: 'minutes_generate',
              status: 'succeeded',
              processing_duration_ms: null,
              result: sourceState.minutesResult,
            }
          : null)
    ),
  };

  const nowIso = new Date().toISOString();
  const rawRecordId = overrides.record_id !== undefined ? overrides.record_id : hr?.record_id;
  return {
    schema_version: 1,
    ...(rawRecordId ? { record_id: rawRecordId } : {}),
    source: overrides.source ?? hr?.source ?? 'archived',
    pinned: overrides.pinned !== undefined ? Boolean(overrides.pinned) : Boolean(hr?.pinned),
    title: String(overrides.title ?? hr?.title ?? defaultTitle).trim() || defaultTitle,
    notes: String(overrides.notes ?? hr?.notes ?? ''),
    created_at: overrides.created_at ?? hr?.created_at ?? nowIso,
    updated_at: overrides.updated_at ?? hr?.updated_at ?? nowIso,
    meeting_id: meetingId,
    meeting_info: meetingInfo,
    rules: snapshotRules,
    main_segments: mainSegs.map((s) => ({ ...s })),
    supplement_segments: suppSegs.map((s) => ({ ...s })),
    tasks,
  };
}

function formatEvidenceTimestamp(audioStartMs) {
  if (audioStartMs === null || audioStartMs === undefined) return '';
  if (typeof audioStartMs === 'string' && audioStartMs.trim() === '') return '';
  if (typeof audioStartMs !== 'number' && typeof audioStartMs !== 'string') return '';
  const n = Number(audioStartMs);
  return Number.isFinite(n) && n >= 0 ? formatAudioMs(n) : '';
}

function renderEvidenceQuoteItem(ev) {
  const isSupp = ev.phase === 'supplement';
  const hasSeq = ev.seq !== null && ev.seq !== undefined && String(ev.seq).trim() !== '';
  const segId = ev.segment_id !== null && ev.segment_id !== undefined ? String(ev.segment_id).trim() : '';
  const ts = formatEvidenceTimestamp(ev.audio_start_ms);
  return `
    <div class="evidence-quote">
      <div class="evidence-meta">
        <span class="badge ${isSupp ? 'badge-warning' : 'badge-primary'}">${isSupp ? '补录' : '主会'}</span>
        ${hasSeq ? `<span class="badge badge-muted mono">seq #${escapeHtml(ev.seq)}</span>` : ''}
        ${segId ? `<span class="mono">${escapeHtml(segId)}</span>` : ''}
        ${ts ? `<span class="badge badge-navy mono">${escapeHtml(ts)}</span>` : ''}
      </div>
      <div>“${escapeHtml(ev.quote)}”</div>
    </div>
  `;
}

function renderTurnEvidence(turn) {
  const turnEvs = Array.isArray(turn?.evidence)
    ? turn.evidence.filter((ev) => ev && typeof ev === 'object')
    : [];
  if (!turnEvs.length) return '';

  const pillsHtml = turnEvs
    .map((ev) => {
      const isSupp = ev.phase === 'supplement';
      const phaseLabel = isSupp ? '补录' : '主会';
      const hasSeq = ev.seq !== null && ev.seq !== undefined && String(ev.seq).trim() !== '';
      const segId = ev.segment_id !== null && ev.segment_id !== undefined ? String(ev.segment_id).trim() : '';
      const locPart = hasSeq
        ? ` #${escapeHtml(ev.seq)}`
        : segId
          ? ` ${escapeHtml(segId)}`
          : '';
      const ts = formatEvidenceTimestamp(ev.audio_start_ms);
      const tsPart = ts ? ` · ${escapeHtml(ts)}` : '';
      const segTitle = segId ? ` title="${escapeHtml(segId)}"` : '';
      return `<span class="turn-evidence-pill ${isSupp ? 'is-supplement' : 'is-main'}"${segTitle}>${phaseLabel}${locPart}${tsPart}</span>`;
    })
    .join('');

  return `
    <div class="turn-evidence-bar">
      <div class="turn-evidence-pills">${pillsHtml}</div>
      <details class="turn-evidence-details">
        <summary>本轮原文 (${turnEvs.length})</summary>
        <div class="evidence-list">
          ${turnEvs.map((ev) => renderEvidenceQuoteItem(ev)).join('')}
        </div>
      </details>
    </div>
  `;
}

export function renderMinutesBlock(block) {
  const safeBlock = block && typeof block === 'object' ? block : {};
  const kind = safeBlock.kind === 'qa' || safeBlock.kind === 'case' ? safeBlock.kind : 'paragraph';
  const evidences = Array.isArray(safeBlock.evidence)
    ? safeBlock.evidence.filter((ev) => ev && typeof ev === 'object')
    : [];
  const turns = Array.isArray(safeBlock.turns)
    ? safeBlock.turns.filter((t) => t && typeof t === 'object')
    : [];

  let bodyHtml = '';
  if (kind === 'qa') {
    const modeBadge =
      safeBlock.source_mode === 'dialogue'
        ? '<span class="badge badge-primary">真实对话 dialogue</span>'
        : safeBlock.source_mode === 'summarized'
          ? '<span class="badge badge-purple">整理问答 summarized</span>'
          : '<span class="badge badge-navy">抽查问答</span>';
    bodyHtml = `
      <div class="minutes-block-head">
        <span class="minutes-block-title">${escapeHtml(safeBlock.title || '现场抽查与问答')}</span>
        ${modeBadge}
      </div>
      <div class="qa-turn-list">
        ${turns
          .map((t) => {
            const isQ = t.role === 'question';
            return `
              <div class="qa-turn">
                <span class="turn-badge ${isQ ? 'turn-badge-q' : 'turn-badge-a'}">${isQ ? 'Q' : 'A'}</span>
                <div class="qa-turn-body">
                  <div class="qa-turn-text">${escapeHtml(t.text)}</div>
                  ${renderTurnEvidence(t)}
                </div>
              </div>
            `;
          })
          .join('')}
      </div>
    `;
  } else if (kind === 'case') {
    const isUnexpanded =
      (typeof safeBlock.text === 'string' && safeBlock.text.includes('未展开讲述')) ||
      (turns.length === 1 && typeof turns[0]?.text === 'string' && turns[0].text.includes('未展开讲述'));
    bodyHtml = `
      <div class="minutes-block-head">
        <span class="minutes-block-title">⚠ 风险案例：${escapeHtml(safeBlock.title || '案例警示')}</span>
        <span class="badge ${isUnexpanded ? 'badge-muted' : 'badge-warning'}">${isUnexpanded ? '未展开讲述' : '案例防控'}</span>
      </div>
      ${turns.length
        ? `
          <div class="qa-turn-list">
            ${turns
              .map((t) => {
                const isBg = t.role === 'question';
                return `
                  <div class="qa-turn">
                    <span class="turn-badge ${isBg ? 'turn-badge-bg' : 'turn-badge-act'}">${isBg ? '事件背景' : '处置要求'}</span>
                    <div class="qa-turn-body">
                      <div class="qa-turn-text">${escapeHtml(t.text)}</div>
                      ${renderTurnEvidence(t)}
                    </div>
                  </div>
                `;
              })
              .join('')}
          </div>
        `
        : `<div style="white-space:pre-wrap;">${escapeHtml(safeBlock.text || '未展开讲述')}</div>`}
    `;
  } else {
    bodyHtml = `
      ${safeBlock.title ? `<div class="minutes-block-head"><span class="minutes-block-title">${escapeHtml(safeBlock.title)}</span></div>` : ''}
      <div style="white-space:pre-wrap;">${escapeHtml(safeBlock.text || '')}</div>
    `;
  }

  const hasTurns = (kind === 'qa' || kind === 'case') && turns.length > 0;
  const evidenceSummary = hasTurns
    ? `本块去重汇总引文 (${evidences.length})`
    : `查看原文引文 (${evidences.length})`;
  const evidenceHtml = evidences.length
    ? `
      <details class="evidence-details">
        <summary>${evidenceSummary}</summary>
        <div class="evidence-list">
          ${evidences.map((ev) => renderEvidenceQuoteItem(ev)).join('')}
        </div>
      </details>
    `
    : '';

  return `<div class="minutes-block kind-${escapeHtml(kind)}">${bodyHtml}${evidenceHtml}</div>`;
}

function todayDateStr() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function createPhaseState(defaultWaveSize, defaultIntervalSec) {
  return {
    rawText: '',
    format: '',
    segments: [],
    waveSize: defaultWaveSize,
    intervalSec: defaultIntervalSec,
    pushedCount: 0,
    nextSeq: 1,
    batchCounter: 1,
    running: false,
    paused: false,
    sending: false,
    finished: false,
    countdownSec: 0,
    waveLogs: [],
  };
}

function defaultMeetingInfo() {
  return {
    flight_no: 'CZ3101',
    flight_date: todayDateStr(),
    aircraft_type: 'B737-800',
    departure: '广州白云',
    arrival: '北京大兴',
    crew_leader_name: '林乘务长',
    crew_leader_employee_no: 'NH-8021',
    department: '客舱部一分部',
  };
}

export function initMeetingModule(root, { showToast, onHistoryChanged = null } = {}) {
  const state = {
    step: 1, // 1 | 2 | 3 | 4
    historyMode: false,
    historyRecord: null,
    presets: [],
    selectedPresetId: '',
    defaultRules: [],
    rules: [],
    rulesExpanded: false,
    meetingStarted: false,
    meetingId: generateId('mtg'),
    meetingInfo: defaultMeetingInfo(),
    startReceipt: null,

    main: createPhaseState(50, 60),
    supplement: createPhaseState(5, 15),

    // Task tracking
    tasks: new Map(), // task_id -> { task_id, kind, status, processing_duration_ms, result, next_minutes_task_id, error_code, startedAt, updatedAt }
    taskOrder: [],
    latestCoverage: null,
    latestCoverageTask: null,
    mainFinalTask: null,
    supplementFinalTask: null,
    minutesTask: null,
    minutesResult: null,

    // Coverage view filters
    coverageStage: 'main_final', // 'main_final' | 'supplement_final' | 'minutes_final'
    coverageFilter: 'all', // all | uncovered | covered
    coverageSearch: '',
    expandedRuleIds: new Set(),

    // Inspector
    inspectorOpen: false,
    inspectorTab: 'api', // api | callbacks
    selectedTraceId: null,
    callbacks: [],
    selectedCallbackId: null,
  };

  let countdownTimer = null;
  let pollTimer = null;
  let pollBusy = false;

  // ==================== Timers & Polling ====================

  function stopCountdown() {
    if (countdownTimer) {
      window.clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function startCountdownLoop() {
    stopCountdown();
    countdownTimer = window.setInterval(() => {
      const phaseKey = state.step === 3 ? 'supplement' : 'main';
      const p = state[phaseKey];
      if (!p.running || p.paused || p.sending || p.finished) return;
      if (p.countdownSec > 1) {
        p.countdownSec -= 1;
        updateReplayCountdownDom(phaseKey);
      } else {
        p.countdownSec = 0;
        updateReplayCountdownDom(phaseKey);
        dispatchNextWave(phaseKey, false);
      }
    }, 1000);
  }

  function ensurePolling() {
    if (pollTimer) return;
    pollTimer = window.setInterval(pollActiveTasks, 1200);
  }

  function stopPollingIfIdle() {
    const hasActive = Array.from(state.tasks.values()).some((t) => !TERMINAL_TASK_STATUSES.has(t.status));
    if (!hasActive && pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function trackTask(taskId, initial = {}) {
    if (!taskId) return;
    if (!state.tasks.has(taskId)) {
      state.taskOrder.unshift(taskId);
      state.tasks.set(taskId, {
        task_id: taskId,
        kind: initial.kind || 'unknown',
        status: initial.status || 'queued',
        processing_duration_ms: null,
        result: null,
        next_minutes_task_id: null,
        error_code: null,
        startedAt: Date.now(),
        updatedAt: Date.now(),
      });
    }
    ensurePolling();
    pollActiveTasks();
  }

  async function pollActiveTasks() {
    if (pollBusy) return;
    const activeIds = state.taskOrder.filter((id) => {
      const t = state.tasks.get(id);
      return t && !TERMINAL_TASK_STATUSES.has(t.status);
    });
    if (activeIds.length === 0) {
      stopPollingIfIdle();
      return;
    }
    pollBusy = true;
    let changed = false;

    try {
      for (const taskId of activeIds) {
        const res = await api.getSopTask(taskId, { record: false });
        if (!res.body || typeof res.body !== 'object') continue;
        const body = res.body;
        const prev = state.tasks.get(taskId);
        const nextStatus = body.status || prev.status;
        const nextKind = body.kind || prev.kind;
        const nextDuration = body.processing_duration_ms ?? prev.processing_duration_ms;
        const nextResult = body.result ?? prev.result;
        const nextMinutesId = body.next_minutes_task_id ?? prev.next_minutes_task_id;
        const nextErrorCode = body.error_code ?? prev.error_code;
        const hasDiff =
          prev.status !== nextStatus ||
          prev.kind !== nextKind ||
          prev.processing_duration_ms !== nextDuration ||
          prev.next_minutes_task_id !== nextMinutesId ||
          prev.error_code !== nextErrorCode ||
          (prev.result == null) !== (nextResult == null) ||
          TERMINAL_TASK_STATUSES.has(nextStatus);
        const updated = {
          ...prev,
          kind: nextKind,
          status: nextStatus,
          processing_duration_ms: nextDuration,
          result: nextResult,
          next_minutes_task_id: nextMinutesId,
          error_code: nextErrorCode,
          retryable: body.retryable,
          updatedAt: Date.now(),
        };
        state.tasks.set(taskId, updated);
        if (hasDiff) {
          changed = true;
        }

        if (TERMINAL_TASK_STATUSES.has(nextStatus)) {
          // Record terminal snapshot directly in API trace without firing a duplicate HTTP request
          api.recordExternalTrace({
            module: 'sop',
            method: 'GET',
            path: `/api/sop/tasks/${encodeURIComponent(taskId)}`,
            status: res.statusCode,
            http_status: res.httpStatus,
            latency_ms: res.latencyMs,
            processing_duration_ms:
              typeof body.processing_duration_ms === 'number' ? body.processing_duration_ms : null,
            request_body: null,
            response_body: body,
            error:
              res.error ||
              (res.statusCode >= 400 ? body?.message || body?.detail || `HTTP ${res.statusCode}` : ''),
          });

          if (nextStatus === 'succeeded' && updated.result) {
            if (updated.kind === 'minutes_generate') {
              state.minutesTask = updated;
              state.minutesResult = updated.result;
              const finalCov =
                updated.result.final_sop_coverage ??
                updated.result.sop_coverage ??
                updated.result.sop_review ??
                null;
              if (finalCov) {
                state.latestCoverage = finalCov;
                state.latestCoverageTask = updated;
                state.coverageStage = 'minutes_final';
              }
              showToast(`协作会议纪要已生成（耗时 ${formatDurationMs(updated.processing_duration_ms)}）`, 'success', 4500);
              state.step = 4;
              onHistoryChanged?.();
            } else {
              // Coverage task (main_live_review / main_final_review / supplement_review)
              state.latestCoverage = updated.result;
              state.latestCoverageTask = updated;
              if (updated.kind === 'main_final_review' || (updated.result.phase_scope === 'main' && updated.result.phase_final)) {
                state.mainFinalTask = updated;
                state.coverageStage = 'main_final';
                showToast(
                  `主会末检完成：覆盖 ${updated.result.covered_rule_count}/${updated.result.total_rule_count}，耗时 ${formatDurationMs(updated.processing_duration_ms)}`,
                  'success',
                  4500
                );
                onHistoryChanged?.();
              } else if (updated.result.phase_scope === 'main_and_supplement' && updated.result.phase_final) {
                state.supplementFinalTask = updated;
                state.coverageStage = 'supplement_final';
                showToast(
                  `补录末检完成：累计覆盖 ${updated.result.covered_rule_count}/${updated.result.total_rule_count}，耗时 ${formatDurationMs(updated.processing_duration_ms)}`,
                  'success',
                  4500
                );
                onHistoryChanged?.();
              }

              if (updated.next_minutes_task_id) {
                showToast('算法已自动触发协作会议纪要生成，正在实时追踪...', 'info', 4000);
                trackTask(updated.next_minutes_task_id, { kind: 'minutes_generate', status: 'queued' });
              }
            }
          } else if (nextStatus === 'failed') {
            showToast(`任务 ${updated.kind} 失败：${updated.error_code || 'UNKNOWN_ERROR'}`, 'danger', 5000);
          }
        }
      }
    } finally {
      pollBusy = false;
      stopPollingIfIdle();
      if (changed) {
        render();
      }
    }
  }

  // ==================== Actions ====================

  async function loadInitialData() {
    const [rulesRes, presetsRes] = await Promise.all([
      api.getDefaultSopRules(),
      api.getSopPresets(),
    ]);
    if (rulesRes.ok) {
      const list = normalizeArrayPayload(rulesRes.body, ['rules', 'items']);
      state.defaultRules = list.map((r) => ({ ...r, enabled: r.enabled !== false }));
      if (!state.historyMode) {
        state.rules = state.defaultRules.map((r) => ({ ...r }));
      }
    }
    if (presetsRes.ok) {
      state.presets = normalizeArrayPayload(presetsRes.body, ['presets', 'items']);
    }
    render();
  }

  function stopAllTimers() {
    stopCountdown();
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    pollBusy = false;
  }

  function loadHistoricalRecord(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return;
    stopAllTimers();

    state.historyMode = true;
    state.historyRecord = { ...snapshot };
    state.selectedPresetId = '';
    state.meetingStarted = true;
    state.startReceipt = null;
    state.meetingId = snapshot.meeting_id || generateId('mtg');

    const info = snapshot.meeting_info && typeof snapshot.meeting_info === 'object' ? snapshot.meeting_info : {};
    state.meetingInfo = {
      flight_no: info.flight_no || '',
      flight_date: info.flight_date || todayDateStr(),
      aircraft_type: info.aircraft_type || '',
      departure: info.departure || '',
      arrival: info.arrival || '',
      crew_leader_name: info.crew_leader_name || '',
      crew_leader_employee_no: info.crew_leader_employee_no || '',
      department: info.department || '',
    };

    const snapRules = Array.isArray(snapshot.rules) ? snapshot.rules : [];
    state.rules = snapRules.length
      ? snapRules.map((r) => ({ ...r, enabled: r.enabled !== false }))
      : state.defaultRules.map((r) => ({ ...r }));
    state.rulesExpanded = false;

    const mainSegs = Array.isArray(snapshot.main_segments) ? snapshot.main_segments : [];
    const mainMaxSeq = mainSegs.reduce((m, s) => Math.max(m, Number(s?.seq) || 0), mainSegs.length);
    state.main = {
      ...createPhaseState(state.main.waveSize, state.main.intervalSec),
      rawText: formatSegmentsAsText(mainSegs),
      format: 'history',
      segments: mainSegs.map((s) => ({ ...s })),
      pushedCount: mainSegs.length,
      nextSeq: mainMaxSeq + 1,
      finished: true,
    };

    const suppSegs = Array.isArray(snapshot.supplement_segments) ? snapshot.supplement_segments : [];
    const suppMaxSeq = suppSegs.reduce((m, s) => Math.max(m, Number(s?.seq) || 0), mainMaxSeq);
    state.supplement = {
      ...createPhaseState(state.supplement.waveSize, state.supplement.intervalSec),
      rawText: formatSegmentsAsText(suppSegs),
      format: suppSegs.length ? 'history' : '',
      segments: suppSegs.map((s) => ({ ...s })),
      pushedCount: suppSegs.length,
      nextSeq: suppMaxSeq + 1,
      finished: suppSegs.length > 0,
    };

    state.tasks.clear();
    state.taskOrder = [];
    const tasksObj = snapshot.tasks && typeof snapshot.tasks === 'object' ? snapshot.tasks : {};
    const mainFinal = tasksObj.main_final || null;
    const suppFinal = tasksObj.supplement_final || null;
    const minutesGen = tasksObj.minutes_generate || null;

    [mainFinal, suppFinal, minutesGen].filter(Boolean).forEach((t) => {
      const tid = t.task_id || generateId(t.kind || 'task');
      state.tasks.set(tid, { ...t, task_id: tid });
      state.taskOrder.unshift(tid);
    });

    state.mainFinalTask = mainFinal;
    state.supplementFinalTask = suppFinal;
    state.minutesTask = minutesGen;
    state.minutesResult = minutesGen?.result || null;

    state.coverageStage = pickDefaultCoverageStage(state);
    const activeInfo = extractStageCoverage(state.coverageStage, state);
    state.latestCoverage = activeInfo.coverage;
    state.latestCoverageTask = activeInfo.task;
    state.coverageFilter = 'all';
    state.coverageSearch = '';
    state.expandedRuleIds.clear();

    if (state.minutesResult) {
      state.step = 4;
    } else if (state.supplementFinalTask || state.supplement.segments.length > 0) {
      state.step = 3;
    } else if (state.mainFinalTask) {
      state.step = 2;
    } else {
      state.step = 1;
    }
    render();
  }

  function exitHistoricalRecord({ silent = false, onlyIfHistory = false } = {}) {
    if (onlyIfHistory && !state.historyMode) return;
    stopAllTimers();
    state.historyMode = false;
    state.historyRecord = null;
    state.selectedPresetId = '';
    state.step = 1;
    state.meetingStarted = false;
    state.meetingId = generateId('mtg');
    state.meetingInfo = defaultMeetingInfo();
    state.startReceipt = null;
    state.rules = state.defaultRules.map((r) => ({ ...r, enabled: r.enabled !== false }));
    state.rulesExpanded = false;
    state.main = createPhaseState(50, 60);
    state.supplement = createPhaseState(5, 15);
    state.tasks.clear();
    state.taskOrder = [];
    state.latestCoverage = null;
    state.latestCoverageTask = null;
    state.mainFinalTask = null;
    state.supplementFinalTask = null;
    state.minutesTask = null;
    state.minutesResult = null;
    state.coverageStage = 'main_final';
    state.coverageFilter = 'all';
    state.coverageSearch = '';
    state.expandedRuleIds.clear();
    if (!silent) {
      showToast('已退出历史回放模式，已重置为新的空白工作台', 'info');
    }
    render();
  }

  function getCurrentSnapshot(overrides = {}) {
    return formatHistorySnapshot(state, overrides);
  }

  function markHistoryArchived(updated = {}) {
    if (!state.historyRecord) return;
    const snap = updated.snapshot && typeof updated.snapshot === 'object' ? updated.snapshot : {};
    state.historyRecord = {
      ...state.historyRecord,
      ...snap,
      record_id: updated.record_id || snap.record_id || state.historyRecord.record_id,
      source: 'archived',
      pinned: updated.pinned ?? snap.pinned ?? updated.item?.pinned ?? state.historyRecord.pinned ?? false,
      title: updated.title ?? snap.title ?? state.historyRecord.title,
      notes: updated.notes ?? snap.notes ?? state.historyRecord.notes,
      updated_at: updated.updated_at ?? snap.updated_at ?? state.historyRecord.updated_at,
    };
    render();
  }

  function guardReadOnly() {
    if (!state.historyMode) return false;
    showToast(READ_ONLY_HINT, 'warning');
    return true;
  }

  function applyPreset(presetId) {
    if (guardReadOnly()) return;
    const preset = state.presets.find((p) => p.id === presetId);
    if (!preset) return;
    state.selectedPresetId = preset.id;
    state.meetingId = generateId(preset.id.replace(/^preset-/, 'mtg-'));
    if (preset.meeting_info && typeof preset.meeting_info === 'object') {
      state.meetingInfo = {
        ...state.meetingInfo,
        ...preset.meeting_info,
        flight_date: preset.meeting_info.flight_date || todayDateStr(),
      };
    }
    const mainSegs = Array.isArray(preset.main_segments) ? preset.main_segments : [];
    state.main = {
      ...createPhaseState(state.main.waveSize, state.main.intervalSec),
      rawText: preset.main_transcript_text || formatSegmentsAsText(mainSegs),
      format: 'preset',
      segments: mainSegs,
    };
    const suppSegs = Array.isArray(preset.supplement_segments) ? preset.supplement_segments : [];
    state.supplement = {
      ...createPhaseState(state.supplement.waveSize, state.supplement.intervalSec),
      rawText: preset.supplement_transcript_text || formatSegmentsAsText(suppSegs),
      format: suppSegs.length ? 'preset' : '',
      segments: suppSegs,
    };
    showToast(`已载入预置场景「${preset.name}」（主会 ${mainSegs.length} 段${suppSegs.length ? `，补录 ${suppSegs.length} 段` : ''}）`, 'success');
    render();
  }

  async function handleParseText(phaseKey) {
    if (guardReadOnly()) return;
    const p = state[phaseKey];
    if (!p.rawText.trim()) {
      showToast('请先粘贴转写文本或上传文件', 'warning');
      return;
    }
    const res = await api.parseTranscriptText(p.rawText);
    if (!res.ok) {
      showToast(res.error || '转写文本解析失败', 'danger');
      return;
    }
    p.segments = Array.isArray(res.body?.segments) ? res.body.segments : [];
    p.format = res.body?.format || 'parsed';
    showToast(`解析成功（格式：${p.format}），共 ${p.segments.length} 个分句`, 'success');
    render();
  }

  async function handleParseFile(phaseKey, file) {
    if (guardReadOnly()) return;
    if (!file) return;
    const res = await api.parseTranscriptFile(file);
    if (!res.ok) {
      showToast(res.error || '转写文件解析失败', 'danger');
      return;
    }
    const p = state[phaseKey];
    p.segments = Array.isArray(res.body?.segments) ? res.body.segments : [];
    p.format = res.body?.format || file.name;
    try {
      p.rawText = await file.text();
    } catch {
      // Optional preview text
    }
    showToast(`文件「${file.name}」解析成功，共 ${p.segments.length} 个分句`, 'success');
    render();
  }

  async function handleStartMeeting(autoStartReplay) {
    if (guardReadOnly()) return;
    const enabledRules = state.rules.filter((r) => r.enabled);
    if (enabledRules.length === 0) {
      showToast('请至少启用 1 条 SOP 规则后再启动会议', 'warning');
      return;
    }
    if (!state.meetingId.trim()) {
      state.meetingId = generateId('mtg');
    }
    if (!state.meetingInfo.flight_no.trim() || !state.meetingInfo.flight_date.trim()) {
      showToast('请填写航班号和航班日期', 'warning');
      return;
    }
    if (state.main.segments.length === 0 && state.main.rawText.trim()) {
      await handleParseText('main');
    }
    if (state.main.segments.length === 0) {
      showToast('请先解析或加载主会转写分句', 'warning');
      return;
    }

    const meetingInfoPayload = {
      flight_no: state.meetingInfo.flight_no.trim(),
      flight_date: state.meetingInfo.flight_date.trim(),
    };
    ['departure', 'arrival', 'aircraft_type', 'crew_leader_name', 'crew_leader_employee_no', 'department'].forEach((k) => {
      if (state.meetingInfo[k] && String(state.meetingInfo[k]).trim()) {
        meetingInfoPayload[k] = String(state.meetingInfo[k]).trim();
      }
    });

    const payload = {
      meeting_id: state.meetingId.trim(),
      rules: enabledRules,
      meeting_info: meetingInfoPayload,
    };

    const res = await api.startMeeting(payload);
    if (!res.ok) {
      showToast(`启动会议失败：${res.error || res.body?.message || res.statusCode}`, 'danger', 5000);
      render();
      return;
    }

    state.meetingStarted = true;
    state.startReceipt = res.body;
    state.step = 2;
    state.main.pushedCount = 0;
    state.main.nextSeq = 1;
    state.main.batchCounter = 1;
    state.main.finished = false;
    state.main.waveLogs = [];
    showToast(`会议已建立（冻结 ${res.body?.accepted_rule_count ?? enabledRules.length} 条 SOP 规则）`, 'success');
    render();

    if (autoStartReplay) {
      state.main.running = true;
      state.main.paused = false;
      await dispatchNextWave('main', false);
      startCountdownLoop();
    }
  }

  async function dispatchNextWave(phaseKey, pushAllRemaining = false) {
    if (guardReadOnly()) return;
    const p = state[phaseKey];
    if (!state.meetingStarted) {
      showToast('请先启动会议', 'warning');
      return;
    }
    if (p.sending || p.finished) return;

    const remaining = p.segments.slice(p.pushedCount);
    if (remaining.length === 0) {
      // Allow closing phase with empty final batch if already pushed segments
      if (p.pushedCount > 0 && !p.finished) {
        await sendEmptyFinalBatch(phaseKey);
      }
      return;
    }

    p.sending = true;
    render();

    const waveSegments = pushAllRemaining ? remaining : remaining.slice(0, Math.max(1, Number(p.waveSize) || 50));
    const isPhaseFinal = p.pushedCount + waveSegments.length >= p.segments.length;
    const batches = splitWaveIntoBatches(waveSegments, {
      meetingId: state.meetingId,
      phase: phaseKey,
      startSeq: p.nextSeq,
      isPhaseFinal,
      batchPrefix: `${phaseKey}-b`,
      startBatchIndex: p.batchCounter,
      maxBatchSize: 20,
    });

    const splitDesc = batches.map((b) => b.segments.length).join('+');
    const waveLog = {
      time: formatTimestamp(new Date()),
      count: waveSegments.length,
      splitDesc,
      batchCount: batches.length,
      isFinal: isPhaseFinal,
      taskIds: [],
      error: '',
    };

    try {
      for (const batch of batches) {
        const res = await api.pushTranscriptBatch(batch);
        if (!res.ok) {
          waveLog.error = res.error || res.body?.message || `HTTP ${res.statusCode}`;
          showToast(`推送批次 ${batch.batch_id} 失败：${waveLog.error}`, 'danger', 5000);
          p.paused = true;
          break;
        }
        p.pushedCount += batch.segments.length;
        p.nextSeq = Number(res.body?.next_expected_seq) || p.nextSeq + batch.segments.length;
        p.batchCounter += 1;

        const reviewTaskId = res.body?.review_task_id;
        if (reviewTaskId) {
          waveLog.taskIds.push(reviewTaskId);
          const inferredKind =
            batch.is_final && phaseKey === 'main'
              ? 'main_final_review'
              : phaseKey === 'supplement'
                ? 'supplement_review'
                : 'main_live_review';
          trackTask(reviewTaskId, { kind: inferredKind, status: res.body?.review_state || 'queued' });
        }
        if (batch.is_final) {
          p.finished = true;
          p.running = false;
          p.paused = false;
          p.countdownSec = 0;
        }
      }
    } finally {
      p.sending = false;
      p.waveLogs.unshift(waveLog);
      if (!p.finished && p.running && !p.paused) {
        p.countdownSec = Math.max(1, Number(p.intervalSec) || 60);
        startCountdownLoop();
      }
      render();
    }
  }

  async function sendEmptyFinalBatch(phaseKey) {
    const p = state[phaseKey];
    const [batch] = splitWaveIntoBatches([], {
      meetingId: state.meetingId,
      phase: phaseKey,
      startSeq: p.nextSeq,
      isPhaseFinal: true,
      batchPrefix: `${phaseKey}-b`,
      startBatchIndex: p.batchCounter,
    });
    p.sending = true;
    render();
    try {
      const res = await api.pushTranscriptBatch(batch);
      if (!res.ok) {
        showToast(`封口失败：${res.error || res.statusCode}`, 'danger');
        return;
      }
      p.batchCounter += 1;
      p.finished = true;
      p.running = false;
      if (res.body?.review_task_id) {
        trackTask(res.body.review_task_id, {
          kind: phaseKey === 'main' ? 'main_final_review' : 'supplement_review',
          status: 'queued',
        });
      }
    } finally {
      p.sending = false;
      render();
    }
  }

  async function handleSkipSupplementGenerateMinutes() {
    if (guardReadOnly()) return;
    if (!state.meetingStarted) return;
    const res = await api.generateMinutes(state.meetingId, { supplement_used: false });
    if (!res.ok) {
      showToast(`触发协作会议纪要失败：${res.error || res.body?.message || res.statusCode}`, 'danger', 5000);
      return;
    }
    const taskId = res.body?.task_id;
    if (taskId) {
      trackTask(taskId, { kind: 'minutes_generate', status: res.body?.status || 'queued' });
      state.step = 4;
      showToast(`已提交协作会议纪要生成任务（${taskId}），正在实时轮询结果...`, 'info', 4000);
    }
    render();
  }

  function resetSession() {
    if (state.historyMode) {
      exitHistoricalRecord();
      return;
    }
    stopAllTimers();
    state.step = 1;
    state.meetingStarted = false;
    state.meetingId = generateId('mtg');
    state.startReceipt = null;
    state.main = {
      ...createPhaseState(state.main.waveSize, state.main.intervalSec),
      rawText: state.main.rawText,
      format: state.main.format,
      segments: state.main.segments,
    };
    state.supplement = {
      ...createPhaseState(state.supplement.waveSize, state.supplement.intervalSec),
      rawText: state.supplement.rawText,
      format: state.supplement.format,
      segments: state.supplement.segments,
    };
    state.tasks.clear();
    state.taskOrder = [];
    state.latestCoverage = null;
    state.latestCoverageTask = null;
    state.mainFinalTask = null;
    state.supplementFinalTask = null;
    state.minutesTask = null;
    state.minutesResult = null;
    state.coverageStage = 'main_final';
    state.expandedRuleIds.clear();
    showToast('已重置会议测试会话，可重新配置并启动新会议', 'info');
    render();
  }

  async function refreshCallbacks() {
    const res = await api.getCallbacks('sop');
    if (res.ok) {
      state.callbacks = normalizeArrayPayload(res.body, ['items']);
      renderInspector();
    }
  }

  function updateReplayCountdownDom(phaseKey) {
    const el = root.querySelector(`[data-countdown-for="${phaseKey}"]`);
    if (!el) return;
    const p = state[phaseKey];
    if (p.finished) {
      el.textContent = '阶段已封口';
    } else if (p.sending) {
      el.textContent = '正在拆分推送中...';
    } else if (p.paused) {
      el.textContent = '已暂停';
    } else if (p.running) {
      el.textContent = `下一波倒计时：${p.countdownSec} 秒`;
    } else {
      el.textContent = '手动待命';
    }
  }

  // ==================== Render Helpers ====================

  async function archiveSnapshotToHistory(payload, triggerBtn = null, successMsg = '已收藏到历史归档') {
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const res = await api.archiveSopHistory(payload);
      if (!res.ok) {
        showToast(`归档收藏失败：${res.error || res.body?.detail || res.statusCode}`, 'danger', 5000);
        return null;
      }
      onHistoryChanged?.();
      showToast(successMsg, 'success');
      return res.body;
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  function getDisplayedCoverageContext() {
    const stages = getAllStageCoverages(state);
    const hasFinalStages = stages.some((s) => s.available);
    const activeStageInfo = hasFinalStages
      ? stages.find((s) => s.stage === state.coverageStage && s.available) || stages.find((s) => s.available)
      : null;
    const cov = activeStageInfo ? activeStageInfo.coverage : state.latestCoverage;
    return { stages, hasFinalStages, activeStageInfo, cov };
  }

  function renderHistoryBanner() {
    if (!state.historyMode || !state.historyRecord) return '';
    const hr = state.historyRecord;
    const info = state.meetingInfo || {};
    const isPinned = Boolean(hr.pinned);
    const isDb = hr.source === 'db';
    const route = info.departure || info.arrival ? `${info.departure || '—'} → ${info.arrival || '—'}` : '';
    const title = hr.title || info.flight_no || state.meetingId;

    return `
      <div id="history-banner" class="history-banner">
        <div class="history-banner-info">
          <div class="history-banner-title-row">
            <span class="badge badge-warning">只读回放</span>
            ${isPinned ? '<span class="badge badge-pinned">📌 置顶标杆</span>' : ''}
            <span class="badge ${isDb ? 'badge-navy' : 'badge-primary'}">${isDb ? '实时库' : '已归档'}</span>
            <span class="history-banner-title">正在查看历史记录（只读回放）：${escapeHtml(title)}</span>
          </div>
          <div class="history-banner-meta">
            <span>会议 ID：<span class="mono">${escapeHtml(state.meetingId)}</span></span>
            ${info.flight_no ? `<span>航班：<strong>${escapeHtml(info.flight_no)}</strong></span>` : ''}
            ${info.flight_date ? `<span>日期：<strong>${escapeHtml(info.flight_date)}</strong></span>` : ''}
            ${route ? `<span>航线：<strong>${escapeHtml(route)}</strong></span>` : ''}
            ${info.crew_leader_name ? `<span>乘务长：<strong>${escapeHtml(info.crew_leader_name)}</strong></span>` : ''}
          </div>
          ${hr.notes ? `<div class="history-banner-notes">备注：${escapeHtml(hr.notes)}</div>` : ''}
        </div>
        <div class="history-banner-actions">
          ${isDb ? '<button type="button" class="btn btn-primary btn-sm" data-action="archive-current-history">归档收藏</button>' : ''}
          <button type="button" class="btn btn-secondary btn-sm" data-action="export-current-history">导出 JSON</button>
          <button type="button" class="btn btn-navy btn-sm" data-action="exit-history">退出历史 / 开始新测试</button>
        </div>
      </div>
    `;
  }

  function renderWizardBar() {
    const steps = [
      { n: 1, title: '① 会议与规则配置', desc: state.meetingStarted ? `已建会 · ${state.meetingId}` : '选择预置/转写与 SOP 规则' },
      { n: 2, title: '② 主会推流 & SOP 审查', desc: state.mainFinalTask ? `末检 ${formatDurationMs(state.mainFinalTask.processing_duration_ms)}` : `${state.main.pushedCount}/${state.main.segments.length} 段` },
      { n: 3, title: '③ 补录（可选/跳过）', desc: state.supplementFinalTask ? '补录末检已完成' : state.supplement.pushedCount ? `已推 ${state.supplement.pushedCount} 段` : '补齐遗漏项或直接跳过' },
      { n: 4, title: '④ 协作会议纪要', desc: state.minutesResult ? '正式纪要已就绪' : hasMinutesRunning() ? '纪要生成中...' : '待生成' },
    ];
    return `
      <div class="wizard-bar">
        ${steps
          .map((s) => {
            const isActive = state.step === s.n;
            const isDone =
              (s.n === 1 && state.meetingStarted) ||
              (s.n === 2 && Boolean(state.mainFinalTask)) ||
              (s.n === 3 && Boolean(state.supplementFinalTask)) ||
              (s.n === 4 && Boolean(state.minutesResult));
            const locked = !state.historyMode && s.n > 1 && !state.meetingStarted;
            return `
              <button type="button" class="wizard-step ${isActive ? 'active' : ''} ${isDone ? 'done' : ''}" data-go-step="${s.n}" ${locked ? 'disabled' : ''}>
                <span class="wizard-num">${isDone ? '✓' : s.n}</span>
                <div class="wizard-meta">
                  <div class="wizard-title">${escapeHtml(s.title)}</div>
                  <div class="wizard-desc">${escapeHtml(s.desc)}</div>
                </div>
              </button>
            `;
          })
          .join('')}
      </div>
    `;
  }

  function hasMinutesRunning() {
    return Array.from(state.tasks.values()).some(
      (t) => t.kind === 'minutes_generate' && !TERMINAL_TASK_STATUSES.has(t.status)
    );
  }

  function renderStep1() {
    const ro = state.historyMode;
    const roDis = ro ? `disabled title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    const roRead = ro ? `readonly title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    const enabledCount = state.rules.filter((r) => r.enabled).length;
    const speakers = new Set(state.main.segments.map((s) => s.speaker_id || 'speaker')).size;

    return `
      <div class="card card-pad">
        <div class="toolbar">
          <div>
            <h2 class="card-title">快速载入预置测试场景</h2>
            <p class="card-subtitle">选择合成场景可一键填充航班元信息、主会/补录转写，直接验证完整闭环。</p>
          </div>
          ${state.meetingStarted ? `<button type="button" class="btn btn-danger-outline btn-sm" data-action="reset" ${roDis}>重置当前会议</button>` : ''}
        </div>
        <div class="preset-chips mt-12">
          ${state.presets.length
            ? state.presets
                .map(
                  (p) => `
                  <button type="button" class="preset-chip ${state.selectedPresetId === p.id ? 'selected' : ''}" data-preset-id="${escapeHtml(p.id)}" ${roDis}>
                    <span class="preset-chip-title">${escapeHtml(p.name || p.id)}</span>
                    <span class="preset-chip-desc">${escapeHtml(p.description || '')}</span>
                    <div class="mt-8">
                      <span class="badge badge-primary">主会 ${(p.main_segments || []).length} 段</span>
                      ${(p.supplement_segments || []).length ? `<span class="badge badge-warning">补录 ${p.supplement_segments.length} 段</span>` : '<span class="badge badge-success">主会直出纪要</span>'}
                    </div>
                  </button>
                `
                )
                .join('')
            : '<div class="muted-text text-sm">正在加载预置场景...</div>'}
        </div>
      </div>

      <div class="grid-2 mt-16">
        <div class="card card-pad">
          <h3 class="card-title">会议与航班元信息</h3>
          <p class="card-subtitle">建会时冻结至算法侧，自动纪要会原样带回这些航班字段。</p>
          <div class="form-stack mt-12">
            <label class="field">
              <span class="field-label">会议 ID (meeting_id) <span class="req">*</span></span>
              <div class="input-group">
                <input type="text" class="input mono" data-meta-field="meetingId" value="${escapeHtml(state.meetingId)}" ${roRead} />
                <button type="button" class="btn btn-secondary btn-sm" data-action="regen-meeting-id" ${roDis}>重新生成</button>
              </div>
            </label>
            <div class="grid-2">
              <label class="field">
                <span class="field-label">航班号 <span class="req">*</span></span>
                <input type="text" class="input" data-meta-field="flight_no" value="${escapeHtml(state.meetingInfo.flight_no)}" ${roRead} />
              </label>
              <label class="field">
                <span class="field-label">航班日期 <span class="req">*</span></span>
                <input type="date" class="input" data-meta-field="flight_date" value="${escapeHtml(state.meetingInfo.flight_date)}" ${roRead} />
              </label>
            </div>
            <div class="grid-3">
              <label class="field">
                <span class="field-label">机型</span>
                <input type="text" class="input" data-meta-field="aircraft_type" value="${escapeHtml(state.meetingInfo.aircraft_type || '')}" ${roRead} />
              </label>
              <label class="field">
                <span class="field-label">出发地</span>
                <input type="text" class="input" data-meta-field="departure" value="${escapeHtml(state.meetingInfo.departure || '')}" ${roRead} />
              </label>
              <label class="field">
                <span class="field-label">目的地</span>
                <input type="text" class="input" data-meta-field="arrival" value="${escapeHtml(state.meetingInfo.arrival || '')}" ${roRead} />
              </label>
            </div>
            <div class="grid-2">
              <label class="field">
                <span class="field-label">乘务长姓名</span>
                <input type="text" class="input" data-meta-field="crew_leader_name" value="${escapeHtml(state.meetingInfo.crew_leader_name || '')}" ${roRead} />
              </label>
              <label class="field">
                <span class="field-label">所属部门</span>
                <input type="text" class="input" data-meta-field="department" value="${escapeHtml(state.meetingInfo.department || '')}" ${roRead} />
              </label>
            </div>
          </div>
        </div>

        <div class="card card-pad">
          <div class="toolbar">
            <div>
              <h3 class="card-title">主会转写文本输入</h3>
              <p class="card-subtitle">支持拖拽上传 <code class="inline-code">.txt</code> / <code class="inline-code">.json</code> 转写文件，或直接粘贴后解析为标准分句。</p>
            </div>
            <button type="button" class="btn btn-secondary btn-sm" data-parse-phase="main" ${roDis}>解析转写</button>
          </div>

          <div class="dropzone mt-12" data-dropzone="main">
            <input type="file" class="hidden" data-file-input="main" accept=".txt,.json" ${roDis} />
            <div class="dropzone-title">${ro ? '历史回放只读模式：主会转写已冻结' : '拖拽主会转写文件到此处，或点击选择文件'}</div>
            <div class="dropzone-hint">支持分句时间戳文本、asr_result.json 或逐行对话文本</div>
          </div>

          <textarea class="textarea mt-12" data-transcript-input="main" rows="5" placeholder="粘贴主会转写文本，点击右上角「解析转写」..." ${roRead}>${escapeHtml(state.main.rawText)}</textarea>

          <div class="toolbar mt-8">
            <div class="toolbar-group">
              <span class="badge ${state.main.segments.length ? 'badge-success' : 'badge-muted'}">已解析 ${state.main.segments.length} 段</span>
              ${state.main.segments.length ? `<span class="badge badge-navy">${speakers} 位发言人</span>` : ''}
              ${state.main.format ? `<span class="badge badge-muted">格式：${escapeHtml(state.main.format)}</span>` : ''}
            </div>
          </div>

          ${state.main.segments.length
            ? `
              <details class="evidence-details mt-8">
                <summary>查看主会解析分句预览（共 ${state.main.segments.length} 段）</summary>
                <div class="table-wrap mt-8" style="max-height:220px;overflow-y:auto;">
                  <table class="data-table">
                    <thead><tr><th>Seq</th><th>发言人</th><th>时间</th><th>内容</th></tr></thead>
                    <tbody>
                      ${state.main.segments
                        .slice(0, 60)
                        .map(
                          (seg, i) => `
                          <tr>
                            <td class="mono text-xs">${escapeHtml(seg.seq ?? i + 1)}</td>
                            <td class="text-xs">${escapeHtml(seg.speaker_id || '—')}</td>
                            <td class="mono text-xs">${escapeHtml(formatAudioMs(seg.audio_start_ms) || '—')}</td>
                            <td class="text-xs">${escapeHtml(seg.text)}</td>
                          </tr>
                        `
                        )
                        .join('')}
                      ${state.main.segments.length > 60 ? `<tr><td colspan="4" class="empty-cell">仅展示前 60 段，完整共 ${state.main.segments.length} 段</td></tr>` : ''}
                    </tbody>
                  </table>
                </div>
              </details>
            `
            : ''}
        </div>
      </div>

      <!-- Collapsible SOP Rules Editor -->
      <div class="card mt-16">
        <div class="card-header">
          <div>
            <h3 class="card-title">
              本场 SOP 规则快照
              <span class="badge badge-primary">已启用 ${enabledCount} / ${state.rules.length} 条</span>
            </h3>
            <p class="card-subtitle">默认加载自 docs/静态SOP.json，可按需勾选启用/停用部分规则进行对比测试。</p>
          </div>
          <div class="toolbar-group">
            <button type="button" class="btn btn-ghost btn-sm" data-action="rules-all-on" ${roDis}>全选</button>
            <button type="button" class="btn btn-ghost btn-sm" data-action="rules-all-off" ${roDis}>全不选</button>
            <button type="button" class="btn btn-secondary btn-sm" data-action="toggle-rules-editor">
              ${state.rulesExpanded ? '收起规则清单' : '展开编辑规则'}
            </button>
          </div>
        </div>
        ${state.rulesExpanded ? renderRulesEditorList() : ''}
      </div>

      ${ro
        ? `<div class="alert alert-warning mt-16">${escapeHtml(READ_ONLY_HINT)}</div>`
        : ''}

      <div class="toolbar mt-16">
        <div class="muted-text text-sm">
          提示：推送主会转写时，控制台会自动将每波（默认 50 段）拆分为 ≤20 段/批依次送入算法，并在最后一批设置 <span class="mono">is_final=true</span>。
        </div>
        <div class="toolbar-group">
          <button type="button" class="btn btn-secondary btn-lg" data-action="start-only" ${roDis}>仅启动会议（手动推流）</button>
          <button type="button" class="btn btn-primary btn-lg" data-action="start-and-replay" ${roDis}>启动会议并开始主会推流</button>
        </div>
      </div>
    `;
  }

  function renderRulesEditorList() {
    if (state.rules.length === 0) {
      return '<div class="card-pad muted-text">未加载到默认 SOP 规则。</div>';
    }
    const roDis = state.historyMode ? `disabled title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    return `
      <div class="card-pad">
        ${state.rules
          .map(
            (r, idx) => `
            <div class="rule-card">
              <div class="rule-card-summary" style="cursor:default;">
                <label class="checkbox-row" style="flex:1;">
                  <input type="checkbox" data-rule-toggle="${idx}" ${r.enabled ? 'checked' : ''} ${roDis} />
                  <span class="rule-name">${escapeHtml(r.name)}</span>
                  <span class="badge badge-navy">${escapeHtml(r.sopStage || r.itemCategory || '')}</span>
                  <span class="badge badge-muted">${escapeHtml(r.coverageMode || 'any')}</span>
                  <span class="badge ${r.riskLevel === '高' ? 'badge-danger' : r.riskLevel === '中' ? 'badge-warning' : 'badge-muted'}">风险:${escapeHtml(r.riskLevel || '—')}</span>
                  <span class="mono text-xs muted-text">${escapeHtml(r.id)}</span>
                </label>
                <span class="text-xs muted-text">${(r.recognitionPoints || []).length} 个识别要点</span>
              </div>
              <div style="padding:0 16px 10px 38px;">
                <div class="text-xs muted-text">
                  要点：${(r.recognitionPoints || []).map((pt) => `<span class="badge badge-muted" style="margin:2px 4px 2px 0;">${escapeHtml(pt.name)}</span>`).join('')}
                </div>
              </div>
            </div>
          `
          )
          .join('')}
      </div>
    `;
  }

  function renderReplayController(phaseKey) {
    const p = state[phaseKey];
    const ro = state.historyMode;
    const roTitle = ro ? `title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    const isMain = phaseKey === 'main';
    const total = p.segments.length;
    const pct = total > 0 ? Math.min(100, Math.round((p.pushedCount / total) * 100)) : 0;

    return `
      <div class="card card-pad">
        <div class="replay-bar">
          <div>
            <h3 class="card-title">
              ${isMain ? '主会实时推流控制器' : '补录阶段推流控制器'}
              <span class="badge ${ro ? 'badge-warning' : p.finished ? 'badge-success' : p.sending ? 'badge-primary' : p.running && !p.paused ? 'badge-primary' : 'badge-muted'}" data-countdown-for="${phaseKey}">
                ${ro ? '历史回放只读' : p.finished ? '阶段已封口' : p.sending ? '正在拆分推送中...' : p.paused ? '已暂停' : p.running ? `下一波倒计时：${p.countdownSec} 秒` : '手动待命'}
              </span>
            </h3>
            <p class="card-subtitle">会议 <span class="mono">${escapeHtml(state.meetingId)}</span> · 单批上限 20 段，超长波次自动连续拆批发送。</p>
          </div>
          <div class="replay-params">
            <label class="inline-param">
              <span>每波段数</span>
              <input type="number" min="1" max="500" class="input input-sm" data-phase-param="${phaseKey}:waveSize" value="${p.waveSize}" ${ro || p.sending ? 'disabled' : ''} ${roTitle} />
            </label>
            <label class="inline-param">
              <span>波次间隔(秒)</span>
              <input type="number" min="1" max="600" class="input input-sm" data-phase-param="${phaseKey}:intervalSec" value="${p.intervalSec}" ${ro || p.sending ? 'disabled' : ''} ${roTitle} />
            </label>
            <button type="button" class="btn btn-secondary btn-sm" data-replay-action="${phaseKey}:toggle-pause" ${ro || p.finished || total === 0 ? 'disabled' : ''} ${roTitle}>
              ${p.running && !p.paused ? '暂停自动推流' : '开始/继续自动推流'}
            </button>
            <button type="button" class="btn btn-primary btn-sm" data-replay-action="${phaseKey}:next-wave" ${ro || p.finished || p.sending || total === 0 ? 'disabled' : ''} ${roTitle}>
              立即推下一波
            </button>
            <button type="button" class="btn btn-navy btn-sm" data-replay-action="${phaseKey}:push-all" ${ro || p.finished || p.sending || total === 0 ? 'disabled' : ''} ${roTitle}>
              ${isMain ? '一键推完主会' : '一键推完补录'}
            </button>
            <button type="button" class="btn btn-danger-outline btn-sm" data-action="reset" ${ro ? 'disabled' : ''} ${roTitle}>重置会话</button>
          </div>
        </div>

        <div class="progress-strip">
          <div class="progress-head">
            <span>已推送 <strong>${p.pushedCount}</strong> / ${total} 段（${pct}%） · 下一期望 seq: <span class="mono">${p.nextSeq}</span></span>
            <span class="muted-text text-xs">已派发 ${p.waveLogs.length} 波</span>
          </div>
          <div class="coverage-bar-track">
            <div class="coverage-bar-fill" style="width:${pct}%;"></div>
          </div>
        </div>

        ${p.waveLogs.length
          ? `
            <div class="mt-12 text-xs muted-text" style="display:flex;flex-wrap:wrap;gap:6px;">
              ${p.waveLogs
                .slice(0, 6)
                .map(
                  (w, i) => `
                  <span class="badge ${w.error ? 'badge-danger' : w.isFinal ? 'badge-success' : 'badge-muted'}">
                    #${p.waveLogs.length - i} (${escapeHtml(w.time)}) ${escapeHtml(w.count)}段→[${escapeHtml(w.splitDesc)}]${w.isFinal ? ' · is_final' : ''}${w.error ? ` · 失败:${escapeHtml(w.error)}` : ''}
                  </span>
                `
                )
                .join('')}
            </div>
          `
          : ''}
      </div>
    `;
  }

  function renderActiveTasksStrip() {
    if (state.taskOrder.length === 0) return '';
    const items = state.taskOrder.slice(0, 6).map((id) => state.tasks.get(id)).filter(Boolean);
    return `
      <div class="card card-pad mt-12" style="padding:12px 16px;">
        <div class="toolbar">
          <span class="text-sm" style="font-weight:700;color:var(--navy);">异步任务追踪</span>
          <div class="toolbar-group">
            ${items
              .map((t) => {
                const isDone = t.status === 'succeeded';
                const isFail = t.status === 'failed';
                const cls = isDone ? 'badge-success' : isFail ? 'badge-danger' : 'badge-primary';
                const dur = t.processing_duration_ms !== null ? ` · ${formatDurationMs(t.processing_duration_ms)}` : '';
                return `
                  <span class="badge ${cls}" title="task_id: ${escapeHtml(t.task_id)}">
                    ${!TERMINAL_TASK_STATUSES.has(t.status) ? '<span class="spinner" style="width:10px;height:10px;border-width:1.5px;"></span>' : ''}
                    ${escapeHtml(t.kind)} (${escapeHtml(t.status)}${escapeHtml(dur)})
                  </span>
                `;
              })
              .join('')}
          </div>
        </div>
      </div>
    `;
  }

  function renderMissingPointsReminder(cov, stats, stageLabel) {
    if (!cov || stats.omittedCount <= 0) return '';
    const rules = Array.isArray(cov.rules) ? cov.rules : [];
    const omittedRules = rules.filter((r) => r.status !== 'covered');
    if (omittedRules.length === 0) return '';
    return `
      <div class="missing-points-box">
        <div class="missing-points-title">
          ⚠ ${escapeHtml(stageLabel || '当前阶段')}缺失要点提醒（共 ${omittedRules.length} 项遗漏规则）
        </div>
        <div class="missing-points-grid">
          ${omittedRules
            .map((r) => {
              const missingPts = Array.isArray(r.missing_points) && r.missing_points.length
                ? r.missing_points
                : Array.isArray(r.point_results)
                  ? r.point_results.filter((pt) => pt.status !== 'covered').map((pt) => pt.point_name)
                  : [];
              return `
                <div class="missing-point-row">
                  <span class="badge badge-danger">${escapeHtml(r.risk_level || '遗漏')}</span>
                  <strong>${escapeHtml(r.rule_name)}</strong>
                  <span class="mono text-xs muted-text">${escapeHtml(r.rule_id)}</span>
                  ${missingPts.length
                    ? `<span class="text-xs muted-text">缺失要点：${missingPts.map((m) => escapeHtml(m)).join('、')}</span>`
                    : r.explanation
                      ? `<span class="text-xs muted-text">${escapeHtml(r.explanation)}</span>`
                      : ''}
                </div>
              `;
            })
            .join('')}
        </div>
      </div>
    `;
  }

  function renderCoverageGroupsHtml(cov, stats) {
    if (!cov) {
      return '<div class="empty-cell mt-12">尚未收到 SOP 审查结果。推送转写批次后，控制台会自动轮询任务并在此渲染结构化覆盖详情。</div>';
    }
    const query = state.coverageSearch.trim().toLowerCase();
    const filteredGroups = stats.groups
      .map((g) => ({
        ...g,
        rules: g.rules.filter((r) => {
          if (state.coverageFilter === 'uncovered' && r.status === 'covered') return false;
          if (state.coverageFilter === 'covered' && r.status !== 'covered') return false;
          if (query) {
            const hay = `${r.rule_name} ${r.rule_id} ${r.sop_stage} ${r.explanation || ''}`.toLowerCase();
            if (!hay.includes(query)) return false;
          }
          return true;
        }),
      }))
      .filter((g) => g.rules.length > 0);
    if (filteredGroups.length === 0) {
      return '<div class="empty-cell mt-12">当前筛选条件下无匹配规则。</div>';
    }
    return filteredGroups
      .map(
        (g) => `
        <div class="sop-stage-group">
          <div class="sop-stage-head">
            <span>${escapeHtml(g.stage)}</span>
            <span class="badge ${g.covered === g.total ? 'badge-success' : 'badge-warning'}">${g.covered} / ${g.total} 已覆盖</span>
          </div>
          ${g.rules.map((r) => renderCoverageRuleCard(r)).join('')}
        </div>
      `
      )
      .join('');
  }

  function renderSopCoverageDashboard() {
    const { stages, hasFinalStages, activeStageInfo, cov } = getDisplayedCoverageContext();
    const stats = activeStageInfo ? activeStageInfo.stats : computeSopStats(cov);
    const stageDurationMs = activeStageInfo ? activeStageInfo.durationMs : state.latestCoverageTask?.processing_duration_ms ?? null;
    const latestTask = activeStageInfo?.task || state.latestCoverageTask;
    const activeRunning = Array.from(state.tasks.values()).find((t) => !TERMINAL_TASK_STATUSES.has(t.status));

    const durationLabel = activeStageInfo ? `${activeStageInfo.label}耗时` : '主会末检耗时 / 最新任务';
    const isMainFinalStage = activeStageInfo?.stage === 'main_final';
    const durationCardCls =
      stageDurationMs !== null
        ? isMainFinalStage
          ? stageDurationMs <= 60000
            ? 'kpi-emerald'
            : 'kpi-amber'
          : 'kpi-emerald'
        : 'kpi-amber';
    const covSub = cov
      ? cov.phase_scope
        ? `阶段范围：${cov.phase_scope}${cov.through_seq ? ` · through_seq ${cov.through_seq}` : ''}`
        : `当前视图：${activeStageInfo?.label || 'SOP 复核'}`
      : '等待首轮审查结果';

    return `
      <div class="kpi-strip mt-16">
        <div class="kpi-card kpi-primary">
          <span class="kpi-label">SOP 规则覆盖率</span>
          <span class="kpi-value">${cov ? `${stats.ratePercent}%` : '—'}</span>
          <div class="coverage-bar-track"><div class="coverage-bar-fill" style="width:${cov ? stats.ratePercent : 0}%;"></div></div>
        </div>
        <div class="kpi-card kpi-emerald">
          <span class="kpi-label">已覆盖 / 总规则数</span>
          <span class="kpi-value">${cov ? `${stats.coveredCount} / ${stats.totalCount}` : '—'}</span>
          <span class="kpi-sub">${escapeHtml(covSub)}</span>
        </div>
        <div class="kpi-card kpi-crimson">
          <span class="kpi-label">当前遗漏规则数</span>
          <span class="kpi-value" style="color:${stats.omittedCount > 0 ? 'var(--crimson-dark)' : 'var(--emerald-dark)'};">${cov ? stats.omittedCount : '—'}</span>
          <span class="kpi-sub">${stats.omittedCount > 0 ? '建议进入补录或人工确认' : cov ? '所有必讲规则已全部覆盖' : '暂无审查数据'}</span>
        </div>
        <div class="kpi-card ${durationCardCls}">
          <span class="kpi-label">${escapeHtml(durationLabel)}</span>
          <span class="kpi-value kpi-value-sm">
            ${stageDurationMs !== null ? formatDurationMs(stageDurationMs) : activeRunning ? `${escapeHtml(activeRunning.status)}...` : latestTask ? formatDurationMs(latestTask.processing_duration_ms) : '待执行'}
          </span>
          <span class="kpi-sub">
            ${stageDurationMs !== null
              ? isMainFinalStage
                ? stageDurationMs <= 60000
                  ? '✓ 达标（≤ 60s）'
                  : '⚠ 超出 60s 目标阈值'
                : `✓ 已完成（${activeStageInfo?.badgeText || '—'}）`
              : activeRunning
                ? `正在运行：${escapeHtml(activeRunning.kind)}`
                : latestTask
                  ? `最新：${escapeHtml(latestTask.kind)}`
                  : '推送批次后自动轮询'}
          </span>
        </div>
      </div>

      ${renderMainFinalDecisionBar()}

      <div class="card card-pad mt-16">
        <div class="toolbar">
          <div>
            <h3 class="card-title">SOP 覆盖明细视图</h3>
            <p class="card-subtitle">支持切换主会末检 / 补录末检 / 纪要终审三阶段覆盖结果，逐条查看要点与引文证据。</p>
          </div>
          <div class="toolbar-group">
            <div class="stage-switcher-bar" role="tablist" aria-label="SOP 覆盖阶段切换">
              ${stages
                .map((s) => {
                  const isSelected = hasFinalStages && activeStageInfo?.stage === s.stage;
                  return `
                    <button
                      type="button"
                      class="stage-switch-btn ${isSelected ? 'active' : ''} ${s.available ? '' : 'is-empty'}"
                      data-cov-stage="${s.stage}"
                      role="tab"
                      aria-selected="${isSelected ? 'true' : 'false'}"
                      ${s.available ? '' : 'disabled'}
                    >
                      <span>${escapeHtml(s.label)}</span>
                      <span class="badge ${s.available ? (s.stats.omittedCount === 0 ? 'badge-success' : 'badge-primary') : 'badge-muted'}">${escapeHtml(s.badgeText)}</span>
                    </button>
                  `;
                })
                .join('')}
            </div>
            ${!state.historyMode && hasFinalStages
              ? '<button type="button" class="btn btn-secondary btn-sm" data-action="archive-live-session">收藏到历史归档</button>'
              : ''}
          </div>
        </div>

        <div class="toolbar mt-12">
          <div class="segmented-control">
            <button type="button" class="seg-opt ${state.coverageFilter === 'all' ? 'active' : ''}" data-cov-filter="all">全部 (${stats.totalCount})</button>
            <button type="button" class="seg-opt ${state.coverageFilter === 'uncovered' ? 'active' : ''}" data-cov-filter="uncovered">仅看遗漏 (${stats.omittedCount})</button>
            <button type="button" class="seg-opt ${state.coverageFilter === 'covered' ? 'active' : ''}" data-cov-filter="covered">仅看已覆盖 (${stats.coveredCount})</button>
          </div>
          <div class="toolbar-group">
            <input type="search" class="input input-sm" style="width:180px;" placeholder="搜索规则名称/ID..." data-cov-search value="${escapeHtml(state.coverageSearch)}" />
            <button type="button" class="btn btn-secondary btn-sm" data-action="expand-all-rules">全部展开</button>
            <button type="button" class="btn btn-secondary btn-sm" data-action="collapse-all-rules">全部收起</button>
          </div>
        </div>

        ${renderMissingPointsReminder(cov, stats, activeStageInfo?.label)}

        <div id="sop-coverage-groups">
          ${renderCoverageGroupsHtml(cov, stats)}
        </div>
      </div>
    `;
  }

  function renderMainFinalDecisionBar() {
    if (!state.mainFinalTask || state.mainFinalTask.status !== 'succeeded') return '';
    if (state.minutesResult) {
      return `
        <div class="decision-bar">
          <div>
            <div style="font-weight:700;color:var(--navy);">协作会议纪要已生成完成</div>
            <div class="text-sm muted-text">可直接前往第 ④ 步查看正式纪要与全文复核覆盖率。</div>
          </div>
          <button type="button" class="btn btn-emerald" data-go-step="4">查看协作会议纪要 →</button>
        </div>
      `;
    }
    if (state.mainFinalTask.next_minutes_task_id || hasMinutesRunning()) {
      return `
        <div class="decision-bar">
          <div>
            <div style="font-weight:700;color:var(--navy);">主会全覆盖 / 已自动触发协作会议纪要生成</div>
            <div class="text-sm muted-text">正在后台轮询纪要生成任务，完成后将自动跳转展示。</div>
          </div>
          <button type="button" class="btn btn-primary" data-go-step="4">前往纪要页查看进度</button>
        </div>
      `;
    }
    if (state.step === 3) return '';
    const stats = computeSopStats(state.mainFinalTask.result);
    const roDis = state.historyMode ? `disabled title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    return `
      <div class="decision-bar">
        <div>
          <div style="font-weight:800;font-size:15px;color:var(--navy);">
            主会末检已完成（覆盖率 ${stats.ratePercent}%，遗漏 ${stats.omittedCount} 项，耗时 ${formatDurationMs(state.mainFinalTask.processing_duration_ms)}）
          </div>
          <div class="text-sm muted-text mt-8">请选择补录遗漏项，或跳过补录直接生成协作会议纪要。</div>
        </div>
        <div class="toolbar-group">
          <button type="button" class="btn btn-amber btn-lg" data-go-step="3">进入补录阶段（补齐遗漏项）</button>
          <button type="button" class="btn btn-primary btn-lg" data-action="skip-supplement" ${roDis}>跳过补录，直接生成协作会议纪要</button>
        </div>
      </div>
    `;
  }

  function renderCoverageRuleCard(rule) {
    const isCovered = rule.status === 'covered';
    const isSupp = isCovered && rule.covered_by === 'supplement';
    const cardCls = isSupp ? 'status-supplement' : isCovered ? 'status-covered' : 'status-uncovered';
    const statusBadge = isSupp
      ? '<span class="badge badge-warning">补录覆盖</span>'
      : isCovered
        ? '<span class="badge badge-success">主会覆盖</span>'
        : '<span class="badge badge-danger">遗漏</span>';
    const expanded = state.expandedRuleIds.has(rule.rule_id);
    const points = Array.isArray(rule.point_results) ? rule.point_results : [];
    const evidences = Array.isArray(rule.evidence) ? rule.evidence : [];

    return `
      <div class="rule-card ${cardCls}">
        <button type="button" class="rule-card-summary" data-toggle-rule="${escapeHtml(rule.rule_id)}">
          <div class="rule-card-title-wrap">
            ${statusBadge}
            <span class="rule-name">${escapeHtml(rule.rule_name)}</span>
            <span class="mono text-xs muted-text">${escapeHtml(rule.rule_id)}</span>
            <span class="badge badge-muted">风险:${escapeHtml(rule.risk_level || '—')}</span>
            <span class="badge badge-muted">模式:${escapeHtml(rule.coverage_mode || 'any')}</span>
          </div>
          <div class="toolbar-group">
            <span class="text-xs muted-text">要点 ${points.filter((pt) => pt.status === 'covered').length}/${points.length} · 引文 ${evidences.length}</span>
            <span class="muted-text">${expanded ? '▾' : '▸'}</span>
          </div>
        </button>
        ${expanded
          ? `
            <div class="rule-card-body">
              ${rule.explanation ? `<div class="rule-explanation"><strong>判定说明：</strong>${escapeHtml(rule.explanation)}</div>` : ''}
              ${points.length
                ? `
                  <div class="text-xs" style="font-weight:700;color:var(--navy);margin-top:8px;">识别要点核查 (${points.length})</div>
                  <div class="point-list">
                    ${points
                      .map((pt) => {
                        const ok = pt.status === 'covered';
                        const segs = Array.isArray(pt.evidence_segment_ids) ? pt.evidence_segment_ids : [];
                        return `
                          <div class="point-item ${ok ? 'covered' : 'uncovered'}">
                            <div>
                              <span class="badge ${ok ? 'badge-success' : 'badge-danger'}">${ok ? '已覆盖' : '未覆盖'}</span>
                              <strong style="margin-left:6px;">${escapeHtml(pt.point_name)}</strong>
                              ${pt.point_description ? `<div class="text-xs muted-text mt-8">${escapeHtml(pt.point_description)}</div>` : ''}
                            </div>
                            ${segs.length ? `<div class="mono text-xs muted-text">${segs.map((id) => escapeHtml(id)).join(', ')}</div>` : ''}
                          </div>
                        `;
                      })
                      .join('')}
                  </div>
                `
                : ''}
              ${evidences.length
                ? `
                  <div class="text-xs" style="font-weight:700;color:var(--navy);margin-top:12px;">原文引文证据 (${evidences.length})</div>
                  <div class="evidence-list">
                    ${evidences
                      .map((ev) => {
                        const tStart = formatAudioMs(ev.audio_start_ms);
                        const tEnd = formatAudioMs(ev.audio_end_ms);
                        const timeLabel = tStart ? `${tStart}${tEnd ? `-${tEnd}` : ''}` : '';
                        return `
                          <div class="evidence-quote">
                            <div class="evidence-meta">
                              <span class="badge ${ev.phase === 'supplement' ? 'badge-warning' : 'badge-primary'}">${ev.phase === 'supplement' ? '补录' : '主会'}</span>
                              <span class="badge badge-muted mono">seq #${escapeHtml(ev.seq)}</span>
                              <span class="mono">${escapeHtml(ev.segment_id)}</span>
                              ${timeLabel ? `<span class="badge badge-navy mono">${escapeHtml(timeLabel)}</span>` : ''}
                            </div>
                            <div>“${escapeHtml(ev.quote)}”</div>
                          </div>
                        `;
                      })
                      .join('')}
                  </div>
                `
                : '<div class="text-xs muted-text mt-8">暂无原文引文证据。</div>'}
            </div>
          `
          : ''}
      </div>
    `;
  }

  function renderStep3Supplement() {
    const ro = state.historyMode;
    const roDis = ro ? `disabled title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    const roRead = ro ? `readonly title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    const cov = state.mainFinalTask?.result || state.latestCoverage;
    const omittedRules = cov && Array.isArray(cov.rules) ? cov.rules.filter((r) => r.status !== 'covered') : [];

    return `
      <div class="grid-2">
        <div class="card card-pad">
          <h3 class="card-title">待补录遗漏规则清单 (${omittedRules.length})</h3>
          <p class="card-subtitle">以下规则在主会阶段尚未覆盖，补录转写覆盖后会自动触发补录末检与自动纪要。</p>
          ${omittedRules.length
            ? `
              <div class="point-list mt-12">
                ${omittedRules
                  .map(
                    (r) => `
                    <div class="point-item uncovered">
                      <div>
                        <span class="badge badge-danger">${escapeHtml(r.risk_level || '遗漏')}</span>
                        <strong style="margin-left:6px;">${escapeHtml(r.rule_name)}</strong>
                        <span class="mono text-xs muted-text" style="margin-left:6px;">${escapeHtml(r.rule_id)}</span>
                        ${Array.isArray(r.missing_points) && r.missing_points.length
                          ? `<div class="text-xs muted-text mt-8">缺失要点：${r.missing_points.map((m) => escapeHtml(m)).join('、')}</div>`
                          : ''}
                      </div>
                      <span class="badge badge-navy">${escapeHtml(r.sop_stage)}</span>
                    </div>
                  `
                  )
                  .join('')}
              </div>
            `
            : '<div class="alert alert-success mt-12">当前无遗漏规则，可直接跳过补录并查看纪要。</div>'}
          <div class="mt-16">
            <button type="button" class="btn btn-secondary" data-action="skip-supplement" ${roDis}>跳过补录，直接生成协作会议纪要</button>
          </div>
        </div>

        <div class="card card-pad">
          <div class="toolbar">
            <div>
              <h3 class="card-title">补录转写文本</h3>
              <p class="card-subtitle">上传或粘贴补录内容后点击解析，默认每波 5 段 / 15 秒，也可一键推完补录。</p>
            </div>
            <button type="button" class="btn btn-secondary btn-sm" data-parse-phase="supplement" ${roDis}>解析补录</button>
          </div>

          <div class="dropzone mt-12" data-dropzone="supplement">
            <input type="file" class="hidden" data-file-input="supplement" accept=".txt,.json" ${roDis} />
            <div class="dropzone-title">${ro ? '历史回放只读模式：补录转写已冻结' : '拖拽补录转写文件到此处，或点击选择'}</div>
            <div class="dropzone-hint">支持 .txt / .json</div>
          </div>

          <textarea class="textarea mt-12" data-transcript-input="supplement" rows="4" placeholder="粘贴补录转写文本..." ${roRead}>${escapeHtml(state.supplement.rawText)}</textarea>
          <div class="mt-8">
            <span class="badge ${state.supplement.segments.length ? 'badge-success' : 'badge-muted'}">已解析补录 ${state.supplement.segments.length} 段</span>
          </div>
        </div>
      </div>

      <div class="mt-16">${renderReplayController('supplement')}</div>
      ${renderActiveTasksStrip()}
      ${renderSopCoverageDashboard()}
    `;
  }

  function renderStep4Minutes() {
    const roDis = state.historyMode ? `disabled title="${escapeHtml(READ_ONLY_HINT)}"` : '';
    if (!state.minutesResult) {
      const running = Array.from(state.tasks.values()).find((t) => t.kind === 'minutes_generate');
      return `
        <div class="card card-pad" style="text-align:center;padding:42px 20px;">
          ${running && !TERMINAL_TASK_STATUSES.has(running.status)
            ? `
              <div style="display:inline-flex;align-items:center;gap:10px;font-size:16px;font-weight:700;color:var(--navy);">
                <span class="spinner" style="width:20px;height:20px;border-width:2.5px;"></span>
                正在生成协作会议纪要并执行全文 SOP 复核...
              </div>
              <p class="muted-text mt-12">任务 ID：<span class="mono">${escapeHtml(running.task_id)}</span> · 状态：<span class="badge badge-primary">${escapeHtml(running.status)}</span></p>
              <p class="text-xs muted-text">纪要生成通常需 30~120 秒，完成后将自动渲染完整版式。</p>
            `
            : running?.status === 'failed'
              ? `
                <div class="alert alert-danger" style="justify-content:center;">纪要生成失败：${escapeHtml(running.error_code || 'UNKNOWN_ERROR')}</div>
                <div class="mt-16">
                  <button type="button" class="btn btn-primary" data-action="skip-supplement" ${roDis}>重新触发纪要生成</button>
                </div>
              `
              : `
                <div style="font-size:15px;font-weight:700;color:var(--navy);">协作会议纪要尚未生成</div>
                <p class="muted-text mt-8">请先完成主会末检后点击「跳过补录，直接生成协作会议纪要」，或完成补录末检自动生成。</p>
                <div class="mt-12"><button type="button" class="btn btn-primary" data-go-step="2">返回主会审查页</button></div>
              `}
        </div>
      `;
    }

    const res = state.minutesResult;
    const doc = res.minutes || {};
    const info = doc.meeting_info || {};
    const finalCov = res.final_sop_coverage;
    const stats = computeSopStats(finalCov);
    const ruleNameMap = new Map((finalCov?.rules || []).map((r) => [r.rule_id, r.rule_name]));
    const finalOmittedIds = stats.omittedIds || [];
    const sections = Array.isArray(doc.sections) ? doc.sections : [];
    const suppSections = Array.isArray(doc.supplement_sections) ? doc.supplement_sections : [];

    return `
      <div class="minutes-banner">
        <div class="toolbar">
          <div>
            <h2>${escapeHtml(doc.title || `${info.flight_no || ''} 航前协作会议纪要`)}</h2>
            <div class="minutes-meta-grid">
              <span>航班：<strong>${escapeHtml(info.flight_no || '—')}</strong></span>
              <span>日期：<strong>${escapeHtml(info.flight_date || '—')}</strong></span>
              ${info.departure || info.arrival ? `<span>航线：<strong>${escapeHtml(info.departure || '—')} → ${escapeHtml(info.arrival || '—')}</strong></span>` : ''}
              ${info.aircraft_type ? `<span>机型：<strong>${escapeHtml(info.aircraft_type)}</strong></span>` : ''}
              ${info.crew_leader_name ? `<span>乘务长：<strong>${escapeHtml(info.crew_leader_name)}</strong></span>` : ''}
              <span>补录：<strong>${info.supplement_used ? '已启用补录' : '未补录'}</strong></span>
              <span>生成时间：<strong>${escapeHtml(formatDateTime(doc.generated_at))}</strong></span>
              ${state.minutesTask?.processing_duration_ms !== null && state.minutesTask?.processing_duration_ms !== undefined
                ? `<span>纪要耗时：<strong>${escapeHtml(formatDurationMs(state.minutesTask.processing_duration_ms))}</strong></span>`
                : ''}
            </div>
          </div>
          <div class="toolbar-group">
            ${!state.historyMode
              ? '<button type="button" class="topbar-pill" data-action="archive-live-session">收藏到历史归档</button>'
              : ''}
            <button type="button" class="topbar-pill" data-go-step="2">查看最终 SOP 规则明细</button>
            ${state.historyMode
              ? '<button type="button" class="topbar-pill" data-action="exit-history">退出历史 / 开始新测试</button>'
              : '<button type="button" class="topbar-pill" data-action="reset">开始新测试</button>'}
          </div>
        </div>
      </div>

      <!-- Final SOP Coverage Strip -->
      <div class="kpi-strip mt-16">
        <div class="kpi-card kpi-primary">
          <span class="kpi-label">全文复核最终覆盖率</span>
          <span class="kpi-value">${stats.ratePercent}%</span>
          <div class="coverage-bar-track"><div class="coverage-bar-fill" style="width:${stats.ratePercent}%;"></div></div>
        </div>
        <div class="kpi-card kpi-emerald">
          <span class="kpi-label">最终已覆盖规则</span>
          <span class="kpi-value">${stats.coveredCount} / ${stats.totalCount}</span>
          <span class="kpi-sub">主会 + 补录整场复核结果</span>
        </div>
        <div class="kpi-card kpi-crimson">
          <span class="kpi-label">最终仍遗漏规则</span>
          <span class="kpi-value" style="color:${finalOmittedIds.length ? 'var(--crimson-dark)' : 'var(--emerald-dark)'};">${finalOmittedIds.length}</span>
          <span class="kpi-sub">主会初检遗漏：${(res.main_omitted_rule_ids || []).length} 项</span>
        </div>
        <div class="kpi-card">
          <span class="kpi-label">纪要章节统计</span>
          <span class="kpi-value kpi-value-sm">主会 ${sections.length} 组 · 补录 ${suppSections.length} 组</span>
          <span class="kpi-sub">结构化正文 / 抽查问答 / 风险案例</span>
        </div>
      </div>

      ${finalOmittedIds.length > 0
        ? `
          <div class="alert alert-danger mt-16" style="flex-direction:column;gap:6px;">
            <div style="font-weight:700;">⚠ 最终遗漏 SOP 规则警示（共 ${finalOmittedIds.length} 项未在会议中覆盖）</div>
            <div style="display:flex;flex-wrap:wrap;gap:6px;">
              ${finalOmittedIds
                .map((id) => `<span class="badge badge-danger">${escapeHtml(ruleNameMap.get(id) || id)} (${escapeHtml(id)})</span>`)
                .join('')}
            </div>
          </div>
        `
        : '<div class="alert alert-success mt-16">✓ 本场航前协作会议已完整覆盖全部冻结 SOP 规则，无遗漏项。</div>'}

      <!-- Main Minutes Sections -->
      <div class="minutes-section">
        <div class="minutes-section-title">
          <span class="badge badge-primary">主会纪要</span>
          <span>航前协作主会结构化记录</span>
        </div>
        ${sections.length
          ? sections.map((sec) => renderMinutesSection(sec, 'main')).join('')
          : '<div class="card card-pad muted-text">主会纪要暂无章节内容。</div>'}
      </div>

      <!-- Supplement Minutes Sections -->
      ${suppSections.length
        ? `
          <div class="minutes-section">
            <div class="minutes-section-title">
              <span class="badge badge-warning">补录补充</span>
              <span>遗漏项补录结构化记录</span>
            </div>
            ${suppSections.map((sec) => renderMinutesSection(sec, 'supplement')).join('')}
          </div>
        `
        : ''}
    `;
  }

  function renderMinutesSection(sec, phase) {
    const topics = Array.isArray(sec.topics) ? sec.topics : [];
    return `
      <div class="mb-12">
        <div class="sop-stage-head">
          <span>${escapeHtml(sec.sop_stage || '未分组阶段')}</span>
          <span class="text-xs muted-text">${topics.length} 个议题</span>
        </div>
        ${topics
          .map(
            (topic) => `
            <div class="minutes-topic-card phase-${phase}">
              <div class="minutes-topic-head">
                <div class="minutes-topic-name">${escapeHtml(topic.topic)}</div>
                <div class="toolbar-group">
                  <span class="badge ${phase === 'supplement' ? 'badge-warning' : 'badge-primary'}">${phase === 'supplement' ? '补录' : '主会'}</span>
                  ${topic.rule_id ? `<span class="mono text-xs muted-text">${escapeHtml(topic.rule_id)}</span>` : ''}
                </div>
              </div>
              ${(topic.blocks || []).map((block) => renderMinutesBlock(block)).join('')}
            </div>
          `
          )
          .join('')}
      </div>
    `;
  }

  function renderInspectorShell() {
    const sopTraces = api.getTraces('sop');
    return `
      <div class="card inspector-card">
        <div class="card-header" style="cursor:pointer;" data-action="toggle-inspector">
          <div>
            <h3 class="card-title">
              API 调用流水 &amp; 原始 JSON 检视器
              <span class="badge badge-muted">${sopTraces.length} 条记录</span>
            </h3>
            <p class="card-subtitle">默认折叠保持界面清爽；点击展开可逐条核对 Request / Response 原始报文与已接收回调。</p>
          </div>
          <span class="btn btn-secondary btn-sm">${state.inspectorOpen ? '收起检视器' : '展开检视器'}</span>
        </div>
        <div id="sop-inspector-body" class="${state.inspectorOpen ? '' : 'hidden'}"></div>
      </div>
    `;
  }

  function renderInspector() {
    const body = root.querySelector('#sop-inspector-body');
    if (!body || !state.inspectorOpen) return;
    const sopTraces = api.getTraces('sop');
    const selectedTrace = sopTraces.find((t) => t.id === state.selectedTraceId) || sopTraces[0] || null;
    const selectedCb = state.callbacks.find((c) => c.id === state.selectedCallbackId) || state.callbacks[0] || null;

    body.innerHTML = `
      <div class="card-pad">
        <div class="toolbar mb-12">
          <div class="segmented-control">
            <button type="button" class="seg-opt ${state.inspectorTab === 'api' ? 'active' : ''}" data-inspector-tab="api">API 调用记录 (${sopTraces.length})</button>
            <button type="button" class="seg-opt ${state.inspectorTab === 'callbacks' ? 'active' : ''}" data-inspector-tab="callbacks">已接收回调 (${state.callbacks.length})</button>
          </div>
          <div class="toolbar-group">
            ${state.inspectorTab === 'callbacks'
              ? '<button type="button" class="btn btn-secondary btn-sm" data-action="refresh-callbacks">刷新回调</button>'
              : '<button type="button" class="btn btn-ghost btn-sm" data-action="clear-sop-traces">清空记录</button>'}
          </div>
        </div>

        ${state.inspectorTab === 'api'
          ? `
            <div class="table-wrap" style="max-height:220px;overflow-y:auto;">
              <table class="data-table">
                <thead>
                  <tr><th>时间</th><th>方法</th><th>路径</th><th>状态</th><th class="num">接口耗时</th><th class="num">算法耗时</th></tr>
                </thead>
                <tbody>
                  ${sopTraces.length
                    ? sopTraces
                        .map(
                          (t) => `
                          <tr class="clickable ${selectedTrace?.id === t.id ? 'selected' : ''}" data-select-trace="${t.id}" style="${selectedTrace?.id === t.id ? 'background:var(--primary-soft);' : ''}">
                            <td class="mono text-xs">${escapeHtml(formatTimestamp(t.timestamp))}</td>
                            <td><span class="badge badge-navy">${escapeHtml(t.method)}</span></td>
                            <td class="mono text-xs">${escapeHtml(t.path)}</td>
                            <td><span class="badge ${t.status >= 200 && t.status < 300 ? 'badge-success' : 'badge-danger'}">${escapeHtml(t.status || 'ERR')}</span></td>
                            <td class="num mono text-xs">${escapeHtml(formatDurationMs(t.latency_ms))}</td>
                            <td class="num mono text-xs">${escapeHtml(formatDurationMs(t.processing_duration_ms))}</td>
                          </tr>
                        `
                        )
                        .join('')
                    : '<tr><td colspan="6" class="empty-cell">暂无 SOP 接口调用记录</td></tr>'}
                </tbody>
              </table>
            </div>
            ${selectedTrace
              ? `
                <div class="grid-2 mt-12">
                  <div>
                    <div class="toolbar mb-8">
                      <span class="text-xs" style="font-weight:700;color:var(--navy);">Request Body</span>
                      <button type="button" class="btn btn-ghost btn-sm" data-copy-json="req">复制 JSON</button>
                    </div>
                    <pre class="json-viewer">${escapeHtml(safeJsonStringify(selectedTrace.request_body))}</pre>
                  </div>
                  <div>
                    <div class="toolbar mb-8">
                      <span class="text-xs" style="font-weight:700;color:var(--navy);">Response Body</span>
                      <button type="button" class="btn btn-ghost btn-sm" data-copy-json="resp">复制 JSON</button>
                    </div>
                    <pre class="json-viewer">${escapeHtml(safeJsonStringify(selectedTrace.response_body))}</pre>
                  </div>
                </div>
              `
              : ''}
          `
          : `
            <div class="table-wrap" style="max-height:220px;overflow-y:auto;">
              <table class="data-table">
                <thead><tr><th>接收时间</th><th>类型</th><th>事件 / 任务</th></tr></thead>
                <tbody>
                  ${state.callbacks.length
                    ? state.callbacks
                        .map(
                          (c) => `
                          <tr class="clickable" data-select-cb="${escapeHtml(c.id)}" style="${selectedCb?.id === c.id ? 'background:var(--primary-soft);' : ''}">
                            <td class="mono text-xs">${escapeHtml(formatDateTime(c.received_at))}</td>
                            <td><span class="badge badge-primary">${escapeHtml(c.kind || 'sop')}</span></td>
                            <td class="mono text-xs">${escapeHtml(c.payload?.event_type || c.payload?.task?.kind || c.id)}</td>
                          </tr>
                        `
                        )
                        .join('')
                    : '<tr><td colspan="3" class="empty-cell">暂未收到 SOP 回调记录</td></tr>'}
                </tbody>
              </table>
            </div>
            ${selectedCb ? `<pre class="json-viewer mt-12">${escapeHtml(safeJsonStringify(selectedCb.payload))}</pre>` : ''}
          `}
      </div>
    `;
  }

  function render() {
    let bodyHtml = '';
    if (state.step === 1) {
      bodyHtml = renderStep1();
    } else if (state.step === 2) {
      bodyHtml = `
        ${renderReplayController('main')}
        ${renderActiveTasksStrip()}
        ${renderSopCoverageDashboard()}
      `;
    } else if (state.step === 3) {
      bodyHtml = renderStep3Supplement();
    } else {
      bodyHtml = renderStep4Minutes();
    }

    root.innerHTML = `
      ${renderHistoryBanner()}
      ${renderWizardBar()}
      ${bodyHtml}
      ${renderInspectorShell()}
    `;
    renderInspector();
  }

  // ==================== Event Delegation ====================

  root.addEventListener('click', async (e) => {
    const target = e.target.closest('button, [data-dropzone], [data-action], [data-select-trace], [data-select-cb]');
    if (!target) return;

    if (target.dataset.goStep) {
      const nextStep = Number(target.dataset.goStep);
      if (nextStep === 1 || state.meetingStarted || state.historyMode) {
        state.step = nextStep;
        render();
      }
      return;
    }

    if (target.dataset.presetId) {
      applyPreset(target.dataset.presetId);
      return;
    }

    if (target.dataset.parsePhase) {
      await handleParseText(target.dataset.parsePhase);
      return;
    }

    if (target.dataset.dropzone && !e.target.matches('input[type="file"]')) {
      if (guardReadOnly()) return;
      const input = root.querySelector(`[data-file-input="${target.dataset.dropzone}"]`);
      input?.click();
      return;
    }

    if (target.dataset.toggleRule) {
      const rid = target.dataset.toggleRule;
      if (state.expandedRuleIds.has(rid)) state.expandedRuleIds.delete(rid);
      else state.expandedRuleIds.add(rid);
      render();
      return;
    }

    if (target.dataset.covStage) {
      state.coverageStage = target.dataset.covStage;
      render();
      return;
    }

    if (target.dataset.covFilter) {
      state.coverageFilter = target.dataset.covFilter;
      render();
      return;
    }

    if (target.dataset.replayAction) {
      if (guardReadOnly()) return;
      const [phaseKey, act] = target.dataset.replayAction.split(':');
      const p = state[phaseKey];
      if (act === 'toggle-pause') {
        if (!p.running) {
          p.running = true;
          p.paused = false;
          p.countdownSec = Math.max(1, Number(p.intervalSec) || 60);
          startCountdownLoop();
          await dispatchNextWave(phaseKey, false);
        } else {
          p.paused = !p.paused;
          if (!p.paused) {
            if (p.countdownSec <= 0) p.countdownSec = Math.max(1, Number(p.intervalSec) || 60);
            startCountdownLoop();
          }
          render();
        }
      } else if (act === 'next-wave') {
        await dispatchNextWave(phaseKey, false);
      } else if (act === 'push-all') {
        await dispatchNextWave(phaseKey, true);
      }
      return;
    }

    if (target.dataset.inspectorTab) {
      state.inspectorTab = target.dataset.inspectorTab;
      if (state.inspectorTab === 'callbacks') await refreshCallbacks();
      renderInspector();
      return;
    }

    if (target.dataset.selectTrace) {
      state.selectedTraceId = Number(target.dataset.selectTrace);
      renderInspector();
      return;
    }

    if (target.dataset.selectCb) {
      state.selectedCallbackId = target.dataset.selectCb;
      renderInspector();
      return;
    }

    if (target.dataset.copyJson) {
      const sopTraces = api.getTraces('sop');
      const sel = sopTraces.find((t) => t.id === state.selectedTraceId) || sopTraces[0];
      if (sel) {
        const text = safeJsonStringify(target.dataset.copyJson === 'req' ? sel.request_body : sel.response_body);
        try {
          await navigator.clipboard.writeText(text);
          showToast('JSON 已复制到剪贴板', 'success');
        } catch {
          showToast('当前环境不支持自动剪贴板，请手动选中复制', 'warning');
        }
      }
      return;
    }

    switch (target.dataset.action) {
      case 'regen-meeting-id':
        if (guardReadOnly()) break;
        state.meetingId = generateId('mtg');
        render();
        break;
      case 'rules-all-on':
        if (guardReadOnly()) break;
        state.rules.forEach((r) => { r.enabled = true; });
        render();
        break;
      case 'rules-all-off':
        if (guardReadOnly()) break;
        state.rules.forEach((r) => { r.enabled = false; });
        render();
        break;
      case 'toggle-rules-editor':
        state.rulesExpanded = !state.rulesExpanded;
        render();
        break;
      case 'start-and-replay':
        await handleStartMeeting(true);
        break;
      case 'start-only':
        await handleStartMeeting(false);
        break;
      case 'skip-supplement':
        await handleSkipSupplementGenerateMinutes();
        break;
      case 'reset':
        resetSession();
        break;
      case 'exit-history':
        exitHistoricalRecord();
        break;
      case 'export-current-history':
        downloadSnapshotJson(
          getCurrentSnapshot(),
          state.meetingId || state.historyRecord?.record_id
        );
        showToast('快照 JSON 已开始下载', 'success');
        break;
      case 'archive-current-history': {
        if (!state.historyMode || state.historyRecord?.source !== 'db') break;
        const body = await archiveSnapshotToHistory(
          {
            from_db_meeting_id: state.meetingId,
            title: state.historyRecord.title || undefined,
            notes: state.historyRecord.notes || undefined,
            pinned: Boolean(state.historyRecord.pinned),
          },
          target,
          '已归档收藏为本地快照'
        );
        if (body) {
          markHistoryArchived(body);
        }
        break;
      }
      case 'archive-live-session': {
        if (state.historyMode) break;
        const snapshot = getCurrentSnapshot();
        await archiveSnapshotToHistory(
          {
            snapshot,
            title: snapshot.title,
            pinned: false,
          },
          target,
          '已收藏到历史归档'
        );
        break;
      }
      case 'expand-all-rules': {
        const { cov } = getDisplayedCoverageContext();
        (cov?.rules || []).forEach((r) => state.expandedRuleIds.add(r.rule_id));
        render();
        break;
      }
      case 'collapse-all-rules':
        state.expandedRuleIds.clear();
        render();
        break;
      case 'toggle-inspector':
        state.inspectorOpen = !state.inspectorOpen;
        if (state.inspectorOpen && state.inspectorTab === 'callbacks') {
          await refreshCallbacks();
        }
        render();
        break;
      case 'refresh-callbacks':
        await refreshCallbacks();
        break;
      case 'clear-sop-traces':
        api.clearTraces('sop');
        state.selectedTraceId = null;
        renderInspector();
        break;
      default:
        break;
    }
  });

  root.addEventListener('input', (e) => {
    const el = e.target;
    if (el.dataset.metaField) {
      if (state.historyMode) return;
      if (el.dataset.metaField === 'meetingId') state.meetingId = el.value;
      else state.meetingInfo[el.dataset.metaField] = el.value;
      return;
    }
    if (el.dataset.transcriptInput) {
      if (state.historyMode) return;
      state[el.dataset.transcriptInput].rawText = el.value;
      return;
    }
    if (el.dataset.phaseParam) {
      if (state.historyMode) return;
      const [phaseKey, param] = el.dataset.phaseParam.split(':');
      const val = Number.parseInt(el.value, 10);
      if (Number.isFinite(val) && val > 0) {
        state[phaseKey][param] = val;
      }
      return;
    }
    if (el.hasAttribute('data-cov-search')) {
      state.coverageSearch = el.value;
      const groupsEl = root.querySelector('#sop-coverage-groups');
      if (groupsEl) {
        const { activeStageInfo, cov } = getDisplayedCoverageContext();
        const stats = activeStageInfo ? activeStageInfo.stats : computeSopStats(cov);
        groupsEl.innerHTML = renderCoverageGroupsHtml(cov, stats);
      } else {
        render();
      }
    }
  });

  root.addEventListener('change', async (e) => {
    const el = e.target;
    if (el.dataset.ruleToggle !== undefined) {
      if (state.historyMode) return;
      const idx = Number(el.dataset.ruleToggle);
      if (state.rules[idx]) {
        state.rules[idx].enabled = el.checked;
        render();
      }
      return;
    }
    if (el.dataset.fileInput && el.files?.[0]) {
      if (guardReadOnly()) {
        el.value = '';
        return;
      }
      await handleParseFile(el.dataset.fileInput, el.files[0]);
      el.value = '';
    }
  });

  // Drag & drop support for transcript dropzones
  root.addEventListener('dragover', (e) => {
    if (state.historyMode) return;
    const dz = e.target.closest('[data-dropzone]');
    if (!dz) return;
    e.preventDefault();
    dz.classList.add('dragover');
  });

  root.addEventListener('dragleave', (e) => {
    const dz = e.target.closest('[data-dropzone]');
    if (!dz) return;
    dz.classList.remove('dragover');
  });

  root.addEventListener('drop', async (e) => {
    if (state.historyMode) return;
    const dz = e.target.closest('[data-dropzone]');
    if (!dz) return;
    e.preventDefault();
    dz.classList.remove('dragover');
    const file = e.dataTransfer?.files?.[0];
    if (file) {
      await handleParseFile(dz.dataset.dropzone, file);
    }
  });

  api.onTraceChange(() => {
    if (state.inspectorOpen && state.inspectorTab === 'api') {
      renderInspector();
    }
  });

  render();
  return {
    loadInitialData,
    loadHistoricalRecord,
    exitHistoricalRecord,
    getCurrentSnapshot,
    markHistoryArchived,
  };
}
