import test from 'node:test';
import assert from 'node:assert/strict';

import {
  computeSopStats,
  downloadSnapshotJson,
  escapeHtml,
  generateUuidV4,
  nextVersion,
  parseFaqBatchInput,
  parseSseChunk,
  renderInlineSafe,
  renderRichTextSafe,
  splitWaveIntoBatches,
} from './web/utils.mjs';
import {
  DEFAULT_ENV,
  archiveQaHistory,
  archiveRiskHistory,
  archiveSopHistory,
  buildTargetHeaders,
  cancelSopAsrTask,
  clearTraces,
  createSopAsrTask,
  deleteQaHistory,
  deleteRiskHistory,
  deleteSopHistory,
  getHistoryCounts,
  getQaHistoryDetail,
  getQaReadiness,
  getRiskHistoryDetail,
  getRiskPresets,
  getSopAsrTask,
  getSopHistoryDetail,
  getTraces,
  interpretRisk,
  listQaHistory,
  listRiskHistory,
  listSopHistory,
  onAuthRequired,
  recordExternalTrace,
  saveEnvConfig,
} from './web/api.mjs';
import {
  downloadSnapshotJson as meetingDownloadSnapshotJson,
  extractStageCoverage,
  filterSopRules,
  formatAsrStageLabel,
  formatHistorySnapshot,
  formatSegmentsAsText,
  generateNextSopRuleId,
  getAllStageCoverages,
  isAudioFilename,
  normalizeCoverageForStage,
  pickDefaultCoverageStage,
  renderMinutesBlock,
  sanitizeSopRuleForApi,
  validateSopRuleDraft,
} from './web/meeting.mjs';
import {
  formatQaReadiness,
} from './web/qa.mjs';
import {
  applyFormPatchToPayload,
  buildHistoricalRiskRun,
  extractFormFieldsFromPayload,
  formatRiskErrorInfo,
  formatRiskStatus,
  generateRiskRequestId,
  summarizeBatchResults,
  validateRiskPayload,
} from './web/risk.mjs';

test('splitWaveIntoBatches splits 50 segments into 20+20+10 with strict seq and is_final only on final batch', () => {
  const segs = Array.from({ length: 50 }, (_, i) => ({
    text: `第 ${i + 1} 句转写内容`,
    speaker_id: i % 2 === 0 ? 'speaker-01' : 'speaker-02',
    audio_start_ms: i * 1000,
    audio_end_ms: i * 1000 + 800,
  }));

  const batches = splitWaveIntoBatches(segs, {
    meetingId: 'mtg-01',
    phase: 'main',
    startSeq: 1,
    isPhaseFinal: true,
    batchPrefix: 'main-b',
    startBatchIndex: 1,
  });

  assert.equal(batches.length, 3);
  assert.deepEqual(
    batches.map((b) => b.segments.length),
    [20, 20, 10]
  );
  assert.deepEqual(
    batches.map((b) => b.is_final),
    [false, false, true]
  );

  // Unique batch_id & strictly incrementing seq 1..50
  const batchIds = new Set(batches.map((b) => b.batch_id));
  assert.equal(batchIds.size, 3);
  const allSeqs = batches.flatMap((b) => b.segments.map((s) => s.seq));
  assert.equal(allSeqs.length, 50);
  for (let i = 0; i < 50; i += 1) {
    assert.equal(allSeqs[i], i + 1);
  }
  assert.equal(batches[0].segments[0].segment_id, 'main-0001');
  assert.equal(batches[2].segments[9].segment_id, 'main-0050');
});

test('splitWaveIntoBatches keeps is_final=false for non-final waves and supports empty final close batch', () => {
  const segs = Array.from({ length: 25 }, (_, i) => ({ text: `seg ${i}` }));
  const nonFinal = splitWaveIntoBatches(segs, {
    meetingId: 'mtg-02',
    phase: 'supplement',
    startSeq: 10,
    isPhaseFinal: false,
  });
  assert.equal(nonFinal.length, 2);
  assert.deepEqual(nonFinal.map((b) => b.segments.length), [20, 5]);
  assert.deepEqual(nonFinal.map((b) => b.is_final), [false, false]);
  assert.equal(nonFinal[0].segments[0].seq, 10);
  assert.equal(nonFinal[1].segments[4].seq, 34);

  const closeBatch = splitWaveIntoBatches([], {
    meetingId: 'mtg-02',
    phase: 'main',
    isPhaseFinal: true,
  });
  assert.equal(closeBatch.length, 1);
  assert.deepEqual(closeBatch[0].segments, []);
  assert.equal(closeBatch[0].is_final, true);
});

test('parseSseChunk handles fragmented chunks, CRLF, comments, progress/delta/done events', () => {
  const part1 = ': heartbeat\r\nevent: progress\r\ndata: {"stage":"faq_match"}\r\n\r\nevent: delta\ndata: {"text":"第一';
  const part2 = '段。[1]"}\n\nevent: done\ndata: {"request_id":"req-1","status":"supported","answer":"第一段。[1]","sources":[],"uncovered":[]}\n\n';

  const r1 = parseSseChunk('', part1);
  assert.equal(r1.events.length, 1);
  assert.equal(r1.events[0].event, 'progress');
  assert.deepEqual(r1.events[0].data, { stage: 'faq_match' });

  const r2 = parseSseChunk(r1.remainder, part2);
  assert.equal(r2.remainder, '');
  assert.equal(r2.events.length, 2);
  assert.equal(r2.events[0].event, 'delta');
  assert.deepEqual(r2.events[0].data, { text: '第一段。[1]' });
  assert.equal(r2.events[1].event, 'done');
  assert.equal(r2.events[1].data.status, 'supported');
});

test('renderRichTextSafe renders Markdown tables & citations while blocking XSS injection', () => {
  const malicious = [
    '<script>alert("xss")</script> **重点提示** [1]',
    '',
    '| 项目 | <img src=x onerror=alert(1)> |',
    '| --- | --- |',
    '| 氧气瓶 | 压力 ≥ 1500 PSI [2] |',
  ].join('\n');

  const html = renderRichTextSafe(malicious, { enableCitations: true });

  // Zero unescaped HTML tags from untrusted input
  assert.ok(!html.includes('<script>'));
  assert.ok(!html.includes('<img '));
  assert.ok(html.includes('&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;'));
  assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));

  // Markdown table rendered cleanly
  assert.ok(html.includes('<table class="md-table">'));
  assert.ok(html.includes('<th>项目</th>'));
  assert.ok(html.includes('<td>氧气瓶</td>'));

  // Clickable citation buttons generated
  assert.ok(html.includes('data-citation-index="1"'));
  assert.ok(html.includes('data-citation-index="2"'));
  assert.ok(html.includes('<strong>重点提示</strong>'));
});

test('escapeHtml escapes all five critical HTML characters', () => {
  assert.equal(escapeHtml(`<&>"'`), '&lt;&amp;&gt;&quot;&#39;');
});

test('generateUuidV4 conforms strictly to QA AskRequest UUID v4 regex', () => {
  const re = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  for (let i = 0; i < 20; i += 1) {
    assert.match(generateUuidV4(), re);
  }
});

test('nextVersion increments QA v-versions safely', () => {
  assert.equal(nextVersion('v1'), 'v2');
  assert.equal(nextVersion('v19'), 'v20');
  assert.equal(nextVersion(''), 'v1');
  assert.equal(nextVersion('invalid'), 'v1');
});

test('computeSopStats calculates coverage percentage and groups by sop_stage', () => {
  const stats = computeSopStats({
    phase_scope: 'main',
    through_seq: 30,
    phase_final: true,
    covered_rule_count: 2,
    total_rule_count: 3,
    coverage_rate: 2 / 3,
    omitted_rule_ids: ['r3'],
    rules: [
      { rule_id: 'r1', rule_name: 'A', sop_stage: '协作确认', status: 'covered' },
      { rule_id: 'r2', rule_name: 'B', sop_stage: '协作确认', status: 'covered' },
      { rule_id: 'r3', rule_name: 'C', sop_stage: '安全布置', status: 'uncovered' },
    ],
  });
  assert.equal(stats.ratePercent, 66.7);
  assert.equal(stats.omittedCount, 1);
  assert.equal(stats.groups.length, 2);
  assert.equal(stats.groups[0].covered, 2);
  assert.equal(stats.groups[1].covered, 0);
});

test('parseFaqBatchInput parses both JSON and double-pipe text lines', () => {
  const lineInput = '问题一 || 答案一 || 安全 || 氧气, 灭火器\n问题二 || 答案二';
  const parsedLines = parseFaqBatchInput(lineInput);
  assert.equal(parsedLines.length, 2);
  assert.equal(parsedLines[0].category, '安全');
  assert.deepEqual(parsedLines[0].keywords, ['氧气', '灭火器']);

  const jsonInput = JSON.stringify([{ faq_id: 'faq-a', question: 'Q', answer: 'A' }]);
  const parsedJson = parseFaqBatchInput(jsonInput);
  assert.equal(parsedJson.length, 1);
  assert.equal(parsedJson[0].faq_id, 'faq-a');
});

