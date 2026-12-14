from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

Group = Literal["press_global", "boards", "feeds", "board_details"]
Key = Annotated[str, Field(pattern=r"^[a-z0-9_]{1,80}$")]
Keys = Annotated[list[Key], Field(min_length=1, max_length=256)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Refresh(Strict):
    mode: Literal["cached", "if_stale", "force"] = "if_stale"
    max_age_seconds: int = Field(900, ge=0, le=2592000)
    priority: Literal["low", "normal", "high"] = "normal"


class Collection(Refresh):
    sources: Keys | None = None
    source_group: Group | None = None
    include_details: bool = True
    limit: int = Field(25, ge=1, le=25)


class Resolve(Refresh):
    source: Key
    url: str = Field(min_length=9, max_length=4096)


class Snapshot(Strict):
    name: str = Field(min_length=1, max_length=120)
    since: AwareDatetime
    cutoff: AwareDatetime | None = None
    sources: Keys | None = None
    source_group: Group | None = None
    collection_id: UUID | None = None
    scope: Literal["window", "collection"] = "window"
    channels: Keys | None = None
    include_content: bool = True
    include_tables: bool = True
    include_datasets: bool = False


class Schedule(Strict):
    interval_seconds: int | None = Field(..., ge=300, le=2592000)


class NetworkSettings(Strict):
    client: Literal["default", "aiohttp", "curl_cffi"] = "default"
    route: Literal["default", "direct", "subpool"] = "default"
    timeout_seconds: int | None = Field(None, ge=3, le=60, strict=True)
    retries: int | None = Field(None, ge=0, le=2, strict=True)


class Compare(Strict):
    """Only the registered source from the route can be tested."""
