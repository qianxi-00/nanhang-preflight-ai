import pytest

from preflight_ai.modules.meeting_minutes.v07 import generate
from test_sop_v07_minutes import (
    Replay, candidate, data, paragraph, qa, ref, rendered_paragraph, rendered_turn, rule, source, source_ref, topic, turn,
)


@pytest.mark.parametrize('misuse', ['answer', 'paragraph', 'unrelated_block_citation'])
def test_repair_carries_unanswered_question_only_as_a_dialogue_anchor(misuse):
    question = source('main', 1, '谁负责整理清单？')
    target = source('main', 10, '清单已发到协作群。')
    other_question = source('main', 2, '谁负责打印清单？')
    sources = [question, other_question, *(source('main', seq, f'合成占位{seq}。') for seq in range(3, 10)), target]
    work = data([rule('checklist', '清单协作')], sources,
                claims={('checklist', '确认'): [target]}, origins={'checklist': 'main'})
    title = '清单整理'
    initial = [qa(title, [turn('question', question)]), qa('清单打印', [turn('question', other_question)])]
    fabricated = '三号位负责整理清单。'
    fake_answer = qa(title, [turn('question', question), turn('answer', question, fabricated)])
    fake_answer['evidence'].append(source_ref(target))
    fake_paragraph = {**paragraph(question, fabricated), 'evidence': [source_ref(question), source_ref(target)]}
    unrelated_citation = qa(title, [turn('question', question)])
    unrelated_citation['evidence'] += [source_ref(other_question), source_ref(target)]
    invalid = {'answer': fake_answer, 'paragraph': fake_paragraph, 'unrelated_block_citation': unrelated_citation}

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('checklist', 'question', s) for s in (question, other_question)]
                    + [candidate('checklist', 'statement', target)]}
        if '/repair/' in key:
            assert payload['locations'] == [source_ref(target)]
            assert [part['seq'] for part in payload['segments']] == [9, 10]
            assert [line['evidence'] for line in payload['prior_questions']] == [[ref(question)], [ref(other_question)]]
            proposal = [invalid[misuse]] if '/repair/1/' in key else []
            return {'blocks': [*proposal, paragraph(target)]}
        return {'blocks': initial}

    result = generate(runtime=Replay(respond), **work)
    question_block, other_block, statement = topic(result['sections'], 'checklist')['blocks']
    assert question_block['turns'] == [rendered_turn('question', question)]
    assert question_block['evidence'] == [ref(question)]
    assert other_block['turns'] == [rendered_turn('question', other_question)]
    assert statement == rendered_paragraph(target)