test('buildTargetHeaders omits overrides in same mode and emits strict headers in custom mode', () => {
  assert.deepEqual(buildTargetHeaders({ mode: 'same', targetUrl: 'https://x.test' }), {});
  assert.deepEqual(
    buildTargetHeaders({
      mode: 'custom',
      targetUrl: 'https://192.168.16.69:18117',
      sopToken: 'sop-tok',
      qaToken: 'qa-tok',
      verifyTls: false,
    }),
    {
      'X-Target-Url': 'https://192.168.16.69:18117',
      'X-Target-Verify-Tls': 'false',
      'X-Target-Sop-Token': 'sop-tok',
      'X-Target-Qa-Token': 'qa-tok',
    }
  );
});

test('SOP history API helpers build exact URLs, queries, headers, bodies, and record sop traces', async (t) => {
  const origFetch = globalThis.fetch;
  const calls = [];
  clearTraces('sop');
  saveEnvConfig({
    mode: 'custom',
    targetUrl: 'https://192.168.16.69:18117',
    sopToken: 'sop-secret-mock',
    qaToken: '',
    verifyTls: false,
  });

  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return new Response(JSON.stringify({ ok: true, items: [], total: 0 }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };

  t.after(() => {
    globalThis.fetch = origFetch;
    saveEnvConfig(DEFAULT_ENV);
    clearTraces('sop');
  });

  await listSopHistory();
  await listSopHistory({ q: 'CZ3105', source: 'archived', has_minutes: true, limit: 50 });
  await getSopHistoryDetail('db:mtg/01');
  await archiveSopHistory({ from_db_meeting_id: 'mtg-01', pinned: true });
  await deleteSopHistory('arch-01');

  assert.equal(calls.length, 5);
  assert.equal(calls[0].init.method, 'GET');
  assert.equal(calls[0].url, '/api/sop/history?q=&source=all&has_minutes=false&limit=100');
  assert.equal(calls[0].init.headers['X-Target-Url'], 'https://192.168.16.69:18117');
  assert.equal(calls[0].init.headers['X-Target-Sop-Token'], 'sop-secret-mock');
  assert.equal(calls[0].init.headers['X-Target-Verify-Tls'], 'false');

  assert.equal(calls[1].url, '/api/sop/history?q=CZ3105&source=archived&has_minutes=true&limit=50');
  assert.equal(calls[2].init.method, 'GET');
  assert.equal(calls[2].url, '/api/sop/history/db%3Amtg%2F01');

  assert.equal(calls[3].init.method, 'POST');
  assert.equal(calls[3].url, '/api/sop/history/archive');
  assert.equal(calls[3].init.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(calls[3].init.body), { from_db_meeting_id: 'mtg-01', pinned: true });

  assert.equal(calls[4].init.method, 'DELETE');
  assert.equal(calls[4].url, '/api/sop/history/arch-01');

  const sopTraces = getTraces('sop');
  assert.equal(sopTraces.length, 5);
});

test('extractStageCoverage & normalizeCoverageForStage extract main_final, supplement_final, and minutes_final cleanly', () => {
  const snapshot = {
    meeting_id: 'mtg-synth-01',
    tasks: {
      main_final: {
        task_id: 't-main',
        kind: 'main_final_review',
        status: 'succeeded',
        processing_duration_ms: 8200,
        result: {
          phase_scope: 'main',
          through_seq: 20,
          phase_final: true,
          covered_rule_count: 1,
          total_rule_count: 2,
          coverage_rate: 0.5,
          rules: [
            { rule_id: 'r1', rule_name: '航前准备', sop_stage: '准备', status: 'covered' },
            { rule_id: 'r2', rule_name: '应急处置', sop_stage: '安全', status: 'uncovered', missing_points: ['撤离口令'] },
          ],
        },
      },
      supplement_final: {
        task_id: 't-supp',
        kind: 'supplement_review',
        status: 'succeeded',
        processing_duration_ms: 3100,
        result: {
          phase_scope: 'main_and_supplement',
          through_seq: 25,
          phase_final: true,
          covered_rule_count: 2,
          total_rule_count: 2,
          coverage_rate: 1.0,
          rules: [
            { rule_id: 'r1', rule_name: '航前准备', sop_stage: '准备', status: 'covered' },
            { rule_id: 'r2', rule_name: '应急处置', sop_stage: '安全', status: 'covered', covered_by: 'supplement' },
          ],
        },
      },
      minutes_generate: {
        task_id: 't-min',
        kind: 'minutes_generate',
        status: 'succeeded',
        processing_duration_ms: 42000,
        result: {
          final_sop_coverage: {
            covered_rule_count: 2,
            total_rule_count: 2,
            coverage_rate: 1.0,
            rules: [
              { rule_id: 'r1', rule_name: '航前准备', sop_stage: '准备', status: 'covered' },
              { rule_id: 'r2', rule_name: '应急处置', sop_stage: '安全', status: 'covered', covered_by: 'supplement' },
            ],
          },
          minutes: { title: '合成航前协作会议纪要' },
        },
      },
    },
  };

  const mainCov = extractStageCoverage('main_final', snapshot);
  assert.equal(mainCov.available, true);
  assert.equal(mainCov.badgeText, '1/2');
  assert.equal(mainCov.durationMs, 8200);
  assert.equal(mainCov.missingRules.length, 1);
  assert.equal(mainCov.missingRules[0].rule_id, 'r2');

  const suppCov = normalizeCoverageForStage('supplement_final', snapshot);
  assert.equal(suppCov.available, true);
  assert.equal(suppCov.badgeText, '2/2');
  assert.equal(suppCov.stats.omittedCount, 0);

  const minCov = extractStageCoverage('minutes_final', snapshot);
  assert.equal(minCov.available, true);
  assert.equal(minCov.badgeText, '2/2');
  assert.equal(minCov.durationMs, 42000);

  assert.equal(pickDefaultCoverageStage(snapshot), 'minutes_final');
  assert.equal(pickDefaultCoverageStage({ tasks: { main_final: snapshot.tasks.main_final } }), 'main_final');

  const allStages = getAllStageCoverages({ tasks: { main_final: snapshot.tasks.main_final } });
  assert.deepEqual(
    allStages.map((s) => [s.stage, s.available, s.badgeText]),
    [
      ['main_final', true, '1/2'],
      ['supplement_final', false, '无数据'],
      ['minutes_final', false, '无数据'],
    ]
  );

  // Fallback to sop_coverage when final_sop_coverage is absent
  const fallbackMin = extractStageCoverage('minutes_final', {
    minutesTask: {
      task_id: 't-min-fb',
      kind: 'minutes_generate',
      status: 'succeeded',
      result: {
        sop_coverage: {
          covered_rule_count: 1,
          total_rule_count: 1,
          rules: [{ rule_id: 'r1', rule_name: '航前准备', sop_stage: '准备', status: 'covered' }],
        },
      },
    },
  });
  assert.equal(fallbackMin.available, true);
  assert.equal(fallbackMin.badgeText, '1/1');
});

test('formatHistorySnapshot & formatSegmentsAsText build compliant schema_version=1 snapshot', () => {
  const synthState = {
    historyMode: false,
    meetingId: 'mtg-synth-99',
    meetingInfo: {
      flight_no: 'CZ3999',
      flight_date: '2026-12-04',
      aircraft_type: 'A321neo',
      departure: '广州白云',
      arrival: '上海虹桥',
      crew_leader_name: '乘务长甲',
      crew_leader_employee_no: 'NH-9001',
      department: '客舱部',
    },
    rules: [
      { id: 'r1', name: '规则一', enabled: true },
      { id: 'r2', name: '规则二', enabled: false },
    ],
    main: {
      segments: [{ segment_id: 'main-0001', seq: 1, speaker_id: 'speaker-01', text: '大家好，开始航前协作。', audio_start_ms: 12000 }],
    },
    supplement: {
      segments: [{ segment_id: 'supplement-0002', seq: 2, speaker_id: 'speaker-02', text: '补充确认设备检查。', audio_start_ms: 65000 }],
    },
    mainFinalTask: {
      task_id: 't-m',
      kind: 'main_final_review',
      status: 'succeeded',
      processing_duration_ms: 5400,
      result: { covered_rule_count: 1, total_rule_count: 1, rules: [] },
    },
    supplementFinalTask: null,
    minutesTask: null,
    minutesResult: {
      minutes: { title: 'CZ3999 合成航前纪要' },
      final_sop_coverage: { covered_rule_count: 1, total_rule_count: 1, rules: [] },
    },
  };

  const snap = formatHistorySnapshot(synthState);
  assert.equal(snap.schema_version, 1);
  assert.equal(snap.meeting_id, 'mtg-synth-99');
  assert.equal(snap.title, 'CZ3999 合成航前纪要');
  assert.equal(snap.rules.length, 1);
  assert.equal(snap.rules[0].id, 'r1');
  assert.equal(snap.main_segments.length, 1);
  assert.equal(snap.supplement_segments.length, 1);
  assert.equal(snap.tasks.main_final.task_id, 't-m');
  assert.equal(snap.tasks.supplement_final, null);
  assert.equal(snap.tasks.minutes_generate.kind, 'minutes_generate');
  assert.equal(snap.tasks.minutes_generate.result.minutes.title, 'CZ3999 合成航前纪要');

  const formattedText = formatSegmentsAsText(synthState.main.segments);
  assert.equal(formattedText, '[00:12] speaker-01: 大家好，开始航前协作。');
});

test('buildTargetHeaders emits X-Target-Risk-Token independently without falling back to sopToken', () => {
  assert.equal(DEFAULT_ENV.riskToken, '');
  assert.deepEqual(
    buildTargetHeaders({
      mode: 'custom',
      targetUrl: 'https://192.168.16.69:18117',
      sopToken: 'sop-only',
      qaToken: '',
      riskToken: '',
      verifyTls: true,
    }),
    {
      'X-Target-Url': 'https://192.168.16.69:18117',
      'X-Target-Verify-Tls': 'true',
      'X-Target-Sop-Token': 'sop-only',
    }
  );
  assert.deepEqual(
    buildTargetHeaders({
      mode: 'custom',
      targetUrl: 'https://192.168.16.69:18117',
      sopToken: 'sop-only',
      qaToken: '',
      riskToken: 'risk-only',
      verifyTls: false,
    }),
    {
      'X-Target-Url': 'https://192.168.16.69:18117',
      'X-Target-Verify-Tls': 'false',
      'X-Target-Sop-Token': 'sop-only',
      'X-Target-Risk-Token': 'risk-only',
    }
  );
});

test('getRiskPresets & interpretRisk send X-Target-Risk-Token, record risk traces, and ignore upstream 401 auth kickout', async (t) => {
  const origFetch = globalThis.fetch;
  const calls = [];
  let authRequiredCount = 0;
  const unsubAuth = onAuthRequired(() => {
    authRequiredCount += 1;
  });

  clearTraces('risk');
  saveEnvConfig({
    mode: 'custom',
    targetUrl: 'https://192.168.16.69:18117',
    sopToken: 'sop-tok',
    qaToken: '',
    riskToken: 'risk-secret-mock',
    verifyTls: false,
  });

  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    if (url === '/api/risk/presets') {
      return new Response(JSON.stringify({ presets: [{ id: 'p1' }] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    const body = JSON.parse(init.body);
    if (body.request_id === 'req-unauth') {
      return new Response(
        JSON.stringify({ code: 'UNAUTHENTICATED', message: '无效凭证', request_id: 'req-unauth', retryable: false }),
        { status: 401, headers: { 'Content-Type': 'application/json' } }
      );
    }
    return new Response(
      JSON.stringify({
        request_id: body.request_id,
        rule_id: 'rule-1',
        flight_no: 'SYN3102',
        flight_date: '2026-12-07',
        data_as_of: null,
        risk_summary: '测试摘要',
        briefing_points: ['要点1'],
        references: [],
        knowledge_truncated: false,
        processing_duration_ms: 2150,
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } }
    );
  };

  t.after(() => {
    unsubAuth();
    globalThis.fetch = origFetch;
    saveEnvConfig(DEFAULT_ENV);
    clearTraces('risk');
  });

  const presetsRes = await getRiskPresets();
  assert.equal(presetsRes.ok, true);
  assert.equal(presetsRes.body.presets.length, 1);

  const okRes = await interpretRisk({ request_id: 'req-ok-1', flight: {}, rule: {}, factors: [] });
  assert.equal(okRes.ok, true);
  assert.equal(okRes.statusCode, 200);
  assert.equal(okRes.body.processing_duration_ms, 2150);
  assert.equal(calls[1].init.headers['X-Target-Risk-Token'], 'risk-secret-mock');

  const unauthRes = await interpretRisk({ request_id: 'req-unauth', flight: {}, rule: {}, factors: [] });
  assert.equal(unauthRes.ok, false);
  assert.equal(unauthRes.statusCode, 401);
  assert.equal(unauthRes.body.code, 'UNAUTHENTICATED');
  assert.equal(authRequiredCount, 0);

  const riskTraces = getTraces('risk');
  assert.equal(riskTraces.length, 2);
  assert.equal(riskTraces[1].processing_duration_ms, 2150);
  assert.equal(riskTraces[0].status, 401);
});

test('risk.mjs pure helpers validate payloads, sync form patches, format status, and summarize batch runs', () => {
  const reqId = generateRiskRequestId('risk');
  assert.ok(reqId.startsWith('risk-'));
  assert.ok(reqId.length <= 128);

  const validSingle = {
    request_id: reqId,
    flight: { flight_no: 'SYN5208', flight_date: '2026-12-07', aircraft_type: 'A321neo' },
    rule: {
      rule_id: 'rule-pax',
      rule_name: '特殊旅客保障',
      ai_prompt: '列出座位号与保障要求。',
      knowledge_content: null,
    },
    factors: [{ factor_name: '特殊旅客', source_data: [{ 座位号: '51A', 类别: '轮椅旅客' }] }],
  };
  assert.deepEqual(validateRiskPayload(validSingle), { valid: true, errors: [] });

  const invalidPayload = {
    flight: { flight_no: ' ', flight_date: '2026/12/07' },
    rule: { rule_id: '', rule_name: '规则', combination_logic: 'SINGLE', ai_prompt: '' },
    factors: [{ factor_name: 'F1', source_data: {} }],
  };
  const check = validateRiskPayload(invalidPayload);
  assert.equal(check.valid, false);
  assert.ok(check.errors.length >= 5);

  // Bidirectional form sync: setting AND then clearing combination_logic deletes key; blank knowledge -> null
  const patchedAnd = applyFormPatchToPayload(validSingle, {
    combination_logic: 'AND',
    knowledge_content: '《客舱乘务员手册》3.3.1.5',
    flight_no: 'SYN9001',
  });
  assert.equal(patchedAnd.rule.combination_logic, 'AND');
  assert.equal(patchedAnd.rule.knowledge_content, '《客舱乘务员手册》3.3.1.5');
  assert.equal(patchedAnd.flight.flight_no, 'SYN9001');

  const extracted = extractFormFieldsFromPayload(patchedAnd);
  assert.equal(extracted.combination_logic, 'AND');
  assert.equal(extracted.flight_no, 'SYN9001');

  const patchedSingle = applyFormPatchToPayload(patchedAnd, {
    combination_logic: '',
    knowledge_content: '   ',
  });
  assert.equal('combination_logic' in patchedSingle.rule, false);
  assert.equal(patchedSingle.rule.knowledge_content, null);

  // Status & error formatting
  assert.equal(formatRiskStatus({ status: 'idle' }).label, '待触发');
  assert.equal(formatRiskStatus({ status: 'running' }).label, '生成中…');
  assert.equal(formatRiskStatus({ status: 'success' }).badgeClass, 'badge-success');

  const errInfo = formatRiskErrorInfo({
    statusCode: 502,
    body: { code: 'VALIDATION_FAILED', message: '核验失败', request_id: 'r-1', retryable: true },
  });
  assert.equal(errInfo.code, 'VALIDATION_FAILED');
  assert.equal(errInfo.retryable, true);
  assert.equal(formatRiskStatus({ status: 'error', error: errInfo }).label, '502 VALIDATION_FAILED');
  assert.equal(formatRiskStatus({ status: 'error', error: errInfo }).badgeClass, 'badge-warning');

  // Batch summary
  const summary = summarizeBatchResults(
    [
      { status: 'success', latencyMs: 2200, responseBody: { processing_duration_ms: 2000, knowledge_truncated: false } },
      { status: 'success', latencyMs: 2800, responseBody: { processing_duration_ms: 2600, knowledge_truncated: true } },
      { status: 'error', latencyMs: 1000, error: errInfo },
      { status: 'running', latencyMs: null },
    ],
    3450
  );
  assert.equal(summary.total, 4);
  assert.equal(summary.succeeded, 2);
  assert.equal(summary.failed, 1);
  assert.equal(summary.running, 1);
  assert.equal(summary.totalWallMs, 3450);
  assert.equal(summary.avgLatencyMs, 2000);
  assert.equal(summary.avgProcessingMs, 2300);
  assert.equal(summary.truncatedCount, 1);
});

test('QA and Risk history API helpers build exact URLs and queries', async () => {
  const calls = [];
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url, method: init?.method || 'GET', body: init?.body });
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ items: [], total: 0 }),
    };
  };
  try {
    await listQaHistory({ q: '舱门', source: 'archived', status: 'supported', limit: 20 });
    await getQaHistoryDetail('db:sess-1');
    await archiveQaHistory({ from_db_session_id: 'sess-1', pinned: true });
    await deleteQaHistory('arch-qa-1');
    await listRiskHistory({ q: 'SYN', source: 'db', status: 'failed', limit: 30 });
    await getRiskHistoryDetail('db:risk-1');
    await archiveRiskHistory({ from_db_run_id: 'risk-1', pinned: true });
    await deleteRiskHistory('arch-risk-1');
  } finally {
    globalThis.fetch = prevFetch;
  }

  assert.equal(calls[0].url, '/api/qa/history?q=%E8%88%B1%E9%97%A8&source=archived&status=supported&limit=20');
  assert.equal(calls[1].url, '/api/qa/history/db%3Asess-1');
  assert.equal(calls[2].method, 'POST');
  assert.equal(calls[2].url, '/api/qa/history/archive');
  assert.equal(calls[3].method, 'DELETE');
  assert.equal(calls[3].url, '/api/qa/history/arch-qa-1');
  assert.equal(calls[4].url, '/api/risk/history?q=SYN&source=db&status=failed&limit=30');
  assert.equal(calls[5].url, '/api/risk/history/db%3Arisk-1');
  assert.equal(calls[6].method, 'POST');
  assert.equal(calls[6].url, '/api/risk/history/archive');
  assert.equal(calls[7].method, 'DELETE');
  assert.equal(calls[7].url, '/api/risk/history/arch-risk-1');
});

