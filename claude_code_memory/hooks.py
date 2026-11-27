"""Claude Code hook handlers for SessionStart, PreCompact, and Stop events."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from claude_code_memory.compactor import ASTCompactor
from claude_code_memory.graph import BitemporalGraph


def _format_edges_context(edges: list[dict[str, Any]], max_items: int = 15) -> str:
    if not edges:
        return ""
    lines = ["<bitemporal-memory>"]
    for edge in edges[:max_items]:
        inv_tag = " [INVARIANT]" if edge.get("is_invariant") else ""
        src_file = f" ({edge['source_file']})" if edge.get("source_file") else ""
        lines.append(
            f"- {edge['source']} --[{edge['relation']}]--> {edge['target']}"
            f"{inv_tag}{src_file} (conf={edge['confidence']:.2f})"
        )
    lines.append("</bitemporal-memory>")
    return "\n".join(lines)


def _compact_workspace_context(
    cwd: str | Path,
    *,
    max_chars: int = 3000,
    max_files: int = 6,
) -> str:
    root = Path(cwd)
    if not root.exists() or not root.is_dir():
        return ""
    compactor = ASTCompactor()
    summary = compactor.compact_directory(root, max_files=max_files)
    if not summary["files"]:
        return ""

    blocks = ["<compacted-ast-context>"]
    used = len(blocks[0]) + 25
    for item in summary["files"]:
        text = item["compacted_text"].strip()
        if not text:
            continue
        header = f"# {item['file']} (-{item['token_reduction_pct']}% tokens)"
        entry = f"{header}\n{text}"
        if used + len(entry) > max_chars:
            break
        blocks.append(entry)
        used += len(entry) + 1
    blocks.append("</compacted-ast-context>")
    return "\n".join(blocks) if len(blocks) > 2 else ""


def handle_hook(
    event_name: str,
    payload: dict[str, Any] | None = None,
    *,
    db_path: str | Path = ".claude/memory.db",
    max_chars: int = 6000,
) -> dict[str, Any]:
    """Process a Claude Code hook payload and return hookSpecificOutput JSON."""
    data = payload or {}
    event = event_name.strip()
    cwd = data.get("cwd") or "."
    query_hint = " ".join(
        str(data.get(k, ""))
        for k in ("prompt", "query", "custom_instructions", "reason")
        if data.get(k)
    ).strip()

    with BitemporalGraph(db_path) as graph:
        if event == "SessionStart":
            subgraph = graph.retrieve_subgraph(query_hint, depth=2, limit=15)
            context = _format_edges_context(subgraph["edges"], max_items=15)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context[:max_chars],
                }
            }

        if event == "PreCompact":
            subgraph = graph.retrieve_subgraph(query_hint, depth=2, limit=20)
            facts_block = _format_edges_context(subgraph["edges"], max_items=20)

            compacted_parts: list[str] = []
            files_arg = data.get("files") or []
            if isinstance(files_arg, list) and files_arg:
                compactor = ASTCompactor()
                for f in files_arg[:6]:
                    fp = Path(f)
                    if fp.exists() and fp.is_file():
                        res = compactor.compact_file(fp)
                        compacted_parts.append(
                            f"# {fp.name} (-{res.token_reduction_pct}% tokens)\n{res.compacted_text}"
                        )
            elif cwd:
                ws_ctx = _compact_workspace_context(cwd, max_chars=max_chars // 2)
                if ws_ctx:
                    compacted_parts.append(ws_ctx)

            combined = "\n\n".join(p for p in [facts_block, *compacted_parts] if p)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreCompact",
                    "additionalContext": combined[:max_chars],
                }
            }

        if event == "Stop":
            facts = data.get("facts")
            recorded = 0
            if isinstance(facts, list):
                for item in facts:
                    if isinstance(item, dict) and {"source", "relation", "target"} <= item.keys():
                        graph.assert_fact(
                            str(item["source"]),
                            str(item["relation"]),
                            str(item["target"]),
                            confidence=float(item.get("confidence", 0.9)),
                            source_file=item.get("source_file"),
                            is_invariant=bool(item.get("is_invariant", False)),
                        )
                        recorded += 1
            return {
                "continue": True,
                "hookSpecificOutput": {
                    "hookEventName": "Stop",
                    "recordedFacts": recorded,
                },
            }

        raise ValueError(f"Unsupported Claude Code hook event: {event_name}")


def run_hook_stdio(
    event_name: str,
    *,
    db_path: str | Path = ".claude/memory.db",
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> dict[str, Any]:
    """Read hook JSON from stdin, execute handler, and write JSON to stdout."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    raw = in_stream.read().strip()
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {}

    if isinstance(payload, dict) and payload.get("cwd") and db_path == ".claude/memory.db":
        candidate = Path(payload["cwd"]) / ".claude" / "memory.db"
        if candidate.exists():
            db_path = candidate

    result = handle_hook(event_name, payload, db_path=db_path)
    out_stream.write(json.dumps(result) + "\n")
    out_stream.flush()
    return result
