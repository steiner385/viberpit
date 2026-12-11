"""Display-only automation job grouping and relationships; no authority decisions."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypedDict

from .jobs import Job


RelationshipKind = Literal['requires', 'uses', 'hands_off_to', 'shares_work_with']


class JobPayload(TypedDict):
    id: str
    label: str
    promise: str


class RelationshipPayload(TypedDict):
    kind: RelationshipKind
    targetId: str
    description: str


class OversightPayload(TypedDict):
    job: JobPayload
    scope: str
    modeDescriptions: dict[str, str]
    relationships: list[RelationshipPayload]


@dataclass(frozen=True)
class Relationship:
    kind: RelationshipKind
    target_id: str
    description: str

    def __post_init__(self) -> None:
        if self.kind not in ('requires', 'uses', 'hands_off_to', 'shares_work_with'):
            raise ValueError(f'unknown relationship kind: {self.kind!r}')
        if not self.target_id.strip() or not self.description.strip():
            raise ValueError('relationship target and description must be nonempty')

    def to_dict(self) -> RelationshipPayload:
        return {'kind': self.kind, 'targetId': self.target_id, 'description': self.description}


@dataclass(frozen=True)
class AutomationOversight:
    job: Job
    scope: str
    mode_descriptions: Mapping[str, str]
    relationships: tuple[Relationship, ...] = ()

    def __post_init__(self) -> None:
        if not self.scope.strip():
            raise ValueError('automation scope must be nonempty')
        if any(not description.strip() for description in self.mode_descriptions.values()):
            raise ValueError('mode descriptions must be nonempty')
        object.__setattr__(self, 'mode_descriptions', MappingProxyType(dict(self.mode_descriptions)))

    def to_dict(self) -> OversightPayload:
        return {
            'job': {'id': self.job.id, 'label': self.job.label, 'promise': self.job.promise},
            'scope': self.scope,
            'modeDescriptions': dict(self.mode_descriptions),
            'relationships': [relationship.to_dict() for relationship in self.relationships],
        }