test('buildHistoricalRiskRun builds both succeeded and failed replay entries without mutating source', () => {
  const okSnap = {
    record_id: 'arch-risk-benchmark-01',
    run_id: 'risk-1',
    title: '标杆 1 · 双人舱门操作协作',
    status: 'succeeded',
    http_status: 200,
    processing_duration_ms: 4200,
    request_payload: {
      request_id: 'bench-risk-01',
      flight: { flight_no: 'SYN3102', flight_date: '2026-12-07' },
      rule: { rule_id: 'r1', rule_name: '双人舱门操作协作', combination_logic: 'AND', ai_prompt: 'p' },
      factors: [{ factor_name: 'f', source_data: { a: 1 } }],
    },
    response_payload: {
      request_id: 'bench-risk-01',
      rule_id: 'r1',
      risk_summary: '摘要文本',
      briefing_points: ['要点一'],
      references: [],
      knowledge_truncated: false,
      processing_duration_ms: 4200,
    },
  };
  const okRun = buildHistoricalRiskRun(okSnap);
  assert.equal(okRun.status, 'success');
  assert.equal(okRun.logicLabel, 'AND');
  assert.equal(okRun.responseBody.risk_summary, '摘要文本');
  assert.equal(okRun.historyRecordId, 'arch-risk-benchmark-01');
  okRun.requestBody.flight.flight_no = 'MUTATED';
  assert.equal(okSnap.request_payload.flight.flight_no, 'SYN3102');

  const failRun = buildHistoricalRiskRun({
    record_id: 'db:risk-err-1',
    run_id: 'risk-err-1',
    status: 'failed',
    http_status: 502,
    error_code: 'VALIDATION_FAILED',
    retryable: true,
    request_payload: okSnap.request_payload,
    response_payload: { code: 'VALIDATION_FAILED', message: '核验失败', request_id: 'r-err', retryable: true },
  });
  assert.equal(failRun.status, 'error');
  assert.equal(failRun.error.code, 'VALIDATION_FAILED');
  assert.equal(failRun.error.retryable, true);
});

