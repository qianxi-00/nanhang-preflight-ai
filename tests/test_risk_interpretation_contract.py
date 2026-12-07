import json
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from preflight_ai.contracts.risk_interpretation import (
    FlightContext,
    RiskErrorCode,
    RiskFactorInput,
    RiskInterpretRequest,
    RiskInterpretResponse,
    RiskProblem,
    RiskRuleContext,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = REPO_ROOT / 'docs' / 'modules' / 'risk_interpretation' / 'openapi.json'


def _load_openapi() -> dict:
    return json.loads(OPENAPI_PATH.read_text(encoding='utf-8'))


def test_openapi_examples_validate_against_pydantic_contracts():
    spec = _load_openapi()
    post_op = spec['paths']['/api/v1/risk/interpret']['post']

    req_examples = post_op['requestBody']['content']['application/json']['examples']
    assert len(req_examples) >= 4
    for name, item in req_examples.items():
        parsed = RiskInterpretRequest.model_validate(item['value'])
        assert parsed.flight.flight_no
        assert parsed.factors, f'request example {name} must contain factors'

    resp_examples = post_op['responses']['200']['content']['application/json']['examples']
    assert len(resp_examples) >= 3
    for name, item in resp_examples.items():
        parsed = RiskInterpretResponse.model_validate(item['value'])
        assert parsed.risk_summary.strip(), f'response example {name} must have risk_summary'
        assert 1 <= len(parsed.briefing_points) <= 8

    for resp_name, resp_def in spec['components']['responses'].items():
        content = resp_def['content']['application/json']
        if 'example' in content:
            RiskProblem.model_validate(content['example'])
        for example in content.get('examples', {}).values():
            RiskProblem.model_validate(example['value'])


def test_problem_error_codes_match_openapi_enum():
    spec = _load_openapi()
    openapi_codes = set(spec['components']['schemas']['Problem']['properties']['code']['enum'])
    contract_codes = set(get_args(RiskErrorCode))
    assert contract_codes == openapi_codes


def test_flight_context_allows_extra_fields_while_other_models_forbid():
    flight = FlightContext.model_validate(
        {
            'flight_no': 'SYN1203',
            'flight_date': '2026-12-07',
            'custom_route_tag': 'INTL-EAST',
            'crew_count': 12,
        }
    )
    assert flight.flight_no == 'SYN1203'
    assert flight.model_dump()['custom_route_tag'] == 'INTL-EAST'

    with pytest.raises(ValidationError):
        RiskRuleContext.model_validate(
            {
                'rule_id': 'r1',
                'rule_name': '测试规则',
                'ai_prompt': '写明风险点。',
                'unknown_field': 'x',
            }
        )

    with pytest.raises(ValidationError):
        RiskFactorInput.model_validate(
            {
                'factor_name': '环境风险',
                'source_data': {'降雨量_mm': 4.2},
                'unexpected': True,
            }
        )

    with pytest.raises(ValidationError):
        RiskInterpretRequest.model_validate(
            {
                'flight': {'flight_no': 'SYN1203', 'flight_date': '2026-12-07'},
                'rule': {'rule_id': 'r1', 'rule_name': '测试', 'ai_prompt': '说明风险。'},
                'factors': [{'factor_name': '环境', 'source_data': {'降雨量_mm': 4.2}}],
                'extra_top': 1,
            }
        )


def test_factor_code_optional_and_source_data_non_empty_dict_or_list():
    req_dict = RiskInterpretRequest.model_validate(
        {
            'flight': {'flight_no': 'SYN1203', 'flight_date': '2026-12-07'},
            'rule': {'rule_id': 'r1', 'rule_name': '测试', 'ai_prompt': '说明风险。'},
            'factors': [{'factor_name': '单值因子', 'source_data': {'温差_摄氏度': 15}}],
        }
    )
    assert req_dict.factors[0].factor_code is None

    req_list = RiskInterpretRequest.model_validate(
        {
            'flight': {'flight_no': 'SYN1203', 'flight_date': '2026-12-07'},
            'rule': {'rule_id': 'r2', 'rule_name': '测试', 'ai_prompt': '说明风险。'},
            'factors': [
                {
                    'factor_code': None,
                    'factor_name': '列表因子',
                    'source_data': [{'座位号': '61C', '类别': '无陪儿童'}],
                }
            ],
        }
    )
    assert isinstance(req_list.factors[0].source_data, list)

    for bad_source in ({}, [], '', 'text', 123, None):
        with pytest.raises(ValidationError):
            RiskFactorInput.model_validate({'factor_name': '坏数据', 'source_data': bad_source})


@pytest.mark.parametrize(
    'bad_payload',
    [
        # invalid calendar date
        {
            'flight': {'flight_no': 'SYN1203', 'flight_date': '2026-02-30'},
            'rule': {'rule_id': 'r1', 'rule_name': '测试', 'ai_prompt': '说明风险。'},
            'factors': [{'factor_name': '环境', 'source_data': {'降雨量_mm': 4.2}}],
        },
        # empty factors
        {
            'flight': {'flight_no': 'SYN1203', 'flight_date': '2026-12-07'},
            'rule': {'rule_id': 'r1', 'rule_name': '测试', 'ai_prompt': '说明风险。'},
            'factors': [],
        },
        # blank ai_prompt
        {
            'flight': {'flight_no': 'SYN1203', 'flight_date': '2026-12-07'},
            'rule': {'rule_id': 'r1', 'rule_name': '测试', 'ai_prompt': '   '},
            'factors': [{'factor_name': '环境', 'source_data': {'降雨量_mm': 4.2}}],
        },
        # invalid combination_logic
        {
            'flight': {'flight_no': 'SYN1203', 'flight_date': '2026-12-07'},
            'rule': {'rule_id': 'r1', 'rule_name': '测试', 'combination_logic': 'XOR', 'ai_prompt': '说明风险。'},
            'factors': [{'factor_name': '环境', 'source_data': {'降雨量_mm': 4.2}}],
        },
    ],
)
def test_invalid_request_payloads_rejected(bad_payload):
    with pytest.raises(ValidationError):
        RiskInterpretRequest.model_validate(bad_payload)
