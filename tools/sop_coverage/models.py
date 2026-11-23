"""SOP 覆盖率评测的领域模型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

RULE_STATUSES = ("covered", "uncovered", "not_applicable", "judge_failed")
POINT_STATUSES = ("hit", "miss", "not_applicable", "failed")


@dataclass(frozen=True)
class Segment:
    seq: int
    speaker: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "speaker": self.speaker, "text": self.text}


@dataclass(frozen=True)
class Point:
    name: str
    description: str


@dataclass(frozen=True)
class Rule:
    id: str
    name: str
    slot: str
    risk_level: str
    coverage_mode: str
    recognition_prompt: str
    points: tuple[Point, ...]

    @property
    def point_names(self) -> tuple[str, ...]:
        return tuple(point.name for point in self.points)

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "slot": self.slot,
            "risk_level": self.risk_level,
            "coverage_mode": self.coverage_mode,
            "recognition_prompt": self.recognition_prompt,
            "points": [
                {"name": point.name, "description": point.description}
                for point in self.points
            ],
        }