test('renderInlineSafe highlights in O(N) without corrupting HTML entities or tags', () => {
  const input = 'A < B & "C" **bold lt**';
  const htmlLt = renderInlineSafe(input, { highlightTerm: 'lt' });
  // Must NOT match inside &lt; entity!
  assert.ok(htmlLt.includes('&lt;'));
  assert.ok(!htmlLt.includes('&<mark'));
  assert.ok(htmlLt.includes('<strong>bold <mark class="search-hit">lt</mark></strong>'));

  const htmlAmp = renderInlineSafe('Tom & Jerry &amp;', { highlightTerm: 'amp' });
  assert.ok(htmlAmp.includes('Tom &amp; Jerry &amp;<mark class="search-hit">amp</mark>;'));
});

test('getHistoryCounts fetches lightweight /api/history/counts endpoint', async (t) => {
  const origFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return new Response(JSON.stringify({ sop: 3, qa: 2, risk: 5 }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };
  t.after(() => {
    globalThis.fetch = origFetch;
  });

  const res = await getHistoryCounts();
  assert.equal(res.ok, true);
  assert.deepEqual(res.body, { sop: 3, qa: 2, risk: 5 });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/history/counts');
});

test('downloadSnapshotJson is deduplicated in utils.mjs and recordExternalTrace records without HTTP call', () => {
  assert.equal(typeof downloadSnapshotJson, 'function');
  assert.equal(meetingDownloadSnapshotJson, downloadSnapshotJson);

  clearTraces('sop');
  const recorded = recordExternalTrace({
    module: 'sop',
    method: 'GET',
    path: '/api/sop/tasks/task-terminal-1',
    status: 200,
    http_status: 200,
    latency_ms: 12.5,
    processing_duration_ms: 4200,
    request_body: null,
    response_body: { task_id: 'task-terminal-1', status: 'succeeded' },
    error: '',
  });
  const sopTraces = getTraces('sop');
  assert.equal(sopTraces.length, 1);
  assert.equal(sopTraces[0].id, recorded.id);
  assert.equal(sopTraces[0].path, '/api/sop/tasks/task-terminal-1');
  assert.equal(sopTraces[0].processing_duration_ms, 4200);
});

test('P1-10 & P2-5: risk.mjs cancels pending debounced edits and qa.mjs checks version & patches locally', async () => {
  const fs = await import('node:fs');
  const riskSrc = fs.readFileSync(new URL('./web/risk.mjs', import.meta.url), 'utf8').replace(/\r\n/g, '\n');
  const qaSrc = fs.readFileSync(new URL('./web/qa.mjs', import.meta.url), 'utf8').replace(/\r\n/g, '\n');

  // P1-10: risk.mjs defines cancelPendingEdits and invokes it on preset switch, history load, and opposing edits.
  assert.ok(riskSrc.includes('function cancelPendingEdits()'));
  assert.ok(riskSrc.includes('selectPreset(presetId') && riskSrc.includes('cancelPendingEdits();\n    state.selectedPresetId'));
  assert.ok(riskSrc.includes('loadHistoricalRecord(snapshot)') && riskSrc.includes('cancelPendingEdits();\n    if (run.requestBody'));
  assert.ok(riskSrc.includes('cancelPendingFieldPatch();'));
  assert.ok(riskSrc.includes('cancelPendingJsonEdit();'));

  // P1-10: qa.mjs startIngestPolling checks both document_id and version.
  assert.ok(qaSrc.includes('d.document_id === docId && (!version || d.version === version)'));

  // P2-5: qa.mjs sendQuestion finally performs targeted DOM updates instead of unconditional full render().
  assert.ok(qaSrc.includes('function updateChatControlsDom(sess)'));
  assert.ok(qaSrc.includes('updateChatControlsDom(sess);'));
  assert.ok(qaSrc.includes('data-qa-composer-action'));
  assert.ok(qaSrc.includes('data-qa-archive-slot'));
});

test('renderMinutesBlock renders per-turn evidence pills, collapsible quotes, and deduped block summary for qa blocks', () => {
  const html = renderMinutesBlock({
    kind: 'qa',
    title: '合成设备参数抽查',
    source_mode: 'dialogue',
    turns: [
      {
        role: 'question',
        text: '请复述灭火瓶使用前检查要点。',
        evidence: [
          {
            phase: 'main',
            segment_id: 'main-0033',
            seq: 33,
            quote: '合成主会提问原文：灭火瓶检查看哪几项？',
            audio_start_ms: 135000,
            audio_end_ms: 142000,
          },
        ],
      },
      {
        role: 'answer',
        text: '检查压力表指针在绿区、铅封完好且在有效期内。',
        evidence: [
          {
            phase: 'main',
            segment_id: 'main-0034',
            seq: 34,
            quote: '合成主会回答原文：压力指针在绿区且铅封完好。',
            audio_start_ms: 165000,
            audio_end_ms: 173000,
          },
          {
            phase: 'supplement',
            segment_id: 'supp-0002',
            seq: 2,
            quote: '合成补录补充原文：同时核对有效期标签。',
            audio_start_ms: null,
            audio_end_ms: null,
          },
        ],
      },
    ],
    evidence: [
      {
        phase: 'main',
        segment_id: 'main-0033',
        seq: 33,
        quote: '合成主会提问原文：灭火瓶检查看哪几项？',
        audio_start_ms: 135000,
      },
      {
        phase: 'main',
        segment_id: 'main-0034',
        seq: 34,
        quote: '合成主会回答原文：压力指针在绿区且铅封完好。',
        audio_start_ms: 165000,
      },
      {
        phase: 'supplement',
        segment_id: 'supp-0002',
        seq: 2,
        quote: '合成补录补充原文：同时核对有效期标签。',
      },
    ],
  });

  // Per-turn bodies and distinct attribution between Q and A (isolated from block-level summary)
  const [turnsHtml, blockSummaryHtml = ''] = html.split('<details class="evidence-details">');
  const turnParts = turnsHtml.split('<div class="qa-turn">').slice(1);
  assert.equal(turnParts.length, 2);

  // Q turn: main pill with timestamp + collapsible per-turn quote (1)
  assert.ok(turnParts[0].includes('turn-badge-q'));
  assert.ok(turnParts[0].includes('<div class="qa-turn-body">'));
  assert.ok(turnParts[0].includes('<span class="turn-evidence-pill is-main" title="main-0033">主会 #33 · 02:15</span>'));
  assert.ok(turnParts[0].includes('<details class="turn-evidence-details">'));
  assert.ok(turnParts[0].includes('<summary>本轮原文 (1)</summary>'));
  assert.ok(turnParts[0].includes('“合成主会提问原文：灭火瓶检查看哪几项？”'));
  assert.ok(!turnParts[0].includes('合成主会回答原文'));

  // A turn: main pill with timestamp + supplement pill without timestamp + collapsible per-turn quotes (2)
  assert.ok(turnParts[1].includes('turn-badge-a'));
  assert.ok(turnParts[1].includes('<span class="turn-evidence-pill is-main" title="main-0034">主会 #34 · 02:45</span>'));
  assert.ok(turnParts[1].includes('<span class="turn-evidence-pill is-supplement" title="supp-0002">补录 #2</span>'));
  assert.ok(turnParts[1].includes('<summary>本轮原文 (2)</summary>'));
  assert.ok(turnParts[1].includes('“合成主会回答原文：压力指针在绿区且铅封完好。”'));
  assert.ok(turnParts[1].includes('“合成补录补充原文：同时核对有效期标签。”'));
  assert.ok(!turnParts[1].includes('合成主会提问原文'));

  // Block-level deduped summary retained with updated label and all 3 quotes
  assert.ok(blockSummaryHtml.includes('<summary>本块去重汇总引文 (3)</summary>'));
  assert.ok(blockSummaryHtml.includes('“合成主会提问原文：灭火瓶检查看哪几项？”'));
  assert.ok(blockSummaryHtml.includes('“合成主会回答原文：压力指针在绿区且铅封完好。”'));
  assert.ok(blockSummaryHtml.includes('“合成补录补充原文：同时核对有效期标签。”'));
  assert.ok(!html.includes('查看原文引文'));
});

test('renderMinutesBlock renders per-turn evidence independently for case 2-turn blocks (事件背景 vs 处置要求)', () => {
  const html = renderMinutesBlock({
    kind: 'case',
    title: '合成电子设备发热处置案例',
    turns: [
      {
        role: 'question',
        text: '某合成航班客舱巡视发现座椅旁移动电源异常发热。',
        evidence: [
          {
            phase: 'main',
            segment_id: 'main-0041',
            seq: 41,
            quote: '合成背景原文：上月发生一起移动电源发热事件。',
            audio_start_ms: 0,
          },
        ],
      },
      {
        role: 'answer',
        text: '立即断电隔离并使用清水持续降温，同步报告机长。',
        evidence: [
          {
            phase: 'main',
            segment_id: 'main-0042',
            seq: 42,
            quote: '合成处置原文：先控火降温再隔离监控并报告驾驶舱。',
            audio_start_ms: 210000,
          },
        ],
      },
    ],
    evidence: [
      {
        phase: 'main',
        segment_id: 'main-0041',
        seq: 41,
        quote: '合成背景原文：上月发生一起移动电源发热事件。',
        audio_start_ms: 0,
      },
      {
        phase: 'main',
        segment_id: 'main-0042',
        seq: 42,
        quote: '合成处置原文：先控火降温再隔离监控并报告驾驶舱。',
        audio_start_ms: 210000,
      },
    ],
  });

  assert.ok(html.includes('kind-case'));
  assert.ok(html.includes('案例防控'));
  const [turnsHtml, blockSummaryHtml = ''] = html.split('<details class="evidence-details">');
  const turnParts = turnsHtml.split('<div class="qa-turn">').slice(1);
  assert.equal(turnParts.length, 2);

  // Background turn (also verifies audio_start_ms=0 renders 00:00)
  assert.ok(turnParts[0].includes('turn-badge-bg">事件背景</span>'));
  assert.ok(turnParts[0].includes('主会 #41 · 00:00'));
  assert.ok(turnParts[0].includes('<summary>本轮原文 (1)</summary>'));
  assert.ok(turnParts[0].includes('“合成背景原文：上月发生一起移动电源发热事件。”'));
  assert.ok(!turnParts[0].includes('合成处置原文'));

  // Disposal turn
  assert.ok(turnParts[1].includes('turn-badge-act">处置要求</span>'));
  assert.ok(turnParts[1].includes('主会 #42 · 03:30'));
  assert.ok(turnParts[1].includes('<summary>本轮原文 (1)</summary>'));
  assert.ok(turnParts[1].includes('“合成处置原文：先控火降温再隔离监控并报告驾驶舱。”'));
  assert.ok(!turnParts[1].includes('合成背景原文'));

  // Block-level summary
  assert.ok(blockSummaryHtml.includes('<summary>本块去重汇总引文 (2)</summary>'));
  assert.ok(blockSummaryHtml.includes('“合成背景原文：上月发生一起移动电源发热事件。”'));
  assert.ok(blockSummaryHtml.includes('“合成处置原文：先控火降温再隔离监控并报告驾驶舱。”'));
});

test('renderMinutesBlock keeps text-only case and paragraph blocks unchanged with 查看原文引文 summary', () => {
  const textCaseHtml = renderMinutesBlock({
    kind: 'case',
    title: '合成简短提及案例',
    text: '仅口头提醒注意二次开门风险（未展开讲述）。',
    evidence: [
      {
        phase: 'main',
        segment_id: 'main-0018',
        seq: 18,
        quote: '合成简述原文：大家注意二次开门风险。',
        audio_start_ms: 65000,
      },
    ],
  });

  assert.ok(textCaseHtml.includes('未展开讲述'));
  assert.ok(textCaseHtml.includes('<summary>查看原文引文 (1)</summary>'));
  assert.ok(!textCaseHtml.includes('本块去重汇总引文'));
  assert.ok(!textCaseHtml.includes('turn-evidence-bar'));
  assert.ok(!textCaseHtml.includes('turn-evidence-details'));

  const paraHtml = renderMinutesBlock({
    kind: 'paragraph',
    text: '本场航前确认航线气象与特殊旅客服务分工。',
    evidence: [
      {
        phase: 'main',
        segment_id: 'main-0005',
        seq: 5,
        quote: '合成段落原文：航线平稳，重点关注轮椅旅客。',
        audio_start_ms: 20000,
      },
    ],
  });

  assert.ok(paraHtml.includes('kind-paragraph'));
  assert.ok(paraHtml.includes('<summary>查看原文引文 (1)</summary>'));
  assert.ok(!paraHtml.includes('本块去重汇总引文'));
  assert.ok(!paraHtml.includes('turn-evidence-bar'));
  assert.ok(!paraHtml.includes('turn-evidence-details'));
});

test('renderMinutesBlock escapes XSS vectors in turn evidence and handles missing/empty turn.evidence gracefully', () => {
  const html = renderMinutesBlock({
    kind: 'qa',
    title: '<script>alert("title")</script>',
    source_mode: 'summarized',
    turns: [
      {
        role: 'question',
        text: '提问 <img src=x onerror=alert(1)>',
        evidence: [
          {
            phase: 'main',
            segment_id: 'seg-" onmouseover="alert(1)',
            seq: '<svg/onload=alert(2)>',
            quote: '<script>alert("quote")</script> & "safe"',
            audio_start_ms: '',
          },
        ],
      },
      {
        role: 'answer',
        text: '无证据字段的回答轮次',
      },
      {
        role: 'answer',
        text: '空数组证据的回答轮次',
        evidence: [],
      },
      {
        role: 'answer',
        text: '仅含无效元素的证据轮次',
        evidence: [null, undefined],
      },
    ],
    evidence: [],
  });

  // Zero raw HTML injection across title, turn text, segment_id attribute, seq, and quote
  assert.ok(!html.includes('<script>'));
  assert.ok(!html.includes('<img '));
  assert.ok(!html.includes('<svg'));
  assert.ok(!html.includes('" onmouseover="'));
  assert.ok(html.includes('&lt;script&gt;alert(&quot;title&quot;)&lt;/script&gt;'));
  assert.ok(html.includes('title="seg-&quot; onmouseover=&quot;alert(1)"'));
  assert.ok(html.includes('#&lt;svg/onload=alert(2)&gt;'));
  assert.ok(html.includes('“&lt;script&gt;alert(&quot;quote&quot;)&lt;/script&gt; &amp; &quot;safe&quot;”'));
  // Empty string audio_start_ms should NOT render bogus 00:00
  assert.ok(!html.includes('00:00'));

  // Missing / empty / malformed turn.evidence renders zero extra evidence chrome
  const turnParts = html.split('<div class="qa-turn">').slice(1);
  assert.equal(turnParts.length, 4);
  assert.ok(turnParts[0].includes('turn-evidence-bar'));
  assert.ok(!turnParts[1].includes('turn-evidence-bar'));
  assert.ok(!turnParts[2].includes('turn-evidence-bar'));
  assert.ok(!turnParts[3].includes('turn-evidence-bar'));

  // Empty block.evidence renders no block-level <details class="evidence-details">
  assert.ok(!html.includes('class="evidence-details"'));

  // Null block does not throw
  assert.ok(renderMinutesBlock(null).includes('kind-paragraph'));
});

test('renderMinutesBlock handles segment_id pill fallback, 3-turn case, edge timestamps, and malformed kind/phase/role', () => {
  // 1) 3-turn [question, question, answer] case + missing-seq segment_id fallback + numeric/negative/non-finite timestamps + whitespace segment_id
  const caseHtml = renderMinutesBlock({
    kind: 'case',
    title: '合成三轮案例边界检查',
    turns: [
      {
        role: 'question',
        text: '背景一：某航班巡航发现异常发热。',
        evidence: [
          {
            phase: 'main',
            segment_id: 'seg-fallback-01',
            quote: '合成原文：缺少seq时回退显示segment_id。',
            audio_start_ms: '65000',
          },
        ],
      },
      {
        role: 'question',
        text: '背景二：同时存在空白segment_id与非法时间戳。',
        evidence: [
          {
            phase: 'unknown-phase',
            segment_id: '   ',
            seq: 12,
            quote: '合成原文：非法时间戳应忽略。',
            audio_start_ms: 'Infinity',
          },
          {
            phase: 'main',
            segment_id: 'seg-neg',
            seq: 13,
            quote: '合成原文：负值时间戳应忽略。',
            audio_start_ms: -5000,
          },
        ],
      },
      {
        role: 'unexpected-role',
        text: '处置要求：按异常处置并核对边界时间戳。',
        evidence: [
          {
            phase: 'supplement',
            segment_id: 'supp-zero',
            seq: 1,
            quote: '合成原文：字符串零毫秒应渲染00:00。',
            audio_start_ms: '0',
          },
          {
            phase: 'main',
            segment_id: 'seg-neginf',
            seq: 14,
            quote: '合成原文：负无穷时间戳应忽略。',
            audio_start_ms: '-Infinity',
          },
        ],
      },
    ],
    evidence: [],
  });

  const turnParts = caseHtml.split('<div class="qa-turn">').slice(1);
  assert.equal(turnParts.length, 3);
  assert.ok(turnParts[0].includes('turn-badge-bg">事件背景</span>'));
  assert.ok(turnParts[0].includes('<span class="turn-evidence-pill is-main" title="seg-fallback-01">主会 seg-fallback-01 · 01:05</span>'));

  assert.ok(turnParts[1].includes('turn-badge-bg">事件背景</span>'));
  assert.ok(turnParts[1].includes('<span class="turn-evidence-pill is-main">主会 #12</span>'));
  assert.ok(!turnParts[1].includes('title="   "'));
  assert.ok(!turnParts[1].includes('Infinity'));
  assert.ok(!turnParts[1].includes('NaN'));
  assert.ok(!turnParts[1].includes('00:00'));

  assert.ok(turnParts[2].includes('turn-badge-act">处置要求</span>'));
  assert.ok(turnParts[2].includes('<span class="turn-evidence-pill is-supplement" title="supp-zero">补录 #1 · 00:00</span>'));
  assert.ok(turnParts[2].includes('<span class="turn-evidence-pill is-main" title="seg-neginf">主会 #14</span>'));
  assert.ok(!turnParts[2].includes('Infinity'));

  // 2) Malformed kind class token ("paragraph hidden") MUST normalize to kind-paragraph (never inject .hidden)
  const malformedKindHtml = renderMinutesBlock({
    kind: 'paragraph hidden',
    text: '边界内容不应被隐藏。',
    evidence: [],
  });
  assert.ok(malformedKindHtml.includes('<div class="minutes-block kind-paragraph">'));
  assert.ok(!malformedKindHtml.includes('kind-paragraph hidden'));
});

test('Q4 getQaReadiness and formatQaReadiness handle ready, faq_only, processing, and missing states', async (t) => {
  const origFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, method: init?.method || 'GET' });
    return new Response(
      JSON.stringify({
        ready: true,
        faq_etag: 'push:abc',
        enabled_faq_count: 4,
        active_doc_count: 2,
        processing_doc_count: 0,
        failed_doc_count: 0,
        detail: 'ready',
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } }
    );
  };
  t.after(() => {
    globalThis.fetch = origFetch;
  });

  const res = await getQaReadiness();
  assert.equal(res.ok, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/qa/readiness');
  assert.equal(calls[0].method, 'GET');

  const readyInfo = formatQaReadiness(res.body);
  assert.equal(readyInfo.cls, 'badge-success');
  assert.equal(readyInfo.label, '知识就绪');
  assert.ok(readyInfo.summary.includes('FAQ 4'));
  assert.ok(readyInfo.summary.includes('生效文档 2'));

  const faqOnlyInfo = formatQaReadiness({
    ready: true,
    faq_etag: 'push:x',
    enabled_faq_count: 3,
    active_doc_count: 0,
    processing_doc_count: 0,
    failed_doc_count: 0,
    detail: 'faq_only',
  });
  assert.equal(faqOnlyInfo.cls, 'badge-warning');
  assert.equal(faqOnlyInfo.label, '仅 FAQ 就绪');

  const procInfo = formatQaReadiness({
    ready: false,
    faq_etag: 'push:x',
    enabled_faq_count: 0,
    active_doc_count: 0,
    processing_doc_count: 2,
    failed_doc_count: 0,
    detail: 'documents_processing',
  });
  assert.equal(procInfo.cls, 'badge-warning');
  assert.ok(procInfo.label.includes('文档解析中 (2)'));

  const missingInfo = formatQaReadiness({
    ready: false,
    faq_etag: null,
    enabled_faq_count: 0,
    active_doc_count: 0,
    processing_doc_count: 0,
    failed_doc_count: 1,
    detail: 'faq_snapshot_missing',
  });
  assert.equal(missingInfo.cls, 'badge-danger');
  assert.ok(missingInfo.label.includes('FAQ 快照缺失'));
});

