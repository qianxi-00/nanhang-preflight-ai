"""Render private acceptance reports from verified callbacks and read-only task metrics."""
import argparse
import json
from pathlib import Path


def md(value):
    return str(value).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('|', '&#124;').replace('\n', ' ')


def cite(ref):
    phase = '主会' if ref['phase'] == 'main' else '补录'
    return f"{phase}第 {ref['seq']} 段「{md(ref['quote'])}」"


def render(report, metrics):
    assert report['completed']
    stages = report['stages']
    minutes = stages['minutes.final']['result']['minutes']
    coverage = stages['minutes.final']['result']['final_sop_coverage']
    lines = [f"# {md(minutes['title'])}", '', f"会议 `{report['meeting_id']}`，实际业务路径 {report['taken']}。", '',
             '主会使用获准的原始确认转写。路径 C 的补录使用 5 分钟人工合成发言。以下正文和引文来自同场纪要成功回调。', '',
             '| 回调 | 顺序号 | 审至段号 | 规则覆盖 | 模型调用 | 执行耗时 | 任务创建至接收端持久化 |',
             '|---|---:|---:|---:|---:|---:|---:|']
    for row in report['events']:
        evt = row['event']
        task = evt['task']
        assert task['status'] == 'succeeded'
        result = task['result']['final_sop_coverage'] if evt['event_type'] == 'minutes.final' else task['result']
        count = result['covered_rule_count']
        metric = metrics[task['task_id']]
        elapsed = row['received_at'] - metric['created_at']
        lines.append(f"| `{evt['event_type']}` | {evt['event_seq']} | {result['through_seq']} | {count}/13 | "
                     f"{metric['calls']} | {task['processing_duration_ms']/1000:.3f} 秒 | {elapsed:.3f} 秒 |")
    for section, heading in [('sections', '主会内容'), ('supplement_sections', '补录内容')]:
        if minutes[section]:
            lines.extend(['', f'## {heading}'])
        for group in minutes[section]:
            lines.extend(['', f"### {md(group['sop_stage'])}"])
            for topic in group['topics']:
                lines.extend(['', f"#### {md(topic['topic'])}"])
                for block in topic['blocks']:
                    if block.get('title'):
                        lines.extend(['', f"**{md(block['title'])}**"])
                    if block.get('text'):
                        lines.extend(['', md(block['text'])])
                    for turn in block.get('turns') or []:
                        role = {'question':'问','answer':'答','statement':'发言'}[turn['role']]
                        lines.extend(['', f"- {role}　{md(turn['text'])}（{'、'.join(map(cite,turn['evidence']))}）"])
                    lines.extend(['', *[f'- 来源　{cite(ref)}' for ref in block['evidence']]])
    lines.extend(['', '## 终审遗漏', ''])
    for rule in coverage['rules']:
        if rule['status'] == 'uncovered':
            lines.append(f"- {md(rule['rule_name'])}　{md('、'.join(rule['missing_points']))}")
    if not coverage['omitted_rule_ids']:
        lines.append('全部规则已覆盖。')
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('metrics', type=Path)
    args = parser.parse_args()
    rows = json.loads(args.metrics.read_text(encoding='utf8'))
    metrics = {r['id']: r for r in rows}
    for capture in sorted(args.directory.glob('v08-*.json')):
        data = json.loads(capture.read_text(encoding='utf8'))
        if data.get('completed'):
            capture.with_suffix('.md').write_text(render(data, metrics), encoding='utf8')
            print(data['meeting_id'], data['taken'], len(data['events']))
