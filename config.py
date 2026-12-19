"""Response settings are read once, before the MCP tool schemas are built."""

import os
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Detail = Literal["compact", "standard", "full"]
Limit = Annotated[int, Field(ge=1, le=1000)]
Offset = Annotated[int, Field(ge=0)]


class ResponseSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    default_detail: Detail = "compact"
    max_response_chars: int = Field(default=12000, gt=0)
    default_page_size: Limit = 100
    pbp_default_limit: Limit = 20
    live_cache_seconds: int = Field(default=5, ge=0)
    pbp_snapshot_seconds: int = Field(default=120, gt=0)
    response_format: Literal["text", "structured"] = "text"

    @classmethod
    def from_env(cls):
        values = {}
        for field in cls.model_fields:
            name = "NBA_MCP_" + field.upper()
            if name in os.environ:
                values[field] = os.environ[name]
        return cls.model_validate(values)


settings = ResponseSettings.from_env()