test('QA-P3-2 proxy envelope 404/502/503 populates res.error and clears stale readiness pill', async (t) => {
  const origFetch = globalThis.fetch;
  const responses = [
    {
      status: 200,
      body: {
        status_code: 200,
        latency_ms: 8,
        response_body: {
          ready: true,
          faq_etag: 'push:ok',
          enabled_faq_count: 2,
          active_doc_count: 1,
          processing_doc_count: 0,
          failed_doc_count: 0,
          detail: 'ready',
        },
      },
    },
    {
      status: 200,
      body: {
        status_code: 503,
        latency_ms: 12,
        response_body: { code: 'SERVICE_UNAVAILABLE', message: '知识问答暂不可用' },
      },
    },
    {
      status: 200,
      body: {
        status_code: 502,
        latency_ms: 9,
        response_body: {},
      },
    },
  ];
  let idx = 0;
  globalThis.fetch = async () => {
    const item = responses[Math.min(idx++, responses.length - 1)];
    return new Response(JSON.stringify(item.body), {
      status: item.status,
      headers: { 'Content-Type': 'application/json' },
    });
  };
  t.after(() => {
    globalThis.fetch = origFetch;
  });

  const okRes = await getQaReadiness();
  assert.equal(okRes.ok, true);
  assert.equal(okRes.error, '');

  const err503 = await getQaReadiness();
  assert.equal(err503.ok, false);
  assert.equal(err503.statusCode, 503);
  assert.equal(err503.error, '知识问答暂不可用');

  const err502 = await getQaReadiness();
  assert.equal(err502.ok, false);
  assert.equal(err502.statusCode, 502);
  assert.equal(err502.error, 'HTTP 502');

  // Verify null readiness clears green badge cleanly back to neutral state.
  const clearedInfo = formatQaReadiness(null);
  assert.equal(clearedInfo.cls, 'badge-muted');
  assert.equal(clearedInfo.label, '状态未获取');

  // Verify qa.mjs source clears state.readiness = null on failed refresh with message/HTTP fallback.
  const fs = await import('node:fs');
  const qaSrc = fs.readFileSync(new URL('./web/qa.mjs', import.meta.url), 'utf8');
  assert.ok(qaSrc.includes('state.readiness = null;'));
  assert.ok(qaSrc.includes('res.body?.message'));
  assert.ok(qaSrc.includes('HTTP ${res.statusCode}'));
});

