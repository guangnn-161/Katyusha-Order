"""Input contracts. Validate without filling in or rewriting simulation settings."""
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt, model_validator


class Context(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    instrumentType: str = Field(min_length=1, max_length=64)
    region: str = Field(min_length=1, max_length=64)
    universe: str = Field(min_length=1, max_length=128)
    delay: StrictInt = Field(ge=0, le=5)


class AlphaPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["REGULAR", "SUPER"]
    settings: dict[str, JsonValue]
    regular: str | None = Field(default=None, min_length=1, max_length=20000)
    selection: str | None = Field(default=None, min_length=1, max_length=20000)
    combo: str | None = Field(default=None, min_length=1, max_length=20000)

    @model_validator(mode="after")
    def validate_payload(self):
        context = {k: self.settings[k] for k in Context.model_fields if k in self.settings}
        Context.model_validate(context)
        if self.type == "REGULAR":
            if not self.regular or not self.regular.strip() or self.combo is not None or self.selection is not None:
                raise ValueError("REGULAR requires regular only; provide a non-empty expression.")
        else:
            if self.regular is not None or not self.selection or not self.selection.strip() or not self.combo or not self.combo.strip():
                raise ValueError("SUPER requires selection and combo only.")
            if not isinstance(self.settings.get("selectionHandling"), str):
                raise ValueError("SUPER settings require selectionHandling.")
            n = self.settings.get("selectionLimit")
            if type(n) is not int or n <= 0:
                raise ValueError("SUPER settings require positive integer selectionLimit.")
        for key in ("visualization",):
            if key in self.settings and type(self.settings[key]) is not bool:
                raise ValueError(f"settings.{key} must be a boolean.")
        if "decay" in self.settings and (type(self.settings["decay"]) is not int or self.settings["decay"] < 0):
            raise ValueError("settings.decay must be a non-negative integer.")
        if "truncation" in self.settings:
            n = self.settings["truncation"]
            if type(n) not in (int, float) or not 0 <= n <= 1:
                raise ValueError("settings.truncation must be between 0 and 1.")
        return self

    def wire(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class CatalogQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["datasets", "fields", "operators"]
    context: Context | None = None
    search: str = Field(default="", max_length=256)
    theme: StrictBool | None = None
    dataset_id: str | None = Field(default=None, max_length=256)
    field_type: str | None = Field(default=None, max_length=64)
    category: str | None = Field(default=None, max_length=128)
    scope: str | None = Field(default=None, max_length=64)
    offset: StrictInt = Field(default=0, ge=0)
    limit: StrictInt = Field(default=50, ge=1, le=200)
    refresh: StrictBool = False

    @model_validator(mode="after")
    def context_required(self):
        if self.kind != "operators" and self.context is None:
            raise ValueError("Choose instrumentType, region, universe and delay before data discovery.")
        if self.theme is not None and self.kind != "datasets":
            raise ValueError("theme applies to datasets; then select fields by dataset_id.")
        return self
