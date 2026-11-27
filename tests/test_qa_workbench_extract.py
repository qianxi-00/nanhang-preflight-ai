import pytest

from preflight_ai.modules.qa.turns import _Answer, _FaqMatch, _Rewrite
from tools.qa_workbench.extract import answer


def draft(question, *chunks):
    evidence = [{'chunk_id': f'sample/v1/{n}', 'quote': text} for n, text in enumerate(chunks, 1)]
    return answer('answer', {'question': question, 'history': [], 'evidence': evidence}, _Answer)


def test_selects_complete_definition_over_contents_and_preserves_literal_wrapping():
    definition = '回纹是指线条沿边缘折返，\n  形成首尾相连的纹样。'
    result = draft('请问回纹 是什么？', '目 录\n1.1 回纹……3\n1.2 云纹……4',
                   '取样说明另见附录。' + definition + '样布用完后请放回。')
    assert [p.model_dump() for p in result.paragraphs] == [
        {'text': definition, 'citations': [{'chunk_id': 'sample/v1/2', 'quote': definition}]}]
    assert result.uncovered == []


def test_numbered_definition_with_pdf_spacing_beats_heading_and_incidental_mention():
    definition = '返潮\u00a0指数 是 指材料在指定湿度下每小时增加\n的质量占初始质量的百分比。'
    result = draft('返潮指数 是什么',
                   '4 返潮指数\n4.1 基本概念\n湿度是指空气中水蒸气的含量。',
                   '报告列出了返潮指数，并说明了样本的来源。\n- 4.1.2.7 ' + definition + '\n- 4.1.2.8 其他量。')
    assert [(p.text, p.citations[0].chunk_id, p.citations[0].quote) for p in result.paragraphs] == [
        (definition, 'sample/v1/2', definition)]


def test_other_turn_operations_use_strict_schemas_without_guessing_equivalence():
    payload = {'question': '匣纹是什么？', 'history': [{'question': '星纹', 'answer': '合成历史。'}]}
    faq = answer('faq_match', dict(payload, candidates=[{'faq_id': 'star', 'question': '星纹是什么？'}]), _FaqMatch)
    assert faq.faq_id is None
    assert answer('rewrite', payload, _Rewrite).query == '匣纹'
    assert answer('rewrite', dict(payload, question='它能保存多久？'), _Rewrite).query == '它能保存多久？'


@pytest.mark.parametrize('question, text', [
    ('银栅是什么？', '3.1 银栅……12\n银纹是指颜色呈银色的纹路。'),
    ('银栅是什么？', '银栅是否存在分歧，目前仍在讨论。'),
    ('银栅是什么？', '银栅是本章要讨论的第四个术语。'),
    ('银栅的取样周期是什么？', '银栅是指沿图样排列的银色细线。'),
    ('银栅是什么？', '银栅是指以特定间距排列的'),
    ('银栅是什么？', '银栅是指以特定间距排列的\n\n5.4 云纹是指呈云朵形状的图案。'),
    ('银栅是什么？', '银栅是指由两种形状组成的样式[1]。'),
])
def test_abstains_when_candidates_do_not_supply_a_usable_answer(question, text):
    result = draft(question, text)
    assert result.paragraphs == []
    assert result.uncovered == []


def test_definition_keeps_applicability_and_immediate_exclusion_in_same_excerpt():
    definition = '在本次测量中，\n回折率定义为折返线段占总长度的比例。不包括起点的引线。'
    result = draft('什么是回折率？', '样本编号见前页。' + definition + '仪器应当定期校准。')
    assert [p.text for p in result.paragraphs] == [definition]
    assert result.paragraphs[0].citations[0].quote == definition


def test_prefers_explicit_definition_over_generic_classification_and_pointer():
    definition = '“侧环”是指套在主轴侧面用于定位的圆环。'
    result = draft('侧环是什么意思？', '侧环是一种部件。', '侧环定义为下文所述。', definition)
    assert [p.text for p in result.paragraphs] == [definition]
    assert result.paragraphs[0].citations[0].chunk_id == 'sample/v1/3'


def test_does_not_infer_an_antecedent_or_use_history_as_evidence():
    result = answer('answer', {'question': '它是什么？',
                              'history': [{'question': '侧环是什么？', 'answer': '这是合成术语。'}],
                              'evidence': [{'chunk_id': 'unrelated', 'quote': '它是指金属构成的框架。'}]}, _Answer)
    assert result.paragraphs == []