test('isAudioFilename detects supported offline ASR audio extensions case-insensitively', () => {
  assert.equal(isAudioFilename('meeting.wav'), true);
  assert.equal(isAudioFilename('RECORDING.MP3'), true);
  assert.equal(isAudioFilename('C:\\audio\\briefing.m4a'), true);
  assert.equal(isAudioFilename('/tmp/voice.opus'), true);
  assert.equal(isAudioFilename('clip.aac'), true);

  assert.equal(isAudioFilename('transcript.txt'), false);
  assert.equal(isAudioFilename('asr_result.json'), false);
  assert.equal(isAudioFilename('.wav'), false);
  assert.equal(isAudioFilename('audio.flac'), false);
  assert.equal(isAudioFilename(''), false);
  assert.equal(isAudioFilename(null), false);
});

test('formatAsrStageLabel maps gz-yuyi-asr progress stages to Chinese labels with graceful fallback', () => {
  assert.equal(formatAsrStageLabel('uploading'), '上传音频中');
  assert.equal(formatAsrStageLabel('queued'), '排队等待调度');
  assert.equal(formatAsrStageLabel('preparing_audio'), '音频预处理');
  assert.equal(formatAsrStageLabel('transcribing'), '离线语音转写中');
  assert.equal(formatAsrStageLabel('diarizing_speakers'), '说话人分离中');
  assert.equal(formatAsrStageLabel('assembling_result'), '组装转写结果');
  assert.equal(formatAsrStageLabel('succeeded'), '转写完成');
  assert.equal(formatAsrStageLabel('failed'), '转写失败');
  assert.equal(formatAsrStageLabel('canceled'), '已取消转写');
  assert.equal(formatAsrStageLabel(''), '处理中');
  assert.equal(formatAsrStageLabel(null), '处理中');
  assert.equal(formatAsrStageLabel('custom_stage'), 'custom_stage');
});

