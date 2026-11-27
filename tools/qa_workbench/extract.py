"""Extract directly stated definitions and facts from the current turn's evidence."""

import re


# A line wrap may occur in the middle of a Chinese word. A paragraph break or a
# new numbered item, however, must never finish the preceding item's sentence.
_ITEM_BREAK = re.compile(r'\n\s*\n|\n(?=[ \t]*(?:[-•]\s|\d+(?:[.．]\d+)+\s))')
_ITEM_PREFIX = r'(?:[-•]\s*)?(?:\d+(?:[.．]\d+)*\s+)?'
_SCOPE = r'(?:(?:仅在|在|对于|当|如果|若|除非|一旦)[^。！？!?，,\n]+[，,]\s*)?'
_SENTENCE = r'[^。！？!?]+。[”’」』]*'
_QUALIFIER = r'(?:不包括|不包含|不适用|但|仅在|仅当|除外|然后|随后|最后|接着)'


def _spaced(text):
    return r'\s*'.join(re.escape(ch) for ch in text if not ch.isspace())


_DEFINITION_PREDICATES = (('是指', '系指', '指的是', '定义为', '意为'), ('是一种', '是一类'))
_POINTER = re.compile(r'^(?:上文|下文|上述|前述|参见|详见|请参阅|见附录|见图|见表)')
_REFERENT = re.compile(r'^(?:它|它们|这|那|这个|那个|上述|前述)$')


def _topic(question):
    text = question.removeprefix('请问').strip(' \t？?，,')
    if text.startswith(('什么是', '什么叫')):
        return text[3:].strip()
    for suffix in ('的定义是什么', '的含义是什么', '是什么意思', '是什么', '指什么'):
        if text.endswith(suffix):
            return text.removesuffix(suffix).strip()
    return ''


def _definition_rules(topic):
    if not re.fullmatch(r'[\w\s-]+', topic) or _REFERENT.fullmatch(topic):
        return
    subject = rf'[“「『]?{_spaced(topic)}[”」』]?\s*'
    for predicates in _DEFINITION_PREDICATES:
        verb = '|'.join(map(_spaced, predicates))
        yield subject + rf'(?:{verb})\s*(?P<value>[^。！？!?]+)'


_NUMBER = r'(?:至少|最多|约|不少于|不超过|大约)?\s*(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+)'
_DURATION = _NUMBER + r'\s*(?:个?月|年|周|天|日|小时|分钟|秒钟?)'
_TIME = (r'(?:应|须|可|将)?(?:在|于)?[\w -]{0,20}?(?:当天|当日|次日|次月|之[前后]|结束后|开始前|'
         + _NUMBER + r'[年月日时点])')
# Every visible numbered item must have a sentence terminator, including the last.
_BULLET = r'\r?\n[ \t]*\d+[.、)][ \t]*'
_NUMBERED_ITEMS = rf'(?P<value>(?:{_BULLET}[^\r\n]+。)*{_BULLET}[^\r\n。]+)'
_FACT_SLOTS = (
    (r'([\w-]+在)(?:哪里|哪儿|何处)()', r'[\w\s-]+?'),
    (r'([\w-]+由)谁([\w-]+)', r'[\w\s-]+?'),
    (r'([\w-]+?)(?:多少|几)([\w-]*)', _NUMBER),
    (r'([\w-]+?)(?:多久|多长时间)()', _DURATION),
    (r'([\w-]+?)(?:何时|什么时候)([\w-]+)', _TIME),
)


