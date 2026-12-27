"""Transport contract for a paged import map shared by the UI and both MCP scopes."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ModuleBlocksInput(BaseModel):
    """List folders, inspect one block, or page through captured file-level imports."""

    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    grouping: Literal['functional', 'folder'] = 'functional'
    depth: int = Field(default=2, ge=1, le=32, strict=True)
    blockId: str | None = Field(default=None, min_length=1, max_length=4096)
    collection: Literal['blocks', 'imports', 'includes', 'interfaces'] = 'blocks'
    offset: int = Field(default=0, ge=0, le=1_000_000, strict=True)
    limit: int = Field(default=20, ge=1, le=20, strict=True)

    @model_validator(mode='after')
    def check_scope(self):
        """Detail is a single item; its long interface list has a separate cursor."""
        if self.collection == 'interfaces' and not self.blockId:
            raise ValueError('Select a block for interfaces.')
        if self.collection == 'blocks' and self.blockId and self.offset:
            raise ValueError('Reset offset when selecting a block.')
        return self


def read_blocks(store, project_id, body, cancelled, slots):
    """Admit only the singleflight owner and never substitute a mutable working tree."""
    from .module_analysis.block_page import block_page

    def compute(root, graph):
        """Return detached block facts without consulting the current checkout."""
        return block_page(graph, body, cancelled)

    return store.module_block_page(project_id, body.snapshotId, tuple(body), compute, cancelled, slots)
