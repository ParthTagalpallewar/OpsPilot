"""Extract failed spans and observed parent links from saved OTLP JSON."""

from pydantic import AliasChoices, AliasPath, BaseModel, Field


class SpanStatus(BaseModel):
    code: int | str = 0


class Span(BaseModel):
    trace_id: str = Field(alias="traceId", pattern=r"(?i)^[0-9a-f]{32}$")
    span_id: str = Field(alias="spanId", pattern=r"(?i)^[0-9a-f]{16}$")
    parent_id: str = Field(
        default="", alias="parentSpanId", pattern=r"(?i)^([0-9a-f]{16})?$"
    )
    name: str
    start: int = Field(alias="startTimeUnixNano", ge=0)
    end: int = Field(alias="endTimeUnixNano", ge=0)
    status: SpanStatus = Field(default_factory=SpanStatus)


class ScopeSpans(BaseModel):
    spans: list[Span] = Field(default_factory=list)


class Resource(BaseModel):
    attributes: list[dict] = Field(default_factory=list)


class ResourceSpans(BaseModel):
    resource: Resource = Field(default_factory=Resource)
    scopes: list[ScopeSpans] = Field(default_factory=list, alias="scopeSpans")


class TraceExport(BaseModel):
    resources: list[ResourceSpans] = Field(
        validation_alias=AliasChoices(
            "resourceSpans", AliasPath("result", "resourceSpans")
        )
    )
