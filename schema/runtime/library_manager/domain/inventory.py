"""S03 typed payloads and snapshot reference validation; no storage dependencies."""

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from library_manager.domain.catalog import catalog_bytes

ID = {
    k: rf"^{v}_[0-9a-f]{{32}}$"
    for k, v in {
        "component": "cmp",
        "category": "cat",
        "tag": "tag",
        "definition": "par",
        "collection": "col",
        "source": "src",
        "asset": "ast",
        "binding": "bnd",
    }.items()
}
KEY = r"^[a-z][a-z0-9_]{0,63}$"


def decimal(value):
    if not isinstance(value, str) or len(value) > 100:
        raise ValueError("Decimal quantities must be bounded strings")
    try:
        number = Decimal(value)
        if not number.is_finite() or abs(number.adjusted()) > 100:
            raise ValueError("Invalid finite decimal")
        return number
    except InvalidOperation:
        raise ValueError("Invalid decimal") from None


def decimal_text(value):
    return (
        "0"
        if value == 0
        else format(value, "f").rstrip("0").rstrip(".")
        if value.as_tuple().exponent < 0
        else format(value, "f")
    )


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Content(Strict):
    content_schema: Literal["inventory.v1"] = "inventory.v1"

    @model_validator(mode="after")
    def json_record(self):
        catalog_bytes(self.model_dump())
        return self


class CategoryContent(Content):
    name: str = Field(min_length=1, max_length=200)
    parent_id: str | None = Field(default=None, pattern=ID["category"])
    parameter_keys: list[str] = Field(default_factory=list, max_length=100)


class TagContent(Content):
    name: str = Field(min_length=1, max_length=100)


class DefinitionContent(Content):
    key: str = Field(pattern=KEY)
    name: str = Field(min_length=1, max_length=200)
    value_type: Literal["decimal", "string", "boolean", "enum"]
    dimension: str = Field(default="dimensionless", min_length=1, max_length=64)
    canonical_unit: str | None = Field(default=None, max_length=32)
    units: dict[str, str] = Field(default_factory=dict, max_length=50)
    enum_values: list[str] = Field(default_factory=list, max_length=100)
    category_ids: list[str] = Field(default_factory=list, max_length=100)
    minimum: str | None = None
    maximum: str | None = None
    comparison: Literal["numeric_same_conditions", "exact"] = "exact"

    @model_validator(mode="after")
    def definition(self):
        if self.value_type == "decimal":
            if self.canonical_unit is None or self.units.get(self.canonical_unit) != "1":
                raise ValueError("Decimal definitions require a canonical unit with factor 1")
            if any(decimal(factor) <= 0 for factor in self.units.values()):
                raise ValueError("Unit factors must be positive")
            low = decimal(self.minimum) if self.minimum is not None else None
            high = decimal(self.maximum) if self.maximum is not None else None
            if low is not None and high is not None and low > high:
                raise ValueError("Inverted parameter bounds")
        elif (
            self.units
            or self.canonical_unit is not None
            or self.minimum is not None
            or self.maximum is not None
        ):
            raise ValueError("Only decimals carry units or bounds")
        if (self.value_type == "enum") != bool(self.enum_values) or len(
            set(self.enum_values)
        ) != len(self.enum_values):
            raise ValueError("Enum definitions require distinct choices")
        if any(not re.fullmatch(ID["category"], k) for k in self.category_ids):
            raise ValueError("Invalid applicable category")
        return self


class ParameterValue(Strict):
    raw: str | None = Field(default=None, max_length=1000)
    value: str | bool | None = None
    unit: str | None = Field(default=None, max_length=32)
    normalized_value: str | bool | None = None
    normalized_unit: str | None = None
    qualifier: Literal["nominal", "typical", "minimum", "maximum", "unknown"] = "unknown"
    conditions: dict[str, str] = Field(default_factory=dict, max_length=30)
    source_id: str | None = Field(default=None, pattern=ID["source"])
    verification: Literal["unverified", "source_reported", "human_verified", "disputed"] = (
        "unverified"
    )


