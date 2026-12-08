from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


NonBlank = Annotated[str, StringConstraints(min_length=1, pattern=r'\S')]
NonBlank32 = Annotated[str, StringConstraints(min_length=1, max_length=32, pattern=r'\S')]
NonBlank64 = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r'\S')]
NonBlank100 = Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r'\S')]
NonBlank128 = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r'\S')]
NonBlank500 = Annotated[str, StringConstraints(min_length=1, max_length=500, pattern=r'\S')]
NonBlank4000 = Annotated[str, StringConstraints(min_length=1, max_length=4000, pattern=r'\S')]
IsoDateStr = Annotated[str, StringConstraints(pattern=r'^\d{4}-\d{2}-\d{2}$')]

RiskErrorCode = Literal[
    'UNAUTHENTICATED',
    'FORBIDDEN',
    'INVALID_REQUEST',
    'INPUT_TOO_LARGE',
    'RATE_LIMITED',
    'MODEL_CALL_FAILED',
    'VALIDATION_FAILED',
    'SERVICE_UNAVAILABLE',
    'MODEL_TIMEOUT',
]


class FlightContext(BaseModel):
    model_config = ConfigDict(extra='allow', strict=True)

    flight_no: NonBlank32
    flight_date: IsoDateStr
    flight_id: NonBlank128 | None = None
    departure: NonBlank100 | None = None
    arrival: NonBlank100 | None = None
    aircraft_type: NonBlank64 | None = None
    data_as_of: Annotated[str, StringConstraints(max_length=64)] | None = None

    @model_validator(mode='after')
    def _validate_calendar_date(self) -> 'FlightContext':
        date.fromisoformat(self.flight_date)
        return self


class RiskRuleContext(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    rule_id: NonBlank128
    rule_name: NonBlank100
    combination_logic: Literal['AND', 'OR'] | None = None
    ai_prompt: NonBlank4000
    knowledge_content: Annotated[str, StringConstraints(max_length=100_000)] | None = None


class RiskFactorInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    factor_code: Annotated[str, StringConstraints(max_length=128)] | None = None
    factor_name: NonBlank100
    matched_conditions: list[NonBlank500] = Field(default_factory=list, max_length=20)
    source_data: dict[str, Any] | list[Any]

    @field_validator('source_data')
    @classmethod
    def _require_non_empty_source_data(cls, value: dict[str, Any] | list[Any]) -> dict[str, Any] | list[Any]:
        if len(value) == 0:
            raise ValueError('source_data must be a non-empty JSON object or array')
        return value


class RiskInterpretRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    request_id: NonBlank128 | None = None
    flight: FlightContext
    rule: RiskRuleContext
    factors: list[RiskFactorInput] = Field(min_length=1, max_length=20)


class RiskModelOutput(BaseModel):
    model_config = ConfigDict(extra='ignore')

    risk_summary: str = Field(
        ...,
        description='面向前台卡片的极简 AI 风险解读（1 至 2 句、约 30–90 字，只陈述核心确认事实与关键影响，不含规则术语或冗长航班括号）。',
    )
    briefing_points: list[str] = Field(
        ...,
        description='建议宣讲要点列表（单因子 2 至 3 条，多因子最多不超过 5 条），每条 1 句实操动作，避免重复或空泛套话。',
    )
    references: list[str] = Field(
        default_factory=list,
        description='依据的关联知识手册条款标识列表（仅从 knowledge_content 原文提取；未提供知识时必须为空数组 []）。',
    )


class RiskInterpretResponse(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    request_id: NonBlank
    rule_id: NonBlank
    flight_no: NonBlank
    flight_date: IsoDateStr
    data_as_of: str | None
    risk_summary: NonBlank
    briefing_points: list[NonBlank] = Field(min_length=1, max_length=5)
    references: list[NonBlank] = Field(default_factory=list)
    knowledge_truncated: bool
    processing_duration_ms: int = Field(ge=0)


class RiskProblem(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    code: RiskErrorCode
    message: NonBlank
    request_id: NonBlank
    retryable: bool


# OpenAPI schema name aliases for convenience.
RiskRuleInput = RiskRuleContext
TriggeredFactor = RiskFactorInput
