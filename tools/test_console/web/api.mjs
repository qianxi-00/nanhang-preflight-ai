// Unified BFF API client, environment config manager, and API trace log store.
import { parseSseChunk } from './utils.mjs';

const ENV_STORAGE_KEY = 'nanhang_console_env_v1';
const MAX_TRACE_ENTRIES = 200;

export const DEFAULT_ENV = {
  mode: 'same', // 'same' | 'custom'
  targetUrl: '',
  sopToken: '',
  qaToken: '',
  riskToken: '',
  verifyTls: true,
  asrBaseUrl: '',
};

let envConfig = loadEnvConfig();
let traceSeq = 0;
const traces = [];
const traceListeners = new Set();
const authListeners = new Set();

export function loadEnvConfig() {
  try {
    const raw = globalThis.localStorage?.getItem(ENV_STORAGE_KEY);
    if (!raw) return { ...DEFAULT_ENV };
    const parsed = JSON.parse(raw);
    return {
      mode: parsed.mode === 'custom' ? 'custom' : 'same',
      targetUrl: String(parsed.targetUrl || '').trim(),
      // Tokens are kept strictly in memory and never restored from localStorage.
      sopToken: '',
      qaToken: '',
      riskToken: '',
      verifyTls: parsed.verifyTls !== false,
      asrBaseUrl: String(parsed.asrBaseUrl || '').trim().replace(/\/+$/, ''),
    };
  } catch {
    return { ...DEFAULT_ENV };
  }
}

export function getEnvConfig() {
  return { ...envConfig };
}

export function clearTargetTokens() {
  envConfig = {
    ...envConfig,
    sopToken: '',
    qaToken: '',
    riskToken: '',
  };
  return getEnvConfig();
}