def normalize_parameter(value, definition):
    result = value.model_copy(deep=True)
    if value.value is None:
        result.normalized_value = None
        result.normalized_unit = definition.canonical_unit
        if value.unit is not None and (
            definition.value_type != "decimal" or value.unit not in definition.units
        ):
            raise ValueError("Unknown-value unit is incompatible")
        return result
    if definition.value_type == "decimal":
        if not isinstance(value.value, str) or value.unit not in definition.units:
            raise ValueError("Missing or incompatible unit")
        with localcontext() as context:
            context.prec = 256
            number = decimal(value.value) * decimal(definition.units[value.unit])
        if (
            definition.minimum is not None
            and number < decimal(definition.minimum)
            or definition.maximum is not None
            and number > decimal(definition.maximum)
        ):
            raise ValueError("Parameter outside definition bounds")
        result.normalized_value = decimal_text(number)
        result.normalized_unit = definition.canonical_unit
    else:
        if value.unit is not None:
            raise ValueError("This parameter has no unit")
        if (
            definition.value_type == "boolean"
            and not isinstance(value.value, bool)
            or definition.value_type in {"string", "enum"}
            and not isinstance(value.value, str)
        ):
            raise ValueError("Parameter type disagrees")
        if definition.value_type == "enum" and value.value not in definition.enum_values:
            raise ValueError("Unknown enum choice")
        result.normalized_value, result.normalized_unit = value.value, None
    return result


class SourceContent(Content):
    kind: Literal["local_file", "supplier", "datasheet", "manual"] = "local_file"
    uri: str = Field(default="upload:local-manifest", max_length=2000)
    supplier_id: str | None = Field(default=None, max_length=200)
    retrieved_at: str
    license_note: str | None = Field(default=None, max_length=1000)
    share_policy: Literal["unknown", "allowed", "restricted"] = "unknown"
    anchors: dict[str, str] = Field(default_factory=dict, max_length=100)

    @field_validator("retrieved_at")
    @classmethod
    def aware(cls, value):
        if datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError("Source time must include time zone")
        return value

    @field_validator("uri")
    @classmethod
    def source_uri(cls, value):
        parts = urlsplit(value)
        if (
            parts.scheme not in {"https", "http", "upload", "reference"}
            or parts.username
            or parts.password
        ):
            raise ValueError("Use a portable source URI without embedded credentials")
        return value


class AssetContent(Content):
    kind: Literal["symbol", "footprint", "step", "datasheet"]
    filename: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    extension: Literal["schlib", "pcblib", "step", "pdf"]
    size: int = Field(ge=1, le=16777216)
    format_validation: Literal["ole_streams", "step_envelope", "pdf_envelope"]
    format_version: str | None = Field(default=None, max_length=100)
    generator_version: str | None = Field(default=None, max_length=100)
    geometry_verification: Literal["unverified"] = "unverified"
    source_ids: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def matching_kind(self):
        if {"symbol": "schlib", "footprint": "pcblib", "step": "step", "datasheet": "pdf"}[
            self.kind
        ] != self.extension:
            raise ValueError("Asset type and extension disagree")
        return self


class AssetLink(Strict):
    asset_id: str = Field(pattern=ID["asset"])
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    library_name: str = Field(min_length=1, max_length=200)


class PinMapping(Strict):
    pin: str = Field(min_length=1, max_length=64)
    pads: list[str] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def mapping(self):
        if any(not p or len(p) > 64 for p in self.pads) or len(set(self.pads)) != len(self.pads):
            raise ValueError("Invalid pad identifiers")
        return self


class BindingContent(Content):
    symbol: AssetLink | None = None
    footprint: AssetLink | None = None
    step: AssetLink | None = None
    pin_map: list[PinMapping] = Field(default_factory=list, max_length=1000)
    verification: Literal["unverified", "source_reported"] = "unverified"

    @model_validator(mode="after")
    def pins(self):
        if len({p.pin for p in self.pin_map}) != len(self.pin_map):
            raise ValueError("Duplicate symbol pin mapping")
        return self


class ComponentContent(Content):
    name: str = Field(min_length=1, max_length=200)
    manufacturer: str | None = Field(default=None, max_length=200)
    mpn: str | None = Field(default=None, max_length=200)
    supplier_codes: dict[str, str] = Field(default_factory=dict, max_length=30)
    category_id: str | None = Field(default=None, pattern=ID["category"])
    tag_ids: list[str] = Field(default_factory=list, max_length=100)
    parameters: dict[str, ParameterValue] = Field(default_factory=dict, max_length=100)
    binding_id: str | None = Field(default=None, pattern=ID["binding"])
    binding_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source_ids: list[str] = Field(default_factory=list, max_length=100)
    status: Literal["active", "obsolete", "not_recommended"] = "active"


class CollectionRule(Strict):
    category_ids: list[str] = Field(default_factory=list, max_length=100)
    include_descendants: bool = True
    tag_ids: list[str] = Field(default_factory=list, max_length=100)
    parameter_equals: dict[str, str | bool] = Field(default_factory=dict, max_length=30)
    status: Literal["active", "obsolete", "not_recommended"] | None = None