test('SOP ASR API helpers call create/poll/cancel endpoints with expected paths and FormData', async (t) => {
  const origFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, method: init?.method || 'GET', body: init?.body });
    if (url === '/api/sop/asr/tasks') {
      return new Response(
        JSON.stringify({ task_id: 42, filename: 'brief.wav', bytes: 128, status: 'processing' }),
        { status: 202, headers: { 'Content-Type': 'application/json' } }
      );
    }
    if (url.startsWith('/api/sop/asr/tasks/42?')) {
      return new Response(
        JSON.stringify({
          task_id: 42,
          status: 'succeeded',
          progress_percent: 100,
          format: 'yuyi_asr',
          count: 1,
          segments: [{ segment_id: 'seg-0005', seq: 5, text: '测试句子', speaker_id: 'Speaker0' }],
          transcript_text: 'Speaker0: 测试句子',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    }
    return new Response(
      JSON.stringify({ task_id: 42, status: 'canceled', canceled: true }),
      { status: 200, headers: { 'Content-Type': 'application/json' } }
    );
  };
  t.after(() => {
    globalThis.fetch = origFetch;
  });

  const file = new Blob(['RIFFfakewav'], { type: 'audio/wav' });
  const created = await createSopAsrTask(file, { startSeq: 5, hotwordId: 'hw-cabin' });
  assert.equal(created.ok, true);
  assert.equal(created.httpStatus, 202);
  assert.equal(created.body.task_id, 42);
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].url, '/api/sop/asr/tasks');
  assert.ok(calls[0].body instanceof FormData);
  assert.equal(calls[0].body.get('start_seq'), '5');
  assert.equal(calls[0].body.get('hotword_id'), 'hw-cabin');

  const polled = await getSopAsrTask(42, { startSeq: 5 });
  assert.equal(polled.ok, true);
  assert.equal(polled.body.status, 'succeeded');
  assert.equal(polled.body.format, 'yuyi_asr');
  assert.equal(calls[1].method, 'GET');
  assert.equal(calls[1].url, '/api/sop/asr/tasks/42?start_seq=5');

  const canceled = await cancelSopAsrTask(42);
  assert.equal(canceled.ok, true);
  assert.equal(canceled.body.canceled, true);
  assert.equal(calls[2].method, 'POST');
  assert.equal(calls[2].url, '/api/sop/asr/tasks/42/cancel');
});

test('buildTargetHeaders forwards X-Target-Asr-Url in both same and custom modes', async () => {
  const { buildTargetHeaders, saveEnvConfig, DEFAULT_ENV } = await import('./web/api.mjs');
  const prev = saveEnvConfig({ ...DEFAULT_ENV, mode: 'same', asrBaseUrl: 'http://192.168.16.105:18080/' });
  try {
    assert.equal(prev.asrBaseUrl, 'http://192.168.16.105:18080');
    const sameHeaders = buildTargetHeaders();
    assert.deepEqual(sameHeaders, { 'X-Target-Asr-Url': 'http://192.168.16.105:18080' });

    const customHeaders = buildTargetHeaders({
      ...DEFAULT_ENV,
      mode: 'custom',
      targetUrl: 'https://192.168.16.69:18117',
      asrBaseUrl: 'http://192.168.16.105:18080',
    });
    assert.equal(customHeaders['X-Target-Url'], 'https://192.168.16.69:18117');
    assert.equal(customHeaders['X-Target-Asr-Url'], 'http://192.168.16.105:18080');
  } finally {
    saveEnvConfig({ ...DEFAULT_ENV });
  }
});