export function saveEnvConfig(next) {
  envConfig = {
    mode: next.mode === 'custom' ? 'custom' : 'same',
    targetUrl: String(next.targetUrl || '').trim().replace(/\/+$/, ''),
    sopToken: String(next.sopToken || '').trim(),
    qaToken: String(next.qaToken || '').trim(),
    riskToken: String(next.riskToken || '').trim(),
    verifyTls: next.verifyTls !== false,
    asrBaseUrl: String(next.asrBaseUrl || '').trim().replace(/\/+$/, ''),
  };
  try {
    const persisted = {
      mode: envConfig.mode,
      targetUrl: envConfig.targetUrl,
      verifyTls: envConfig.verifyTls,
      asrBaseUrl: envConfig.asrBaseUrl,
    };
    globalThis.localStorage?.setItem(ENV_STORAGE_KEY, JSON.stringify(persisted));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
  return getEnvConfig();
}

export function buildTargetHeaders(overrideEnv = null) {
  const cfg = overrideEnv || envConfig;
  const headers = {};
  if (cfg.mode === 'custom' && cfg.targetUrl) {
    headers['X-Target-Url'] = cfg.targetUrl;
    headers['X-Target-Verify-Tls'] = cfg.verifyTls ? 'true' : 'false';
    if (cfg.sopToken) headers['X-Target-Sop-Token'] = cfg.sopToken;
    if (cfg.qaToken) headers['X-Target-Qa-Token'] = cfg.qaToken;
    if (cfg.riskToken) headers['X-Target-Risk-Token'] = cfg.riskToken;
  }
  const asrUrl = String(cfg.asrBaseUrl || '').trim().replace(/\/+$/, '');
  if (asrUrl) {
    headers['X-Target-Asr-Url'] = asrUrl;
  }
  return headers;
}

export function onTraceChange(listener) {
  traceListeners.add(listener);
  return () => traceListeners.delete(listener);
}

export function onAuthRequired(listener) {
  authListeners.add(listener);
  return () => authListeners.delete(listener);
}

export function getTraces(moduleFilter = '') {
  if (!moduleFilter) return traces.slice();
  return traces.filter((t) => t.module === moduleFilter);
}

export function clearTraces(moduleFilter = '') {
  if (!moduleFilter) {
    traces.length = 0;
  } else {
    for (let i = traces.length - 1; i >= 0; i -= 1) {
      if (traces[i].module === moduleFilter) traces.splice(i, 1);
    }
  }
  traceListeners.forEach((fn) => fn(traces));
}

function recordTrace(entry) {
  traceSeq += 1;
  const full = {
    id: traceSeq,
    timestamp: new Date().toISOString(),
    ...entry,
  };
  traces.unshift(full);
  if (traces.length > MAX_TRACE_ENTRIES) {
    traces.length = MAX_TRACE_ENTRIES;
  }
  traceListeners.forEach((fn) => fn(traces));
  return full;
}

export function recordExternalTrace(entry) {
  return recordTrace(entry);
}

function notifyAuthRequired() {
  clearTargetTokens();
  authListeners.forEach((fn) => fn());
}

async function requestJson(method, path, options = {}) {
  const {
    body = undefined,
    isFormData = false,
    module = 'system',
    record = true,
    overrideEnv = null,
    signal = undefined,
  } = options;

  const headers = {
    ...buildTargetHeaders(overrideEnv),
  };
  let fetchBody = body;
  if (!isFormData && body !== undefined) {
    headers['Content-Type'] = 'application/json';
    fetchBody = JSON.stringify(body);
  }

  const startedAt = performance.now();
  let httpStatus = 0;
  let data = null;
  let errorMessage = '';

  try {
    const res = await fetch(path, {
      method,
      headers,
      body: fetchBody,
      credentials: 'same-origin',
      signal,
    });
    httpStatus = res.status;
    const text = await res.text();
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = { raw: text };
    }

    if (
      httpStatus === 401 &&
      !path.startsWith('/api/auth/') &&
      (!data?.code || data.code === 'CONSOLE_AUTH_REQUIRED')
    ) {
      notifyAuthRequired();
    }
    if (!res.ok) {
      errorMessage =
        data?.detail ||
        data?.message ||
        data?.error?.message ||
        `HTTP ${httpStatus}`;
    }
  } catch (err) {
    errorMessage = err?.message || String(err);
    data = { error: errorMessage };
  }

  const elapsedMs = Math.round((performance.now() - startedAt) * 10) / 10;

  // Detect wrapped proxy response `{ status_code, latency_ms, request_body, response_body }`
  const isProxyEnvelope =
    data &&
    typeof data === 'object' &&
    'status_code' in data &&
    'response_body' in data;

  const effectiveStatus = isProxyEnvelope ? data.status_code : httpStatus;
  const effectiveLatency = isProxyEnvelope && typeof data.latency_ms === 'number'
    ? data.latency_ms
    : elapsedMs;
  const respBody = isProxyEnvelope ? data.response_body : data;
  const processingDurationMs =
    respBody && typeof respBody === 'object' && typeof respBody.processing_duration_ms === 'number'
      ? respBody.processing_duration_ms
      : null;

  const effectiveError =
    errorMessage ||
    (effectiveStatus >= 400
      ? respBody?.message || respBody?.detail || respBody?.error?.message || `HTTP ${effectiveStatus}`
      : '');

  if (record) {
    recordTrace({
      module,
      method,
      path,
      status: effectiveStatus,
      http_status: httpStatus,
      latency_ms: effectiveLatency,
      processing_duration_ms: processingDurationMs,
      request_body: isProxyEnvelope
        ? data.request_body
        : isFormData
          ? '[multipart/form-data]'
          : body ?? null,
      response_body: respBody,
      error: effectiveError,
    });
  }

  return {
    ok: httpStatus >= 200 && httpStatus < 300 && effectiveStatus >= 200 && effectiveStatus < 300,
    httpStatus,
    statusCode: effectiveStatus,
    latencyMs: effectiveLatency,
    data,
    body: respBody,
    error: effectiveError,
  };
}

// --- Auth & Config ---

export function getConfig() {
  return requestJson('GET', '/api/config', { record: false });
}

export function login(passcode) {
  return requestJson('POST', '/api/auth/login', {
    body: { passcode },
    record: false,
  });
}

export function logout() {
  clearTargetTokens();
  return requestJson('POST', '/api/auth/logout', { record: false });
}

export function checkEnvHealth(overrideEnv = null) {
  return requestJson('POST', '/api/env/health', {
    body: {},
    overrideEnv,
    record: true,
    module: 'system',
  });
}

// --- HiAgent Mock Logs ---

