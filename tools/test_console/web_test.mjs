import test from 'node:test';
import assert from 'node:assert/strict';

import {
  computeSopStats,
  escapeHtml,
  generateUuidV4,
  nextVersion,
  parseFaqBatchInput,
  parseSseChunk,
  renderRichTextSafe,
  splitWaveIntoBatches,
} from './web/utils.mjs';
import { buildTargetHeaders } from './web/api.mjs';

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
