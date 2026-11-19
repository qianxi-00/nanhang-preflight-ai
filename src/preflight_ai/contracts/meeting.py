from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Phase = Literal['main', 'supplement']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Point(Strict):
    name: Name
    description: Name


class Rule(Strict):
    id: Name
    name: Name
    ruleType: Literal['base']
    enabled: Literal[True]
    coverageMode: Literal['all', 'any']
    recognitionPoints: list[Point] = Field(min_length=1)
    recognitionPrompt: str = ''
    sopStage: str = ''
    itemCategory: str = ''
    slot: str = ''
    riskLevel: str = ''
    source: str = ''
    schemaVersion: str = ''

    @model_validator(mode='after')
    def unique_points(self) -> Self:
        if len({point.name for point in self.recognitionPoints}) != len(self.recognitionPoints):
            raise ValueError('duplicate point name')
        return self


class Snapshot(Strict):
    meeting_id: Name
    rules: list[Rule] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_rules(self) -> Self:
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError('duplicate rule id')
        return self


class Segment(Strict):
    segment_id: Name
    phase: Phase
    seq: int = Field(ge=1)
    text: str = Field(min_length=1)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)

    @model_validator(mode='after')
    def valid_segment(self) -> Self:
        if self.end_ms < self.start_ms or not self.text.strip():
            raise ValueError('invalid time range or blank transcript')
        return self


class Batch(Strict):
    segments: list[Segment] = Field(min_length=1, max_length=512)


class Event(Strict):
    event_id: Name
    kind: Literal['main_end', 'main_tail', 'supplement_start', 'supplement_end', 'supplement_tail', 'close']
    final_seq: int | None = Field(None, ge=0)

    @model_validator(mode='after')
    def boundary(self) -> Self:
        if self.kind.endswith('_tail') and self.final_seq is None:
            raise ValueError('tail requires final_seq')
        if self.kind in ('close', 'supplement_start') and self.final_seq is not None:
            raise ValueError('unexpected final_seq')
        return self