export function getHiAgentLogs({ limit = 50, capability = '', status = '' } = {}) {
  const params = new URLSearchParams();
  params.set('limit', String(limit));
  if (capability) params.set('capability', capability);
  if (status) params.set('status', status);
  return requestJson('GET', `/api/hiagent/logs?${params.toString()}`, {
    record: false,
  });
}

// --- SOP & Minutes ---

export function getDefaultSopRules() {
  return requestJson('GET', '/api/sop/rules/default', { record: false });
}

export function getSopPresets() {
  return requestJson('GET', '/api/sop/presets', { record: false });
}

export function parseTranscriptText(text) {
  return requestJson('POST', '/api/sop/parse-transcript', {
    body: { text },
    module: 'sop',
    record: true,
  });
}

export function parseTranscriptFile(file) {
  const form = new FormData();
  form.append('file', file);
  return requestJson('POST', '/api/sop/parse-transcript', {
    body: form,
    isFormData: true,
    module: 'sop',
    record: true,
  });
}

export function createSopAsrTask(file, { startSeq, hotwordId, asrBaseUrl } = {}) {
  const form = new FormData();
  form.append('file', file);
  if (startSeq !== undefined && startSeq !== null && startSeq !== '') {
    form.append('start_seq', String(startSeq));
  }
  if (hotwordId) {
    form.append('hotword_id', String(hotwordId));
  }
  const overrideEnv = asrBaseUrl !== undefined ? { ...getEnvConfig(), asrBaseUrl } : null;
  return requestJson('POST', '/api/sop/asr/tasks', {
    body: form,
    isFormData: true,
    overrideEnv,
    module: 'sop',
    record: true,
  });
}

export function getSopAsrTask(taskId, { startSeq, record = false, asrBaseUrl } = {}) {
  const params = new URLSearchParams();
  if (startSeq !== undefined && startSeq !== null && startSeq !== '') {
    params.set('start_seq', String(startSeq));
  }
  const qs = params.toString();
  const overrideEnv = asrBaseUrl !== undefined ? { ...getEnvConfig(), asrBaseUrl } : null;
  return requestJson('GET', `/api/sop/asr/tasks/${encodeURIComponent(taskId)}${qs ? `?${qs}` : ''}`, {
    overrideEnv,
    module: 'sop',
    record,
  });
}

export function cancelSopAsrTask(taskId, { asrBaseUrl } = {}) {
  const overrideEnv = asrBaseUrl !== undefined ? { ...getEnvConfig(), asrBaseUrl } : null;
  return requestJson('POST', `/api/sop/asr/tasks/${encodeURIComponent(taskId)}/cancel`, {
    body: {},
    overrideEnv,
    module: 'sop',
    record: true,
  });
}

export function startMeeting(payload) {
  return requestJson('POST', '/api/sop/meetings/start', {
    body: payload,
    module: 'sop',
    record: true,
  });
}

export function pushTranscriptBatch(payload) {
  return requestJson('POST', '/api/sop/transcripts', {
    body: payload,
    module: 'sop',
    record: true,
  });
}

export function generateMinutes(meetingId, payload = { supplement_used: false }) {
  return requestJson('POST', `/api/sop/meetings/${encodeURIComponent(meetingId)}/minutes/generate`, {
    body: payload,
    module: 'sop',
    record: true,
  });
}

export function getSopTask(taskId, { record = false } = {}) {
  return requestJson('GET', `/api/sop/tasks/${encodeURIComponent(taskId)}`, {
    module: 'sop',
    record,
  });
}

export function getCallbacks(kind = 'sop') {
  return requestJson('GET', `/api/callbacks?kind=${encodeURIComponent(kind)}`, {
    record: false,
  });
}

// --- Lightweight History Counts ---

export function getHistoryCounts({ record = false } = {}) {
  return requestJson('GET', '/api/history/counts', {
    module: 'system',
    record,
  });
}

// --- SOP History & Benchmarks ---