class CollectionContent(Content):
    name: str = Field(min_length=1, max_length=200)
    explicit_members: list[str] = Field(default_factory=list, max_length=1000)
    query: CollectionRule | None = None
    output_policy: Literal["combined", "by_category"] = "combined"


MODELS: dict[str, type[Content]] = {
    "component": ComponentContent,
    "category": CategoryContent,
    "tag": TagContent,
    "parameter_definition": DefinitionContent,
    "collection": CollectionContent,
    "source": SourceContent,
    "asset": AssetContent,
    "binding": BindingContent,
}


def category_ancestors(key, entities):
    seen = set()
    while key is not None:
        if key in seen or key not in entities or entities[key]["kind"] != "category":
            raise ValueError("Missing category or category cycle")
        seen.add(key)
        key = entities[key]["content"].get("parent_id")
    return seen


def validate_inventory(entities):
    """Validate a complete live entity map and return typed asset manifests to verify."""
    from library_manager.core.ids import digest

    typed = {}
    for key, record in entities.items():
        content = record["content"]
        if content is not None and "content_schema" in content:
            typed[key] = MODELS[record["kind"]].model_validate(content)
    definitions = {
        model.key: model for model in typed.values() if isinstance(model, DefinitionContent)
    }
    if len(definitions) != sum(isinstance(m, DefinitionContent) for m in typed.values()):
        raise ValueError("Duplicate machine parameter key")

    def reference(key, cls):
        if key not in typed or not isinstance(typed[key], cls):
            raise ValueError("Missing or incompatible live reference")
        return typed[key]

    for model in typed.values():
        if isinstance(model, CategoryContent):
            if model.parent_id is not None:
                reference(model.parent_id, CategoryContent)
            if not set(model.parameter_keys) <= set(definitions):
                raise ValueError("Unknown category parameter template")
        elif isinstance(model, DefinitionContent):
            for key in model.category_ids:
                reference(key, CategoryContent)
        elif isinstance(model, (ComponentContent, AssetContent)):
            for key in model.source_ids:
                reference(key, SourceContent)
        if isinstance(model, ComponentContent):
            categories = (
                category_ancestors(model.category_id, entities) if model.category_id else set()
            )
            if model.category_id is not None:
                reference(model.category_id, CategoryContent)
            for key in model.tag_ids:
                reference(key, TagContent)
            for key, value in model.parameters.items():
                if key not in definitions:
                    raise ValueError("Unknown parameter definition")
                definition = definitions[key]
                if definition.category_ids and not categories.intersection(definition.category_ids):
                    raise ValueError("Parameter is not applicable to category")
                if normalize_parameter(value, definition).model_dump() != value.model_dump():
                    raise ValueError("Stored parameter normalization differs")
                if value.source_id is not None:
                    reference(value.source_id, SourceContent)
            if model.binding_id is not None:
                binding = reference(model.binding_id, BindingContent)
                if digest(catalog_bytes(binding.model_dump())) != model.binding_hash:
                    raise ValueError("Component binding fingerprint differs")
            elif model.binding_hash is not None:
                raise ValueError("Binding fingerprint has no binding")
        elif isinstance(model, BindingContent):
            for slot in ("symbol", "footprint", "step"):
                link = getattr(model, slot)
                if link:
                    asset = reference(link.asset_id, AssetContent)
                    if asset.kind != slot or asset.sha256 != link.sha256:
                        raise ValueError("Binding asset type or byte hash differs")
        elif isinstance(model, CollectionContent):
            for key in model.explicit_members:
                reference(key, ComponentContent)
            if model.query:
                for key in model.query.category_ids:
                    reference(key, CategoryContent)
                for key in model.query.tag_ids:
                    reference(key, TagContent)
                for key, expected_value in model.query.parameter_equals.items():
                    if key not in definitions:
                        raise ValueError("Collection has unknown parameter")
                    if definitions[key].value_type == "decimal":
                        decimal(expected_value)
                    elif definitions[key].value_type == "boolean" and not isinstance(
                        expected_value, bool
                    ):
                        raise ValueError("Collection predicate requires a boolean")
                    elif definitions[key].value_type in {"string", "enum"}:
                        if (
                            not isinstance(expected_value, str)
                            or definitions[key].value_type == "enum"
                            and expected_value not in definitions[key].enum_values
                        ):
                            raise ValueError("Collection predicate has an incompatible value")
        if isinstance(model, CategoryContent):
            # Validate every branch, even if no component currently uses it.
            key = next(k for k, v in typed.items() if v is model)
            category_ancestors(key, entities)
    return {key: model for key, model in typed.items() if isinstance(model, AssetContent)}
