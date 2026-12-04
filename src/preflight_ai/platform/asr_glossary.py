from __future__ import annotations

DEFAULT_ASR_GLOSSARY: dict[str, str] = {
    '九测': '酒测',
    '淡美客舱': '大美客舱',
    '淡美值仓': '大美客舱',
    '淡美值舱': '大美客舱',
    '咱们客舱': '大美客舱',
    '新HOP': '新SOP',
    '新H O P': '新SOP',
    'HOP': 'SOP',
    'H O P': 'SOP',
    '帕斯': 'PSI（若上下文为氧气瓶等压力标准）',
    '怕是': 'PSI（若上下文为氧气瓶压力标准，如750 PSI）',
    '五格': '五个（若上下文为氧气瓶等设备数量或放行标准）',
    '木油瓶': '灭火瓶',
    '没有瓶': '灭火瓶',
    '水密瓶': '水灭火瓶',
    '电波': '颠簸',
    '呼万灵': '呼唤铃',
    '特琴': '特情',
    '正照': '证照',
    '资料香': '资料箱',
    '布设水撤': '无准备水撤',
    '身新健康': '身心健康',
    '行延合规': '航延合规',
    '成务长': '乘务长',
    '确任': '确认',
    '30R': '32R（若上下文为32R/A320neo系列机型）',
    '三R': '32R（若上下文为32R/A320neo系列机型）',
}


def merged_asr_glossary(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Merge default cabin ASR homophone glossary with optional project overrides."""
    merged = dict(DEFAULT_ASR_GLOSSARY)
    if extra:
        for raw_key, raw_value in extra.items():
            key = str(raw_key).strip()
            value = str(raw_value).strip()
            if key and value:
                merged[key] = value
    return merged


def format_asr_glossary_prompt(extra: dict[str, str] | None = None) -> str:
    """Format a concise Chinese prompt block for ASR homophone normalization."""
    glossary = merged_asr_glossary(extra)
    pairs = '、'.join(f'「{wrong}」→「{correct}」' for wrong, correct in glossary.items())
    return (
        '【客舱语音转写（ASR）常见同音误识别词表】\n'
        f'结合航前协作上下文理解以下常见 ASR 同音/近音误识别，并在生成的说明、结论、纪要正文与行动项中使用标准民航术语：{pairs}。\n'
        '规则：\n'
        '1. 仅在上下文语义一致时按词表理解并规范化表述；遇到明显语音失真、乱码或无意义音节时应保守处理，严禁臆造专业术语或补充未提及事实。\n'
        '2. 所有原话引证字段（如 evidence.quote）必须严格原样摘录自输入 segments[].text，不得替改正文或改写原话。'
    )