@pytest.mark.parametrize('question, sentence', [
    ('样本存放在哪里？', '样本存放在三楼的恒温柜内。'),
    ('样本由谁复核？', '样本由当日记录员复核。'),
])
def test_plain_text_fact_requires_both_subject_and_requested_relation(question, sentence):
    other = '样本是指用于测量的一组材料。标签存放在侧柜内。标签由管理员复核。'
    assert draft(question, other).paragraphs == []
    result = draft(question, other, '手册说明。' + sentence + '标签另行登记。')
    assert [p.model_dump() for p in result.paragraphs] == [
        {'text': sentence, 'citations': [{'chunk_id': 'sample/v1/2', 'quote': sentence}]}]


@pytest.mark.parametrize('question, text', [
    ('样本存放在哪里？', '样本存放在哪里目前仍未确定。'),
    ('样本由谁复核？', '样本由谁复核仍待确认。'),
    ('样本由谁复核？', '样本由管理员运走，次日复核。'),
])
def test_fact_question_requires_a_concrete_value_for_the_requested_relation(question, text):
    assert draft(question, text).paragraphs == []


@pytest.mark.parametrize('question, quote, distractor', [
    ('每盒最多配发多少枚蓝签？', '每盒最多配发三枚蓝签。', '每盒至少配发五枚绿签。'),
    ('样签需要保存多久？', '样签需要保存至少30天。', '样签需要保存两份。'),
    ('样签最多保存几个月？', '样签最多保存六个月。', '样签最多保存6天。'),
    ('试件何时归档？', '试件应在复核当天归档。', '试件应在西区归档。'),
])
def test_quantity_and_time_must_fill_the_requested_slot(question, quote, distractor):
    assert draft(question, distractor).paragraphs == []
    result = draft(question, distractor, '登记办法见前页。' + quote)
    assert [(p.text, p.citations[0].chunk_id) for p in result.paragraphs] == [(quote, 'sample/v1/2')]


@pytest.mark.parametrize('question, quote, distractor', [
    ('如何校准量环？', '校准量环时，先装上基准圈。然后调节标尺，直到两道刻线对齐。仅在室内执行。',
     '校准量环时，请参见第三章。'),
    ('样签盒怎样清洁？', '样签盒的清洁方法是先擦去浮尘，再用干布擦净。', '样签盒的清洁方法尚未确定。'),
    ('装订包包含哪些材料？', '装订包包含以下材料：封面、隔页和背板。', '装订包包含多种材料，详见附录。'),
    ('装订包有哪些配件？', '装订包的配件包括压条和封套。', '装订包的工具包括剪刀和直尺。'),
])
def test_procedure_or_list_requires_operative_content(question, quote, distractor):
    assert draft(question, distractor).paragraphs == []
    result = draft(question, distractor, quote + '收据应另行登记。')
    assert [(p.text, p.citations[0].quote) for p in result.paragraphs] == [(quote, quote)]


def test_exact_labeled_question_and_answer_handles_arbitrary_intent_and_qualifiers():
    question = '夹具为何需要涂蜡？'
    quote = '蜡层可减少面板之间的磨损。仅在干燥条件下使用。'
    text = '问：夹具为何需要涂油？\n答：这样可以减缓锈蚀。\n问：' + question + '\n答：' + quote + '\n问：蜡层有效吗？\n答：还在测试。'
    result = draft(question, text)
    assert [(p.text, p.citations[0].quote) for p in result.paragraphs] == [(quote, quote)]
    assert draft('夹具为何需要上漆？', text).paragraphs == []


def test_keeps_all_locally_numbered_steps_and_abstains_on_a_truncated_last_step():
    quote = '校准量环的步骤如下：\n1. 装上基准圈。\n2. 对齐刻线。\n3. 固定指针。'
    question = '如何校准量环？'
    result = draft(question, quote + '\n其他事项另见附录。')
    assert [(p.text, p.citations[0].quote) for p in result.paragraphs] == [(quote, quote)]
    assert draft(question, quote[:-1]).paragraphs == []


@pytest.mark.parametrize('question, quote', [
    ('样签的保存期限是多少天？', '如果温度低于十度，\n样签的保存期限为30天。'),
    ('入盒清单包括哪些内容？', '入盒清单包括夹页、衬纸和贴签。'),
])
def test_common_linguistic_variants_keep_substantive_query_constraints(question, quote):
    result = draft(question, quote)
    assert [p.text for p in result.paragraphs] == [quote]