test('initMeetingModule renders Step 1 cleanly with hasAsr=false and hasAsr=true and toggles via setAsrEnabled', async () => {
  const { initMeetingModule } = await import('./web/meeting.mjs');
  const fakeRoot = {
    innerHTML: '',
    isConnected: true,
    addEventListener() {},
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
  const mod = initMeetingModule(fakeRoot, { showToast() {}, hasAsr: false });
  assert.match(fakeRoot.innerHTML, /data-asr-upload="main"/);
  assert.doesNotMatch(fakeRoot.innerHTML, /data-asr-auto-push="main"/);
  mod.setAsrEnabled(true);
  assert.match(fakeRoot.innerHTML, /data-asr-auto-push="main"/);
  assert.match(fakeRoot.innerHTML, /accept="\.wav,\.mp3,\.aac,\.m4a,\.opus"/);
  assert.match(fakeRoot.innerHTML, /data-action="rule-new"/);
  assert.match(fakeRoot.innerHTML, /data-action="rules-reset-default"/);
  mod.destroy();
});

test('sanitizeSopRuleForApi strips prototype-only keys and maps linkedRiskPoint to associatedRiskPoint', () => {
  const base = sanitizeSopRuleForApi({
    id: 'sop-base-01',
    name: ' 职业形象检查 ',
    sopStage: '协作确认',
    itemCategory: '协作确认',
    ruleType: 'base',
    linkedRiskPoint: 'ignored-for-base',
    constraint: '所有航班',
    order: 1,
    updated: '2026-12-11',
    slot: '强制必讲',
    riskLevel: '中',
    coverageMode: 'any',
    recognitionPoints: [{ name: ' 形象 ', description: ' 仪容仪表 ', extraKey: 123 }],
    recognitionPrompt: '提示词',
    source: '测试手册',
    enabled: true,
  });
  assert.deepEqual(Object.keys(base).sort(), [
    'coverageMode',
    'enabled',
    'id',
    'itemCategory',
    'name',
    'recognitionPoints',
    'recognitionPrompt',
    'riskLevel',
    'ruleType',
    'schemaVersion',
    'slot',
    'sopStage',
    'source',
  ]);
  assert.equal('associatedRiskPoint' in base, false);
  assert.deepEqual(base.recognitionPoints, [{ name: '形象', description: '仪容仪表' }]);

  const dyn = sanitizeSopRuleForApi({
    id: 'sop-dyn-09',
    name: '医疗事件动态覆盖',
    sopStage: '安全必讲',
    itemCategory: '特情预警',
    ruleType: 'dynamic',
    linkedRiskPoint: '医疗事件',
    slot: '条件必讲',
    riskLevel: '高',
    coverageMode: 'all',
    recognitionPoints: [{ name: '医疗风险', description: '说明医疗风险' }],
    recognitionPrompt: '',
    source: 'AI-BMS',
    enabled: true,
  });
  assert.equal(dyn.associatedRiskPoint, '医疗事件');
  assert.equal('linkedRiskPoint' in dyn, false);
  assert.equal(dyn.coverageMode, 'all');
  assert.equal(dyn.schemaVersion, 'sop-v3');
});

test('validateSopRuleDraft enforces prototype and SopRule contract constraints', () => {
  const existing = [
    sanitizeSopRuleForApi({
      id: 'sop-base-01',
      name: '职业形象检查',
      sopStage: '协作确认',
      itemCategory: '协作确认',
      ruleType: 'base',
      slot: '强制必讲',
      riskLevel: '中',
      coverageMode: 'any',
      recognitionPoints: [{ name: '形象', description: '确认仪容仪表' }],
      recognitionPrompt: '',
      source: 'docs',
      enabled: true,
    }),
  ];

  assert.equal(generateNextSopRuleId(existing, 'base'), 'sop-custom-01');
  assert.equal(generateNextSopRuleId(existing, 'dynamic'), 'sop-dyn-01');

  // Duplicate name blocked
  const dupName = validateSopRuleDraft({ ...existing[0], id: 'sop-custom-02' }, existing, null);
  assert.equal(dupName.ok, false);
  assert.match(dupName.error, /名称/);

  // Editing self allows keeping same name & id
  const selfEdit = validateSopRuleDraft({ ...existing[0], coverageMode: 'all' }, existing, 'sop-base-01');
  assert.equal(selfEdit.ok, true);
  assert.equal(selfEdit.rule.coverageMode, 'all');

  // Dynamic rule requires associatedRiskPoint
  const missingRisk = validateSopRuleDraft(
    {
      ...existing[0],
      id: 'sop-dyn-01',
      name: '新动态规则',
      ruleType: 'dynamic',
      associatedRiskPoint: '',
    },
    existing,
    null
  );
  assert.equal(missingRisk.ok, false);
  assert.match(missingRisk.error, /关联风险点/);

  // Duplicate point names within same rule blocked
  const dupPoint = validateSopRuleDraft(
    {
      ...existing[0],
      id: 'sop-custom-03',
      name: '重名要点测试',
      recognitionPoints: [
        { name: '同一要点', description: '描述一' },
        { name: '同一要点', description: '描述二' },
      ],
    },
    existing,
    null
  );
  assert.equal(dupPoint.ok, false);
  assert.match(dupPoint.error, /重复/);

  // Half-filled point blocked
  const halfPoint = validateSopRuleDraft(
    {
      ...existing[0],
      id: 'sop-custom-04',
      name: '半填要点测试',
      recognitionPoints: [{ name: '只有名称', description: '' }],
    },
    existing,
    null
  );
  assert.equal(halfPoint.ok, false);
  assert.match(halfPoint.error, /完整填写/);
});

test('filterSopRules filters by query, ruleType, stage, category, and status while preserving original indices', () => {
  const rules = [
    sanitizeSopRuleForApi({
      id: 'sop-base-01',
      name: '职业形象检查',
      sopStage: '协作确认',
      itemCategory: '协作确认',
      ruleType: 'base',
      slot: '强制必讲',
      riskLevel: '中',
      coverageMode: 'any',
      recognitionPoints: [{ name: '飞行装具', description: '手表检查' }],
      enabled: true,
    }),
    sanitizeSopRuleForApi({
      id: 'sop-dyn-01',
      name: '医疗事件动态覆盖',
      sopStage: '安全必讲',
      itemCategory: '特情预警',
      ruleType: 'dynamic',
      associatedRiskPoint: '医疗事件',
      slot: '条件必讲',
      riskLevel: '高',
      coverageMode: 'all',
      recognitionPoints: [{ name: '急救分工', description: 'AED核查' }],
      enabled: false,
    }),
  ];

  const byDyn = filterSopRules(rules, { ruleType: 'dynamic', status: 'false' });
  assert.equal(byDyn.length, 1);
  assert.equal(byDyn[0].index, 1);
  assert.equal(byDyn[0].rule.id, 'sop-dyn-01');

  const byPointQuery = filterSopRules(rules, { query: 'AED' });
  assert.equal(byPointQuery.length, 1);
  assert.equal(byPointQuery[0].index, 1);

  const byStage = filterSopRules(rules, { stage: '协作确认', status: 'true' });
  assert.equal(byStage.length, 1);
  assert.equal(byStage[0].index, 0);
});

test('initMeetingModule renders expanded SOP rule table and prototype-aligned create/edit modal cleanly', async () => {
  const { initMeetingModule } = await import('./web/meeting.mjs');
  const listeners = {};
  const fakeRoot = {
    innerHTML: '',
    isConnected: true,
    addEventListener(type, fn) {
      listeners[type] = fn;
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
  const mod = initMeetingModule(fakeRoot, { showToast() {}, hasAsr: true });
  // Trigger toggle-rules-editor
  await listeners.click({
    target: {
      dataset: {},
      closest() {
        return { dataset: { action: 'toggle-rules-editor' } };
      },
    },
  });
  assert.match(fakeRoot.innerHTML, /sop-filter-bar/);
  assert.match(fakeRoot.innerHTML, /sop-rules-table-wrap/);

  // Trigger rule-new modal
  await listeners.click({
    target: {
      dataset: {},
      closest() {
        return { dataset: { action: 'rule-new' } };
      },
    },
  });
  assert.match(fakeRoot.innerHTML, /id="sop-rule-editor-form"/);
  assert.match(fakeRoot.innerHTML, /data-rule-editor-form="1"/);
  assert.match(fakeRoot.innerHTML, /name="ruleName"/);
  assert.match(fakeRoot.innerHTML, /name="ruleId"/);
  assert.doesNotMatch(fakeRoot.innerHTML, /name="id"/);
  assert.match(fakeRoot.innerHTML, /data-rule-modal-action="save"/);
  assert.match(fakeRoot.innerHTML, /新增 SOP 规则/);
  assert.match(fakeRoot.innerHTML, /data-rule-points-list/);
  assert.match(fakeRoot.innerHTML, /name="coverageMode"/);
  assert.match(fakeRoot.innerHTML, /name="recognitionPrompt"/);

  // Verify saving via submit event works even when form.id is not checked directly
  const fakeFields = {
    '[name="ruleId"]': { value: 'sop-dyn-09' },
    '[name="ruleName"]': { value: '单元测试新增规则' },
    '[name="sopStage"]': { value: '安全必讲' },
    '[name="itemCategory"]': { value: '特情预警' },
    '[name="ruleType"]': { value: 'dynamic' },
    '[name="associatedRiskPointSelect"]': { value: '__custom__' },
    '[name="associatedRiskPointCustom"]': { value: '自定义风险测试' },
    '[name="slot"]': { value: '条件必讲' },
    '[name="riskLevel"]': { value: '高' },
    '[name="coverageMode"]': { value: 'all' },
    '[name="recognitionPrompt"]': { value: '测试边界' },
    '[name="source"]': { value: '单测' },
    '[name="enabled"]': { checked: true },
    '#sop-rule-form-error': { textContent: '', classList: { remove() {} } },
  };
  const fakePointRow = {
    querySelector(sel) {
      if (sel === '[name="pointName"]') return { value: '测试要点' };
      if (sel === '[name="pointDescription"]') return { value: '测试要点描述' };
      return null;
    },
  };
  const fakeForm = {
    id: { tagName: 'INPUT' }, // simulates HTMLFormElement named-property shadowing
    dataset: { ruleEditorForm: '1' },
    querySelector(sel) {
      return fakeFields[sel] || null;
    },
    querySelectorAll(sel) {
      return sel === '.sop-point-row' ? [fakePointRow] : [];
    },
  };
  let prevented = false;
  listeners.submit({
    target: fakeForm,
    preventDefault() {
      prevented = true;
    },
  });
  assert.equal(prevented, true);
  assert.doesNotMatch(fakeRoot.innerHTML, /id="sop-rule-editor-form"/);
  assert.match(fakeRoot.innerHTML, /单元测试新增规则/);
  assert.match(fakeRoot.innerHTML, /自定义风险测试/);
  assert.match(fakeRoot.innerHTML, /已自定义/);
  mod.destroy();
});

test('v2.1.2 security: api.mjs keeps tokens memory-only, strips localStorage tokens, and clears on logout/401', async (t) => {
  const { clearTargetTokens, getEnvConfig, loadEnvConfig, logout, saveEnvConfig, getSopPresets } = await import('./web/api.mjs');
  const fs = await import('node:fs');
  const origStorage = globalThis.localStorage;
  const origFetch = globalThis.fetch;
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
  globalThis.fetch = async (url) => {
    if (url === '/api/sop/presets') {
      return new Response(JSON.stringify({ code: 'CONSOLE_AUTH_REQUIRED', message: 'auth required' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };
  t.after(() => {
    globalThis.localStorage = origStorage;
    globalThis.fetch = origFetch;
    saveEnvConfig(DEFAULT_ENV);
    clearTargetTokens();
  });

  // 1. saveEnvConfig stores tokens in memory ONLY, never in localStorage
  saveEnvConfig({
    mode: 'custom',
    targetUrl: 'https://192.168.16.69:18117',
    sopToken: 'mem-sop-secret',
    qaToken: 'mem-qa-secret',
    riskToken: 'mem-risk-secret',
    verifyTls: true,
    asrBaseUrl: 'http://192.168.16.105:18080',
  });
  const mem = getEnvConfig();
  assert.equal(mem.sopToken, 'mem-sop-secret');
  assert.equal(mem.qaToken, 'mem-qa-secret');
  assert.equal(mem.riskToken, 'mem-risk-secret');

  const rawSaved = store.get('nanhang_console_env_v1');
  assert.ok(rawSaved);
  const parsedSaved = JSON.parse(rawSaved);
  assert.equal('sopToken' in parsedSaved, false);
  assert.equal('qaToken' in parsedSaved, false);
  assert.equal('riskToken' in parsedSaved, false);
  assert.equal(rawSaved.includes('mem-sop-secret'), false);
  assert.equal(rawSaved.includes('mem-qa-secret'), false);
  assert.equal(rawSaved.includes('mem-risk-secret'), false);

  // 2. loadEnvConfig ignores any legacy tokens in localStorage
  store.set(
    'nanhang_console_env_v1',
    JSON.stringify({
      mode: 'custom',
      targetUrl: 'https://192.168.16.69:18117',
      sopToken: 'legacy-leaked-sop',
      qaToken: 'legacy-leaked-qa',
      riskToken: 'legacy-leaked-risk',
    })
  );
  const loaded = loadEnvConfig();
  assert.equal(loaded.sopToken, '');
  assert.equal(loaded.qaToken, '');
  assert.equal(loaded.riskToken, '');

  // 3. logout() clears in-memory tokens
  await logout();
  assert.equal(getEnvConfig().sopToken, '');
  assert.equal(getEnvConfig().qaToken, '');
  assert.equal(getEnvConfig().riskToken, '');

  // 4. 401 CONSOLE_AUTH_REQUIRED clears in-memory tokens
  saveEnvConfig({
    mode: 'custom',
    targetUrl: 'https://192.168.16.69:18117',
    sopToken: 'expiring-sop',
    qaToken: 'expiring-qa',
    riskToken: 'expiring-risk',
    verifyTls: true,
  });
  await getSopPresets();
  assert.equal(getEnvConfig().sopToken, '');
  assert.equal(getEnvConfig().qaToken, '');
  assert.equal(getEnvConfig().riskToken, '');

  // 5. Prototype-pollution safe Object.hasOwn guards present in app.mjs and qa.mjs
  const appSrc = fs.readFileSync(new URL('./web/app.mjs', import.meta.url), 'utf8');
  const qaSrc = fs.readFileSync(new URL('./web/qa.mjs', import.meta.url), 'utf8');
  assert.ok(appSrc.includes('Object.hasOwn(statusMap, item.status)'));
  assert.ok(qaSrc.includes('Object.hasOwn(STATUS_LABELS, done.status)'));
});
