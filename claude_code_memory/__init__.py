"""Bitemporal Knowledge Graph & Deterministic Context Compaction for Claude Code."""

from claude_code_memory.compactor import ASTCompactor, CompactionResult, estimate_tokens
from claude_code_memory.graph import BitemporalGraph, Edge, Entity, InvariantViolationError
from claude_code_memory.hooks import handle_hook, run_hook_stdio
from claude_code_memory.mcp_server import MCPServer

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "ASTCompactor",
    "BitemporalGraph",
    "CompactionResult",
    "Edge",
    "Entity",
    "InvariantViolationError",
    "MCPServer",
    "estimate_tokens",
    "handle_hook",
    "run_hook_stdio",
]
