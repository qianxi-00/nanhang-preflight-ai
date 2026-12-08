// Pure utility helpers for 航前协作 AI 测试控制台 (zero DOM dependencies, 100% offline).

const HTML_ESCAPE_MAP = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

export function escapeHtml(value) {
  if (value === null || value === undefined) return '';
  return String(value).replace(/[&<>"']/g, (ch) => HTML_ESCAPE_MAP[ch]);
}

export function generateUuidV4() {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (typeof globalThis.crypto?.getRandomValues === 'function') {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function generateId(prefix = 'id') {
  const safePrefix = String(prefix || 'id')
    .replace(/[^A-Za-z0-9._:-]/g, '-')
    .replace(/^[^A-Za-z0-9]+/, '') || 'id';
  const now = new Date();
  const stamp = [
    now.getFullYear(),
    String(now.getMonth() + 1).padStart(2, '0'),
    String(now.getDate()).padStart(2, '0'),
    String(now.getHours()).padStart(2, '0'),
    String(now.getMinutes()).padStart(2, '0'),
    String(now.getSeconds()).padStart(2, '0'),
  ].join('');
  const rand = Math.random().toString(36).slice(2, 8);
  return `${safePrefix}-${stamp}-${rand}`.slice(0, 120);
}

export function nextVersion(currentVersion) {
  const match = /^v([1-9][0-9]{0,8})$/.exec(String(currentVersion || '').trim());
  if (!match) return 'v1';
  const next = Number.parseInt(match[1], 10) + 1;
  return `v${Math.min(next, 999999999)}`;
}

export function formatDurationMs(ms) {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return '—';
  const n = Math.max(0, Number(ms));
  if (n < 1000) return `${Math.round(n)} ms`;
  if (n < 60000) return `${(n / 1000).toFixed(2)} s`;
  const mins = Math.floor(n / 60000);
  const secs = ((n % 60000) / 1000).toFixed(1);
  return `${mins}分${secs}秒`;
}

export function formatAudioMs(ms) {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return '';
  const totalSec = Math.max(0, Math.floor(Number(ms) / 1000));
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  const pad = (v) => String(v).padStart(2, '0');
  return h > 0 ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

export function formatTimestamp(value) {
  if (!value) return '—';
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  const pad = (v) => String(v).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatDateTime(value) {
  if (!value) return '—';
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  const pad = (v) => String(v).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export function safeJsonStringify(value, space = 2) {
  try {
    return JSON.stringify(value, null, space);
  } catch {
    return String(value);
  }
}

export function downloadSnapshotJson(snapshot, filenameHint = '') {
  const baseName = String(filenameHint || snapshot?.meeting_id || snapshot?.record_id || 'sop-snapshot')
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/^-+|-+$/g, '') || 'sop-snapshot';
  const jsonText = safeJsonStringify(snapshot, 2);
  const blob = new Blob([jsonText], { type: 'application/json;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `${baseName}.json`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * Splits a wave of transcript segments into sequential SOP API batches (max 20 segments per batch).
 * Strictly increments `seq` starting from `startSeq`, generates unique `batch_id`s,
 * and sets `is_final: true` ONLY on the very last batch when `isPhaseFinal === true`.
 */
export function splitWaveIntoBatches(segments, options = {}) {
  const {
    meetingId = '',
    phase = 'main',
    startSeq = 1,
    isPhaseFinal = false,
    batchPrefix = `${phase}-batch`,
    startBatchIndex = 1,
    maxBatchSize = 20,
  } = options;

  const limit = Math.max(1, Math.min(20, Number(maxBatchSize) || 20));
  const list = Array.isArray(segments) ? segments : [];

  if (list.length === 0) {
    if (!isPhaseFinal) return [];
    const batchIndex = startBatchIndex;
    return [
      {
        meeting_id: meetingId,
        phase,
        batch_id: `${batchPrefix}-${String(batchIndex).padStart(4, '0')}-final`,
        segments: [],
        is_final: true,
      },
    ];
  }

  const batches = [];
  let cursorSeq = Math.max(1, Number(startSeq) || 1);
  let batchIndex = Math.max(1, Number(startBatchIndex) || 1);

  for (let offset = 0; offset < list.length; offset += limit) {
    const slice = list.slice(offset, offset + limit);
    const isLastBatch = offset + limit >= list.length;
    const normalizedSegments = slice.map((raw) => {
      const seq = cursorSeq;
      cursorSeq += 1;
      const seg = {
        segment_id: `${phase}-${String(seq).padStart(4, '0')}`,
        seq,
        text: String(raw?.text ?? '').trim(),
        speaker_id: String(raw?.speaker_id || raw?.speaker || 'speaker-01').trim() || 'speaker-01',
      };
      if (raw?.audio_start_ms !== undefined && raw?.audio_start_ms !== null && Number.isFinite(Number(raw.audio_start_ms))) {
        seg.audio_start_ms = Math.max(0, Math.round(Number(raw.audio_start_ms)));
      }
      if (raw?.audio_end_ms !== undefined && raw?.audio_end_ms !== null && Number.isFinite(Number(raw.audio_end_ms))) {
        seg.audio_end_ms = Math.max(seg.audio_start_ms ?? 0, Math.round(Number(raw.audio_end_ms)));
      }
      return seg;
    });

    batches.push({
      meeting_id: meetingId,
      phase,
      batch_id: `${batchPrefix}-${String(batchIndex).padStart(4, '0')}`,
      segments: normalizedSegments,
      is_final: Boolean(isPhaseFinal && isLastBatch),
    });
    batchIndex += 1;
  }

  return batches;
}

/**
 * Incremental SSE parser supporting CRLF/LF, event names, multi-line data fields, and comments.
 * Returns `{ events: Array<{ event, data, rawData }>, remainder: string }`.
 */
export function parseSseChunk(buffer = '', chunk = '') {
  const combined = `${buffer}${chunk}`.replace(/\r\n/g, '\n');
  const events = [];
  let start = 0;

  while (true) {
    const boundary = combined.indexOf('\n\n', start);
    if (boundary === -1) break;
    const block = combined.slice(start, boundary);
    start = boundary + 2;

    if (!block.trim()) continue;
    let eventName = 'message';
    const dataLines = [];

    for (const line of block.split('\n')) {
      if (!line || line.startsWith(':')) continue;
      const colonIdx = line.indexOf(':');
      const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
      let value = colonIdx === -1 ? '' : line.slice(colonIdx + 1);
      if (value.startsWith(' ')) value = value.slice(1);
      if (field === 'event') {
        eventName = value.trim() || 'message';
      } else if (field === 'data') {
        dataLines.push(value);
      }
    }

    if (dataLines.length === 0) continue;
    const rawData = dataLines.join('\n');
    let parsed = rawData;
    try {
      parsed = JSON.parse(rawData);
    } catch {
      // Keep raw string when data is not JSON
    }
    events.push({ event: eventName, data: parsed, rawData });
  }

  return { events, remainder: combined.slice(start) };
}

function splitMarkdownTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
  return trimmed.split('|').map((cell) => cell.trim());
}

function isTableSeparatorLine(line) {
  const cells = splitMarkdownTableRow(line);
  return cells.length >= 2 && cells.every((cell) => /^:?-{2,}:?$/.test(cell));
}

function unescapeHtmlEntities(text) {
  return text
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, '&');
}

function highlightEscapedTextSegment(segment, term) {
  const raw = unescapeHtmlEntities(segment);
  const re = new RegExp(`(${term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')})`, 'gi');
  const parts = raw.split(re);
  if (parts.length === 1) return segment;
  let out = '';
  for (let i = 0; i < parts.length; i += 1) {
    if (!parts[i]) continue;
    const escaped = escapeHtml(parts[i]);
    out += i % 2 === 1 ? `<mark class="search-hit">${escaped}</mark>` : escaped;
  }
  return out;
}

/**
 * Formats inline text safely (escapes HTML first, then applies bold, inline code,
 * optional search highlight, and clickable [1] citation badges).
 */
export function renderInlineSafe(text, options = {}) {
  const { enableCitations = false, highlightTerm = '' } = options;
  let html = escapeHtml(text);

  // Inline code `code`
  html = html.replace(/`([^`\n]+)`/g, '<code class="inline-code">$1</code>');
  // Bold **text**
  html = html.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');

  if (enableCitations) {
    html = html.replace(/\[(\d+)\]/g, (_, num) => {
      return `<button type="button" class="cite-badge" data-citation-index="${num}" title="查看来源 [${num}]">[${num}]</button>`;
    });
  }

  const trimmedTerm = highlightTerm ? highlightTerm.trim() : '';
  if (trimmedTerm) {
    // Split on generated HTML tags so highlighting runs in O(N) time and never corrupts tags or HTML entities.
    const tokens = html.split(/(<[^>]+>)/g);
    for (let i = 0; i < tokens.length; i += 2) {
      if (tokens[i]) {
        tokens[i] = highlightEscapedTextSegment(tokens[i], trimmedTerm);
      }
    }
    html = tokens.join('');
  }

  return html;
}

/**
 * XSS-safe Markdown renderer supporting tables, headings, bullet/ordered lists,
 * paragraphs, bold, inline code, and clickable [N] citations.
 */
export function renderRichTextSafe(text, options = {}) {
  const raw = String(text ?? '').replace(/\r\n/g, '\n');
  if (!raw.trim()) return '';
  const lines = raw.split('\n');
  const blocks = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }

    // Markdown table detection: header line with | followed by separator line |---|---|
    if (line.includes('|') && i + 1 < lines.length && isTableSeparatorLine(lines[i + 1])) {
      const headers = splitMarkdownTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        rows.push(splitMarkdownTableRow(lines[i]));
        i += 1;
      }
      const thead = headers
        .map((cell) => `<th>${renderInlineSafe(cell, options)}</th>`)
        .join('');
      const tbody = rows
        .map((row) => {
          const cols = headers.map((_, idx) => `<td>${renderInlineSafe(row[idx] ?? '', options)}</td>`).join('');
          return `<tr>${cols}</tr>`;
        })
        .join('');
      blocks.push(`<div class="md-table-wrap"><table class="md-table"><thead><tr>${thead}</tr></thead><tbody>${tbody}</tbody></table></div>`);
      continue;
    }

    // Headings (# .. ####)
    const headingMatch = /^(#{1,4})\s+(.+)$/.exec(line.trim());
    if (headingMatch) {
      const level = Math.min(6, headingMatch[1].length + 2);
      blocks.push(`<h${level} class="md-heading">${renderInlineSafe(headingMatch[2], options)}</h${level}>`);
      i += 1;
      continue;
    }

    // Unordered list (- / * / •)
    if (/^\s*[-*•]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineSafe(lines[i].replace(/^\s*[-*•]\s+/, ''), options)}</li>`);
        i += 1;
      }
      blocks.push(`<ul class="md-list">${items.join('')}</ul>`);
      continue;
    }

    // Ordered list (1. / 2.)
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineSafe(lines[i].replace(/^\s*\d+\.\s+/, ''), options)}</li>`);
        i += 1;
      }
      blocks.push(`<ol class="md-list md-olist">${items.join('')}</ol>`);
      continue;
    }

    // Regular paragraph (consume until blank line or next structural block)
    const paraLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4})\s+/.test(lines[i].trim()) &&
      !/^\s*[-*•]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !(lines[i].includes('|') && i + 1 < lines.length && isTableSeparatorLine(lines[i + 1]))
    ) {
      paraLines.push(renderInlineSafe(lines[i], options));
      i += 1;
    }
    blocks.push(`<p class="md-para">${paraLines.join('<br>')}</p>`);
  }

  return blocks.join('');
}

export function computeSopStats(coverage) {
  if (!coverage || typeof coverage !== 'object') {
    return {
      coveredCount: 0,
      totalCount: 0,
      omittedCount: 0,
      ratePercent: 0,
      groups: [],
      omittedIds: [],
    };
  }
  const rules = Array.isArray(coverage.rules) ? coverage.rules : [];
  const totalCount = Number(coverage.total_rule_count ?? rules.length) || 0;
  const coveredCount = Number(
    coverage.covered_rule_count ?? rules.filter((r) => r.status === 'covered').length
  ) || 0;
  const omittedIds = Array.isArray(coverage.omitted_rule_ids)
    ? coverage.omitted_rule_ids
    : rules.filter((r) => r.status !== 'covered').map((r) => r.rule_id);
  const rate =
    typeof coverage.coverage_rate === 'number'
      ? coverage.coverage_rate
      : totalCount > 0
        ? coveredCount / totalCount
        : 0;

  const groupMap = new Map();
  for (const rule of rules) {
    const stage = rule.sop_stage || rule.sopStage || '未分组阶段';
    if (!groupMap.has(stage)) groupMap.set(stage, []);
    groupMap.get(stage).push(rule);
  }
  const groups = Array.from(groupMap.entries()).map(([stage, stageRules]) => ({
    stage,
    rules: stageRules,
    covered: stageRules.filter((r) => r.status === 'covered').length,
    total: stageRules.length,
  }));

  return {
    coveredCount,
    totalCount,
    omittedCount: Math.max(0, totalCount - coveredCount),
    ratePercent: Math.round(rate * 1000) / 10,
    groups,
    omittedIds,
  };
}

export function normalizeArrayPayload(raw, keys = ['items', 'presets', 'rules', 'documents', 'faqs']) {
  if (Array.isArray(raw)) return raw;
  if (raw && typeof raw === 'object') {
    for (const k of keys) {
      if (Array.isArray(raw[k])) return raw[k];
    }
  }
  return [];
}

export function parseFaqBatchInput(text) {
  const trimmed = String(text || '').trim();
  if (!trimmed) return [];
  if (trimmed.startsWith('[') || trimmed.startsWith('{')) {
    const parsed = JSON.parse(trimmed);
    const list = Array.isArray(parsed) ? parsed : Array.isArray(parsed.items) ? parsed.items : [parsed];
    return list.map((item, idx) => ({
      faq_id: item.faq_id || generateId(`faq-${idx + 1}`),
      operation: item.operation || 'create',
      version: item.version || 'v1',
      question: String(item.question || '').trim(),
      answer: String(item.answer || '').trim(),
      category: item.category ? String(item.category).trim() : undefined,
      keywords: Array.isArray(item.keywords)
        ? item.keywords.map((k) => String(k).trim()).filter(Boolean)
        : undefined,
    }));
  }
  // Line format: 问题 || 答案 || 分类(可选) || 关键词1,关键词2(可选)
  const out = [];
  for (const rawLine of trimmed.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const parts = line.split('||').map((p) => p.trim());
    if (parts.length < 2 || !parts[0] || !parts[1]) continue;
    const item = {
      faq_id: generateId(`faq-${out.length + 1}`),
      operation: 'create',
      version: 'v1',
      question: parts[0],
      answer: parts[1],
    };
    if (parts[2]) item.category = parts[2];
    if (parts[3]) {
      const kws = parts[3].split(/[,，、;；]/).map((k) => k.trim()).filter(Boolean);
      if (kws.length) item.keywords = kws;
    }
    out.push(item);
  }
  return out;
}
