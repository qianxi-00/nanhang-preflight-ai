from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


NonBlank = Annotated[str, StringConstraints(min_length=1, pattern=r'\S')]
Identifier = Annotated[NonBlank, StringConstraints(max_length=256)]
Phase = Literal['main', 'supplement']


class Payload(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class RecognitionPoint(Payload):
    name: NonBlank
    description: str


class SopRule(Payload):
    id: NonBlank
    name: NonBlank
    sopStage: NonBlank
    itemCategory: str
    ruleType: Literal['base', 'dynamic']
    associatedRiskPoint: str | None = None
    slot: str
    riskLevel: str
    coverageMode: Literal['any', 'all']
    recognitionPoints: list[RecognitionPoint] = Field(min_length=1)
    recognitionPrompt: str
    source: str
    schemaVersion: str
    enabled: bool

    @model_validator(mode='after')
    def validate_rule(self):
        points = {point.name for point in self.recognitionPoints}
        if not self.enabled or len(points) != len(self.recognitionPoints):
            raise ValueError('rule must be enabled with unique point names')
        return self


class MeetingStart(Payload):
    meeting_id: Identifier
    rules: list[SopRule] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_rules(self):
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError('rule IDs must be unique')
        return self


class TranscriptSegment(Payload):
    segment_id: Identifier
    seq: int = Field(ge=1)
    text: NonBlank
    speaker_id: NonBlank | None
    audio_start_ms: int | None = Field(default=None, ge=0)
    audio_end_ms: int | None = Field(default=None, ge=0)

    @model_validator(mode='after')
    def paired_times(self):
        keys = {'audio_start_ms', 'audio_end_ms'} & self.model_fields_set
        if keys and (self.audio_start_ms is None or self.audio_end_ms is None
                     or self.audio_end_ms < self.audio_start_ms):
            raise ValueError('audio times must be supplied together in order')
        return self


class TranscriptBatch(Payload):
    meeting_id: Identifier
    phase: Phase
    batch_id: Identifier
    is_final: bool
    segments: list[TranscriptSegment] = Field(max_length=20)

    @model_validator(mode='after')
    def final_only_for_supplement(self):
        if self.is_final and self.phase != 'supplement':
            raise ValueError('only supplement can send a final batch')
        if not self.is_final and not self.segments:
            raise ValueError('ordinary batches must contain segments')
        return self


class MainEnd(Payload):
    last_seq: int = Field(ge=0)


class StartMeetingInfo(Payload):
    flight_no: NonBlank
    flight_date: Annotated[str, StringConstraints(pattern=r'^\d{4}-\d{2}-\d{2}$')]
    departure: str | None = None
    arrival: str | None = None
    aircraft_type: str | None = None
    crew_leader_name: str | None = None
    crew_leader_employee_no: str | None = None
    department: str | None = None

    @model_validator(mode='after')
    def validate_info(self):
        date.fromisoformat(self.flight_date)
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError('meeting metadata fields cannot be null')
        return self


class MeetingInfo(StartMeetingInfo):
    supplement_used: bool
    duration_seconds: int | None = Field(default=None, ge=0)


class PhaseMeetingStart(MeetingStart):
    meeting_info: StartMeetingInfo


class PhaseBatch(TranscriptBatch):
    @model_validator(mode='after')
    def final_only_for_supplement(self):
        if not self.is_final and not self.segments:
            raise ValueError('ordinary batches must contain segments')
        return self


class SkipSupplement(Payload):
    supplement_used: bool

    @model_validator(mode='after')
    def skips_supplement(self):
        if self.supplement_used:
            raise ValueError('manual generation requires explicit skip')
        return self


class GenerateMinutes(Payload):
    meeting_info: MeetingInfo