export function listSopHistory(
  { q = '', source = 'all', has_minutes = false, hasMinutes = undefined, limit = 100 } = {},
  { record = true } = {}
) {
  const params = new URLSearchParams();
  params.set('q', String(q ?? '').trim());
  params.set('source', source || 'all');
  const onlyMinutes = hasMinutes !== undefined ? Boolean(hasMinutes) : Boolean(has_minutes);
  params.set('has_minutes', onlyMinutes ? 'true' : 'false');
  params.set('limit', String(limit ?? 100));
  return requestJson('GET', `/api/sop/history?${params.toString()}`, {
    module: 'sop',
    record,
  });
}

export function getSopHistoryDetail(recordId, { record = true } = {}) {
  return requestJson('GET', `/api/sop/history/${encodeURIComponent(recordId)}`, {
    module: 'sop',
    record,
  });
}

export function archiveSopHistory(payload, { record = true } = {}) {
  return requestJson('POST', '/api/sop/history/archive', {
    body: payload,
    module: 'sop',
    record,
  });
}

export function deleteSopHistory(recordId, { record = true } = {}) {
  return requestJson('DELETE', `/api/sop/history/${encodeURIComponent(recordId)}`, {
    module: 'sop',
    record,
  });
}

// --- QA History ---

export function listQaHistory({ q = '', source = 'all', status = '', limit = 100 } = {}, { record = false } = {}) {
  const params = new URLSearchParams();
  if (q) params.set('q', q);
  if (source) params.set('source', source);
  if (status) params.set('status', status);
  params.set('limit', String(limit ?? 100));
  return requestJson('GET', `/api/qa/history?${params.toString()}`, {
    module: 'qa',
    record,
  });
}

export function getQaHistoryDetail(recordId, { record = true } = {}) {
  return requestJson('GET', `/api/qa/history/${encodeURIComponent(recordId)}`, {
    module: 'qa',
    record,
  });
}

export function archiveQaHistory(payload, { record = true } = {}) {
  return requestJson('POST', '/api/qa/history/archive', {
    body: payload,
    module: 'qa',
    record,
  });
}

export function deleteQaHistory(recordId, { record = true } = {}) {
  return requestJson('DELETE', `/api/qa/history/${encodeURIComponent(recordId)}`, {
    module: 'qa',
    record,
  });
}

// --- Risk History ---

export function listRiskHistory({ q = '', source = 'all', status = '', limit = 100 } = {}, { record = false } = {}) {
  const params = new URLSearchParams();
  if (q) params.set('q', q);
  if (source) params.set('source', source);
  if (status) params.set('status', status);
  params.set('limit', String(limit ?? 100));
  return requestJson('GET', `/api/risk/history?${params.toString()}`, {
    module: 'risk',
    record,
  });
}

export function getRiskHistoryDetail(recordId, { record = true } = {}) {
  return requestJson('GET', `/api/risk/history/${encodeURIComponent(recordId)}`, {
    module: 'risk',
    record,
  });
}

export function archiveRiskHistory(payload, { record = true } = {}) {
  return requestJson('POST', '/api/risk/history/archive', {
    body: payload,
    module: 'risk',
    record,
  });
}

export function deleteRiskHistory(recordId, { record = true } = {}) {
  return requestJson('DELETE', `/api/risk/history/${encodeURIComponent(recordId)}`, {
    module: 'risk',
    record,
  });
}

// --- QA & Knowledge Library ---

export function getQaPresets() {
  return requestJson('GET', '/api/qa/presets', { record: false });
}

export function getQaReadiness() {
  return requestJson('GET', '/api/qa/readiness', { module: 'qa', record: false });
}

export function getQaSuggestions(query) {
  return requestJson('POST', '/api/qa/suggestions', {
    body: { query },
    module: 'qa',
    record: false,
  });
}

export function syncFaqs(items) {
  return requestJson('POST', '/api/qa/sync/faqs', {
    body: { items },
    module: 'qa',
    record: true,
  });
}

export function syncDocuments(items) {
  return requestJson('POST', '/api/qa/sync/documents', {
    body: { items },
    module: 'qa',
    record: true,
  });
}

export function uploadQaDocument(formData) {
  return requestJson('POST', '/api/qa/upload', {
    body: formData,
    isFormData: true,
    module: 'qa',
    record: true,
  });
}

export function getLibraryDocuments() {
  return requestJson('GET', '/api/qa/library/documents', {
    module: 'qa',
    record: false,
  });
}

