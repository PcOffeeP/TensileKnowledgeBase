"""Import-only contracts for a complete KG snapshot."""

import json
import math
from enum import StrEnum
from typing import Any

from pydantic import Field, StrictFloat, StrictInt, TypeAdapter, field_validator, model_validator

from tensile_kb.audit import _has_private_path
from tensile_kb.domain.enums import EntityCategory, StrainMethod, StressConvention
from tensile_kb.domain.models import (
    SHA256_HEX_PATTERN,
    ContractBase,
    KGAssertionContract,
    KGEntityContract,
)

_JSON_DICT_ADAPTER = TypeAdapter(dict[str, Any])


def _validate_property_value(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"non-finite float in entity properties: {value!r}")
    if isinstance(value, dict):
        seen_stripped: set[str] = set()
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(
                    f"entity properties mapping keys must be strings, got {type(k).__name__}: {k!r}"
                )
            stripped = k.strip()
            if stripped in seen_stripped:
                raise ValueError(
                    f"conflicting entity property key after whitespace trimming: {k!r}"
                )
            seen_stripped.add(stripped)
            _validate_property_value(v)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _validate_property_value(item)


class KGPredicate(StrEnum):
    APPLIES_STANDARD = "applies_standard"
    SPECIFIES_CRITERION = "specifies_criterion"
    SPECIFIES_FEATURE = "specifies_feature"
    EXHIBITS_FEATURE = "exhibits_feature"
    EXHIBITS_PHENOMENON = "exhibits_phenomenon"
    INDICATES_CRITERION = "indicates_criterion"
    CORRELATES_WITH = "correlates_with"
    INFLUENCES = "influences"


M = EntityCategory.MATERIAL_PROCESS
S = EntityCategory.SPECIMEN_STANDARD
C = EntityCategory.CURVE_FEATURE
V = EntityCategory.VISUAL_PHENOMENON
F = EntityCategory.FAILURE_CRITERION
PREDICATE_DOMAIN_RANGE = {
    KGPredicate.APPLIES_STANDARD: ({M}, {S}),
    KGPredicate.SPECIFIES_CRITERION: ({S}, {F}),
    KGPredicate.SPECIFIES_FEATURE: ({S}, {C}),
    KGPredicate.EXHIBITS_FEATURE: ({M}, {C}),
    KGPredicate.EXHIBITS_PHENOMENON: ({M}, {V}),
    KGPredicate.INDICATES_CRITERION: ({C, V}, {F}),
    KGPredicate.CORRELATES_WITH: ({C, V, M}, {C, V, F}),
    KGPredicate.INFLUENCES: ({M}, {M, C, V, F}),
}


def normalized(value):
    return " ".join(value.casefold().split())


class KGQualifierContract(ContractBase):
    material_class: str | None = None
    material_grade: str | None = None
    strain_method: StrainMethod | None = None
    stress_convention: StressConvention | None = None
    temperature_c: float | None = None
    strain_rate: StrictFloat | StrictInt | str | None = None
    strain_range: tuple[float, float] | None = None
    specimen_geometry: str | None = None
    scope_note: str | None = None
    chunk_id: str | None = Field(None, min_length=1)
    experiment_evidence_sha256: str | None = Field(None, pattern=SHA256_HEX_PATTERN)

    @field_validator("strain_rate", mode="before")
    @classmethod
    def check_strain_rate(cls, value):
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("strain_rate cannot be blank")
            return stripped
        return value

    @field_validator("strain_range")
    @classmethod
    def ordered(cls, value):
        if value is not None and not value[0] < value[1]:
            raise ValueError("strain_range must be increasing")
        return value


class KGEntitySeedContract(KGEntityContract):
    @field_validator("properties", mode="before")
    @classmethod
    def normalize_json_properties(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        try:
            _validate_property_value(value)
            dumped = _JSON_DICT_ADAPTER.dump_python(value, mode="json")
            encoded = json.dumps(dumped, ensure_ascii=False, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"entity properties must be JSON-serializable: {exc}") from exc
        return json.loads(encoded)

    @model_validator(mode="after")
    def clean_aliases(self):
        seen = {normalized(self.canonical_name), ""}
        aliases = []
        for alias in self.aliases:
            key = normalized(alias)
            if key not in seen:
                aliases.append(alias.strip())
                seen.add(key)
        self.aliases = aliases
        return self


class KGAssertionSeedContract(KGAssertionContract):
    predicate: KGPredicate
    qualifiers: KGQualifierContract = Field(default_factory=KGQualifierContract)

    @model_validator(mode="after")
    def no_loop(self):
        if self.subject_id == self.object_id:
            raise ValueError("self-loop")
        if (
            self.assertion_kind == "experimental_observation"
            and self.review_status == "human_approved"
            and not self.qualifiers.experiment_evidence_sha256
        ):
            raise ValueError(
                "human_approved experimental_observation requires qualifiers.experiment_evidence_sha256"
            )
        return self


class KGSnapshotContract(ContractBase):
    entities: list[KGEntitySeedContract]
    assertions: list[KGAssertionSeedContract]

    @model_validator(mode="after")
    def validate_graph(self):
        if _has_private_path(self.model_dump(mode="json")):
            raise ValueError("private path in KG snapshot")
        entities = {e.entity_id: e for e in self.entities}
        if len(entities) != len(self.entities):
            raise ValueError("duplicate entity_id")
        owners = {}
        for e in self.entities:
            for name in (e.entity_id, e.canonical_name, *e.aliases):
                if owners.setdefault(normalized(name), e.entity_id) != e.entity_id:
                    raise ValueError(f"ambiguous entity name: {name}")
        ids = set()
        for a in self.assertions:
            if a.assertion_id in ids:
                raise ValueError("duplicate assertion_id")
            ids.add(a.assertion_id)
            for key, allowed in zip(
                (a.subject_id, a.object_id), PREDICATE_DOMAIN_RANGE[a.predicate]
            ):
                if key not in entities or entities[key].category not in allowed:
                    raise ValueError(f"{a.assertion_id}: invalid endpoint {key} for {a.predicate}")
        return self
