from typing import Literal

from pydantic import BaseModel, ConfigDict


class ORMModel(BaseModel):
    # Responses always carry every field, so the client types shouldn't mark defaults optional.
    model_config = ConfigDict(
        from_attributes=True, json_schema_serialization_defaults_required=True
    )


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


class ErrorBody(BaseModel):
    detail: str
    code: str


class Health(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    database: bool