def _fact_rules(question):
    # Only substitute the interrogative. Keep the rest of the relation literal,
    # including quantities, units, objects and restrictive words in the question.
    text = ''.join(question.removeprefix('请问').strip('？?，, ').split())
    for grammar, value in _FACT_SLOTS:
        match = re.fullmatch(grammar, text)
        if match:
            left, right = match.groups()
            if not _REFERENT.fullmatch(left.rstrip('在由')):
                label = _spaced(left[:-1]) + r'\s*(?:是|为|[：:])' if left.endswith('是') else _spaced(left)
                yield label + rf'\s*(?P<value>{value})\s*' + _spaced(right)


    method = re.fullmatch(r'([\w-]*?)(?:如何|怎么|怎样)([\w-]+)', text)
    if method:
        subject, action = map(_spaced, method.groups())
        steps = r'(?P<value>(?:先|首先|用|使用|通过|将|把|应当|须)[^。！？!?]+)'
        label = subject + r'\s*(?:的\s*)?' + action + r'\s*(?:的\s*)?(?:方法|步骤)'
        yield label + r'(?:如下)?[：:]' + _NUMBERED_ITEMS
        yield label + r'(?:是|为|如下[：:])\s*' + steps
        yield subject + r'\s*' + action + r'\s*时[，,]\s*' + steps

    inventory = re.fullmatch(r'([\w-]+?)(包含|包括|有)哪些([\w-]*)', text)
    if inventory:
        subject, _, field = map(_spaced, inventory.groups())
        # An explicit enumeration distinguishes actual items from a cross-reference.
        items = r'(?P<value>[^。！？!?：:]+(?:、|和|及|与|；)[^。！？!?：:]+)'
        if field:
            yield subject + r'\s*(?:的\s*)?' + field + r'\s*(?:包括|包含|有)\s*' + items
            yield subject + r'\s*(?:包括|包含|有)\s*(?:以下|下列)\s*' + field + r'\s*[：:]\s*' + items
        if inventory.group(3) in ('', '内容', '项目', '部分'):
            yield subject + r'\s*(?:包括|包含|有)\s*' + items


def _labeled_answer(question, evidence):
    # A verbatim Q/A pair can establish the relation even for question forms we
    # do not parse. The next labeled question or blank line ends the answer.
    topic = question.removeprefix('请问').strip('？?，, ')
    if not topic:
        return None
    rule = re.compile(r'^[ \t]*(?:问|问题|Q)[：:][ \t]*' + _spaced(topic)
                      + r'[ \t]*[？?]?[ \t]*\r?\n[ \t]*(?:答|答案|A)[：:][ \t]*(?P<quote>.*?)'
                        r'(?=\r?\n[ \t]*(?:(?:问|问题|Q)[：:]|\r?\n)|\Z)', re.I | re.M | re.S)
    for entry in evidence:
        for match in rule.finditer(entry['quote']):
            quote = match['quote'].strip()
            if re.fullmatch(r'.+[。！!][”」』]?', quote, re.S) and not _POINTER.match(quote):
                if not re.search(r'\[\s*[0-9]+\s*\]', quote):
                    return {'text': quote, 'citations': [{'chunk_id': entry['chunk_id'], 'quote': quote}]}
    return None


def _excerpt(rules, evidence):
    items = [(entry['chunk_id'], item) for entry in evidence for item in _ITEM_BREAK.split(entry['quote'])]
    for rule in rules:
        pattern = re.compile(r'(?:^|(?<=[。！？]))\s*' + _ITEM_PREFIX
                             + rf'(?P<quote>{_SCOPE}{rule}。[”’」』]*(?:\s*{_QUALIFIER}{_SENTENCE})*)',
                             re.MULTILINE | re.IGNORECASE)
        for chunk_id, item in items:
            for match in pattern.finditer(item):
                quote = match['quote']
                if re.match(_BULLET, item[match.end():]):
                    continue  # Could not include the complete list.
                value = ''.join(match['value'].split())
                # Turns reserves bracketed numbers for its own source references.
                if not re.search(r'\w', value) or _POINTER.match(value) or re.search(r'哪里|何处|哪儿|谁|是否', value):
                    continue
                if not re.search(r'\[\s*[0-9]+\s*\]', quote):
                    return {'text': quote, 'citations': [{'chunk_id': chunk_id, 'quote': quote}]}
    return None


def answer(operation, payload, schema):
    if operation == 'faq_match':
        # Turns has already handled unique exact FAQ matches.
        return schema(faq_id=None)
    question = payload['question'].strip()
    topic = _topic(question)
    if operation == 'rewrite':
        return schema(query=topic or question)
    if operation != 'answer':
        raise ValueError('unknown workbench model operation')
    rules = _definition_rules(topic) if topic else _fact_rules(question)
    evidence = payload['evidence']
    excerpt = _labeled_answer(question, evidence) or _excerpt(rules, evidence)
    return schema(paragraphs=[excerpt] if excerpt else [], uncovered=[])