export function getLibraryChunks({ document_id, version = '', page = 1, page_size = 20, q = '' } = {}) {
  const params = new URLSearchParams();
  if (document_id) params.set('document_id', document_id);
  if (version) params.set('version', version);
  params.set('page', String(page));
  params.set('page_size', String(page_size));
  if (q) params.set('q', q);
  return requestJson('GET', `/api/qa/library/chunks?${params.toString()}`, {
    module: 'qa',
    record: false,
  });
}

export function getLibraryFaqs() {
  return requestJson('GET', '/api/qa/library/faqs', {
    module: 'qa',
    record: false,
  });
}

// --- AI Risk Interpretation ---

export function getRiskPresets() {
  return requestJson('GET', '/api/risk/presets', { record: false });
}

export function interpretRisk(payload, { signal } = {}) {
  return requestJson('POST', '/api/risk/interpret', {
    body: payload,
    module: 'risk',
    record: true,
    signal,
  });
}

/**
 * Streams SSE frames from `POST /api/qa/ask`.
 * Calls `onEvent({ event, data, rawData, elapsedMs })` for each frame.
 */
export async function askQaStream(payload, { onEvent, signal } = {}) {
  const startedAt = performance.now();
  const headers = {
    'Content-Type': 'application/json',
    Accept: 'text/event-stream',
    ...buildTargetHeaders(),
  };

  const res = await fetch('/api/qa/ask', {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
    credentials: 'same-origin',
    signal,
  });

  if (res.status === 401) {
    notifyAuthRequired();
  }

  if (!res.ok) {
    let errBody = null;
    const text = await res.text();
    try {
      errBody = JSON.parse(text);
    } catch {
      errBody = { message: text || `HTTP ${res.status}` };
    }
    const latencyMs = Math.round((performance.now() - startedAt) * 10) / 10;
    recordTrace({
      module: 'qa',
      method: 'POST',
      path: '/api/qa/ask',
      status: res.status,
      http_status: res.status,
      latency_ms: latencyMs,
      processing_duration_ms: null,
      request_body: payload,
      response_body: errBody,
      error: errBody?.message || errBody?.detail || `HTTP ${res.status}`,
    });
    const err = new Error(errBody?.message || errBody?.detail || `问答请求失败 (HTTP ${res.status})`);
    err.status = res.status;
    err.body = errBody;
    throw err;
  }

  const reader = res.body?.getReader();
  if (!reader) {
    throw new Error('浏览器不支持流式响应读取');
  }

  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let donePayload = null;
  const frames = [];

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      const chunk = decoder.decode(value, { stream: true });
      const parsed = parseSseChunk(buffer, chunk);
      buffer = parsed.remainder;
      for (const evt of parsed.events) {
        const elapsedMs = Math.round((performance.now() - startedAt) * 10) / 10;
        const enriched = { ...evt, elapsedMs };
        frames.push(enriched);
        if (evt.event === 'done' && evt.data && typeof evt.data === 'object') {
          donePayload = evt.data;
        }
        onEvent?.(enriched);
      }
    }
    // Flush trailing chunk if stream ended without final double newline
    if (buffer.trim()) {
      const parsed = parseSseChunk(`${buffer}\n\n`, '');
      for (const evt of parsed.events) {
        const elapsedMs = Math.round((performance.now() - startedAt) * 10) / 10;
        const enriched = { ...evt, elapsedMs };
        frames.push(enriched);
        if (evt.event === 'done' && evt.data && typeof evt.data === 'object') {
          donePayload = evt.data;
        }
        onEvent?.(enriched);
      }
    }
  } finally {
    reader.releaseLock();
  }

  const totalLatencyMs = Math.round((performance.now() - startedAt) * 10) / 10;
  recordTrace({
    module: 'qa',
    method: 'POST',
    path: '/api/qa/ask',
    status: res.status,
    http_status: res.status,
    latency_ms: totalLatencyMs,
    processing_duration_ms: totalLatencyMs,
    request_body: payload,
    response_body: donePayload || { frame_count: frames.length },
    error: donePayload?.status === 'failed' ? donePayload?.error?.message || 'failed' : '',
  });

  return { frames, done: donePayload, latencyMs: totalLatencyMs };
}
