"""Versioned catalog records. Physical quantities use decimal strings, never floats."""

import re
import unicodedata
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from library_manager.core.ids import canonical, digest, new_id

Kind = Literal[
    "component",
    "category",
    "tag",
    "collection",
    "parameter_definition",
    "asset",
    "source",
    "binding",
]
PREFIXES = {
    "component": "cmp",
    "category": "cat",
    "tag": "tag",
    "collection": "col",
    "parameter_definition": "par",
    "asset": "ast",
    "source": "src",
    "binding": "bnd",
}
ENTITY_PATTERN = r"(?:cmp|cat|tag|col|par|ast|src|bnd)_[0-9a-f]{32}"


def entity_id(kind: Kind) -> str:
    return new_id(PREFIXES[kind])


def validate_json(value: Any, depth=0):
    if depth > 64:
        raise ValueError("JSON nesting exceeds 64")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int) and abs(value) <= 9007199254740991:
        return
    if isinstance(value, str) and unicodedata.normalize("NFC", value) == value:
        value.encode("utf-8")
        return
    if isinstance(value, list):
        for item in value:
            validate_json(item, depth + 1)
        return
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for key, item in value.items():
            validate_json(key, depth + 1)
            validate_json(item, depth + 1)
        return
    raise ValueError("Use NFC JSON strings and safe integers; decimal quantities must be strings")


def catalog_bytes(value: Any) -> bytes:
    validate_json(value)
    data = canonical(value)
    if len(data) > 16 * 1024 * 1024:
        raise ValueError("Catalog record exceeds 16 MiB")
    return data


def object_id(prefix: str, record: dict) -> str:
    return f"{prefix}_{digest(catalog_bytes(record))}"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    workspace_id: str = Field(pattern=r"^ws_[0-9a-f]{32}$")
    author: str = Field(min_length=1, max_length=200)
    created_at: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=2000)
    changeset_id: str | None = Field(default=None, pattern=r"^cs_[0-9a-f]{32}$")

    @field_validator("created_at")
    @classmethod
    def aware_time(cls, value):
        if datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError("An explicit time zone is required")
        return value


class Revision(Record):
    entity_id: str = Field(pattern="^" + ENTITY_PATTERN + "$")
    kind: Kind
    parents: list[str]
    tombstone: bool = False
    restored: bool = False
    content: dict | None

    @model_validator(mode="after")
    def validate_record(self):
        if not self.entity_id.startswith(PREFIXES[self.kind] + "_"):
            raise ValueError("Kind and stable identity disagree")
        if self.parents != sorted(set(self.parents)) or any(
            not re.fullmatch(r"rev_[0-9a-f]{64}", p) for p in self.parents
        ):
            raise ValueError("Invalid revision parents")
        if self.tombstone != (self.content is None):
            raise ValueError("Only tombstones have null content")
        catalog_bytes(self.model_dump())
        return self


class Snapshot(Record):
    parents: list[str] = Field(max_length=16)
    policy_version: Literal["1", "2"] = "1"
    changeset_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    entities: dict[str, str]

    @model_validator(mode="after")
    def validate_record(self):
        if self.policy_version == "2" and (
            self.changeset_id is None or self.changeset_hash is None
        ):
            raise ValueError("Reviewed snapshots require a shared ChangeSet manifest")
        if self.policy_version == "1" and self.changeset_hash is not None:
            raise ValueError("Legacy snapshots cannot carry an unchecked manifest")
        if self.parents != sorted(set(self.parents)) or any(
            not re.fullmatch(r"snp_[0-9a-f]{64}", p) for p in self.parents
        ):
            raise ValueError("Invalid snapshot parents")
        if any(
            not re.fullmatch(ENTITY_PATTERN, k) or not re.fullmatch(r"rev_[0-9a-f]{64}", v)
            for k, v in self.entities.items()
        ):
            raise ValueError("Invalid snapshot manifest")
        catalog_bytes(self.model_dump())
        return self


class EntityChange(BaseModel):
    """Internal full-record replacement; public writes await S04 review/apply."""

    model_config = ConfigDict(extra="forbid", strict=True)
    entity_id: str = Field(pattern="^" + ENTITY_PATTERN + "$")
    kind: Kind
    content: dict | None
    restore: bool = False
    additional_parents: list[str] = Field(default_factory=list, max_length=16)
