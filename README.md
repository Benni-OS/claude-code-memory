![Benni-OS Header](assets/banner_header.png)

# claude-code-memory

**Bitemporal Knowledge Graph & Deterministic AST Context Compaction for Claude Code.**

`claude-code-memory` gives Claude Code persistent, time-travelable architectural memory backed by SQLite WAL and deterministic AST-based source compaction. Instead of losing invariants during context compaction or re-reading thousands of lines of implementation noise, Claude Code receives exact architectural facts and structural signatures on `SessionStart` and `PreCompact`.

---

## Key Capabilities

- **Bitemporal Knowledge Graph (`graph.py`)**: SQLite WAL-backed graph tracking both **valid time** (`valid_from`, `valid_to`) and **transaction time** (`tx_time`), with confidence scores, `source_file` provenance, and `is_invariant` protection. Invalidating a fact sets `valid_to` without deleting history.
- **Deterministic AST Compactor (`compactor.py`)**: Extracts imports, class/function/method signatures, type annotations, and docstring summaries for Python and TypeScript/JS while stripping implementation bodies and noise.
- **Claude Code Hooks (`hooks.py`)**: Drop-in `SessionStart`, `PreCompact`, and `Stop` handlers that read hook JSON from `stdin` and inject `<bitemporal-memory>` and `<compacted-ast-context>` into `hookSpecificOutput.additionalContext`.
- **Stdio MCP Server (`mcp_server.py`)**: Zero-dependency JSON-RPC 2.0 stdio server exposing `memory_assert`, `memory_query`, `memory_invalidate`, and `memory_compact`.
- **Unified CLI (`cli.py`)**: `claude-memory` entrypoint with `init`, `assert`, `query`, `compact`, `hook`, `doctor`, and `mcp`.

---

## Architecture

```mermaid
flowchart LR
    CC["Claude Code Session"] -->|"SessionStart / PreCompact / Stop (stdin JSON)"| HOOKS["hooks.py"]
    CC -->|"JSON-RPC 2.0 (stdio)"| MCP["mcp_server.py"]
    CLI["cli.py (claude-memory)"] --> GRAPH["BitemporalGraph (SQLite WAL)"]
    CLI --> COMP["ASTCompactor (Python / TS)"]
    HOOKS --> GRAPH
    HOOKS --> COMP
    MCP --> GRAPH
    MCP --> COMP
    GRAPH --> DB[(".claude/memory.db")]
```

---

## Measured Compaction Benchmarks

Measured directly on the `claude_code_memory/` package (`6` Python modules, `~4 chars/token` deterministic estimator):

| Module | Original Tokens | Compacted Tokens | Token Reduction |
| --- | ---: | ---: | ---: |
| `claude_code_memory/graph.py` | 4,860 | 1,022 | **78.97%** |
| `claude_code_memory/compactor.py` | 3,437 | 584 | **83.01%** |
| `claude_code_memory/hooks.py` | 1,467 | 244 | **83.37%** |
| `claude_code_memory/mcp_server.py` | 2,223 | 265 | **88.08%** |
| `claude_code_memory/cli.py` | 2,009 | 172 | **91.44%** |
| **Package Aggregate (6 files)** | **14,144** | **2,377** | **83.19%** |

---

## Quickstart

```bash
# Install in editable mode (zero external runtime dependencies)
pip install -e .

# Initialize .claude/memory.db in SQLite WAL mode
claude-memory init --print-hooks

# Assert an architectural invariant
claude-memory assert "auth-service" "requires" "jwt-rs256" --invariant --source-file "src/auth.py"

# Query active facts or search subgraph by tokens
claude-memory query --entity "auth-service"
claude-memory query --search "jwt auth"

# Compact a file or directory
claude-memory compact claude_code_memory/graph.py

# Verify database health and hook configuration
claude-memory doctor
```

---

## Claude Code `settings.json` Hook Configuration

Add to `.claude/settings.json` (or `~/.claude/settings.json`):

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "claude-memory hook SessionStart"
          }
        ]
      }
    ],
    "PreCompact": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "claude-memory hook PreCompact"
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "claude-memory hook Stop"
          }
        ]
      }
    ]
  }
}
```

## MCP Server Configuration

Register in `.mcp.json` or Claude Code MCP settings:

```json
{
  "mcpServers": {
    "claude-code-memory": {
      "command": "claude-memory",
      "args": ["mcp"]
    }
  }
}
```

Exposed MCP tools:
- `memory_assert` — Assert a bitemporal directed fact with optional `valid_from`, `confidence`, `source_file`, and `is_invariant`.
- `memory_query` — Query by `entity`, `relation`, `target`, `query_text` (subgraph), `as_of`, and `tx_as_of`.
- `memory_invalidate` — Set `valid_to` on active edges without deleting history.
- `memory_compact` — Compact a file path or raw Python/TypeScript source string.

---

## Development & Testing

```bash
pip install -e ".[dev]"
python -m pytest tests -v
```

![Benni-OS Footer](assets/banner_footer.png)
