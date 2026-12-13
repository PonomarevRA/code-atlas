"""One strict wire contract for cursor searches over HTTP and MCP."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SearchKind = Literal['nodes', 'task', 'position', 'impact', 'execution']
_COMMON = {'action', 'snapshotId', 'waitMs', 'kind'}
_POSITION = {'file', 'line', 'depth', 'direction', 'view', 'expectedSourceHash', 'maxNodes', 'maxEdges'}
_FIELDS = {
    'nodes': {'query', 'limit'},
    'task': {'query', 'limit'},
    'position': _POSITION,
    'impact': _POSITION,
    'execution': {'nodeId', 'maxDepth', 'maxNodes'},
}


class RequestBase(BaseModel):
    """Pin every action to the original snapshot, including retries after reconnecting."""
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    snapshotId: str = Field(min_length=1, max_length=128)


class Start(RequestBase):
    """Select one of five operations. Omitted budgets follow the requested operation."""
    action: Literal['start']
    kind: SearchKind = 'nodes'
    waitMs: int = Field(default=1200, ge=0, le=5000)
    query: str | None = Field(default=None, min_length=1, max_length=500)
    limit: int = Field(default=5, ge=1, le=10)
    file: str | None = Field(default=None, min_length=1, max_length=4096)
    line: int | None = Field(default=None, ge=1)
    expectedSourceHash: str | None = Field(default=None, pattern=r'^[a-fA-F0-9]{64}$')
    direction: Literal['incoming', 'outgoing', 'both'] = 'both'
    depth: int = Field(default=2, ge=1, le=8)
    view: Literal['compact', 'full'] = 'compact'
    maxEdges: int = Field(default=120, ge=1, le=240)
    maxNodes: int = Field(default=60, ge=1, le=120)
    nodeId: str | None = Field(default=None, min_length=1, max_length=4096)
    maxDepth: int = Field(default=8, ge=1, le=30)

    @model_validator(mode='after')
    def check_operation(self):
        """Reject conflicting selectors, including fields silently ignored by another traversal."""
        if self.model_fields_set - _COMMON - _FIELDS[self.kind]:
            raise ValueError('Unexpected parameters for this search kind.')
        if self.kind in ('nodes', 'task'):
            if not self.query:
                raise ValueError('Specify a query.')
        elif self.kind == 'execution':
            if not self.nodeId:
                raise ValueError('Specify a raw nodeId.')
            if 'maxNodes' not in self.model_fields_set:
                self.maxNodes = 30
        else:
            if not self.file or self.line is None:
                raise ValueError('Specify a file and one-based line.')
            if self.kind == 'impact':
                if 'direction' not in self.model_fields_set:
                    self.direction = 'incoming'
                if self.direction != 'incoming' or self.view != 'compact':
                    raise ValueError('Impact requires incoming compact evidence.')
        return self


class Next(RequestBase):
    """Cursor zero retries the first read after a heartbeat."""
    action: Literal['next']
    streamId: str = Field(pattern=r'^[a-f0-9]{32}$')
    cursor: int = Field(ge=0, le=4)
    waitMs: int = Field(default=1200, ge=0, le=5000)


class Cancel(RequestBase):
    """Discard pages and stop requesting additional work."""
    action: Literal['cancel']
    streamId: str = Field(pattern=r'^[a-f0-9]{32}$')
