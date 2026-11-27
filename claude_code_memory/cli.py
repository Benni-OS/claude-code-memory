"""CLI entrypoint for claude-code-memory (`claude-memory`)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

from claude_code_memory.compactor import ASTCompactor
from claude_code_memory.graph import BitemporalGraph
from claude_code_memory.hooks import run_hook_stdio
from claude_code_memory.mcp_server import MCPServer


SETTINGS_HOOK_SNIPPET = {
    "hooks": {
        "SessionStart": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "claude-memory hook SessionStart",
                    }
                ]
            }
        ],
        "PreCompact": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "claude-memory hook PreCompact",
                    }
                ]
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "claude-memory hook Stop",
                    }
                ]
            }
        ],
    }
}


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="claude-memory",
        description="Bitemporal Knowledge Graph & Deterministic AST Context Compaction for Claude Code",
    )
    parser.add_argument(
        "--db",
        default=".claude/memory.db",
        help="Path to SQLite WAL memory database (default: .claude/memory.db)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize the bitemporal memory database")
    p_init.add_argument(
        "--print-hooks",
        action="store_true",
        help="Print Claude Code settings.json hook snippet",
    )

    p_assert = sub.add_parser("assert", help="Assert a bitemporal fact")
    p_assert.add_argument("source", help="Source entity")
    p_assert.add_argument("relation", help="Typed relation predicate")
    p_assert.add_argument("target", help="Target entity")
    p_assert.add_argument("--confidence", type=float, default=1.0)
    p_assert.add_argument("--source-file", default=None)
    p_assert.add_argument("--valid-from", default=None)
    p_assert.add_argument("--invariant", action="store_true")

    p_query = sub.add_parser("query", help="Query bitemporal facts")
    p_query.add_argument("--entity", default=None)
    p_query.add_argument("--relation", default=None)
    p_query.add_argument("--target", default=None)
    p_query.add_argument("--search", default=None, help="Free-text subgraph search")
    p_query.add_argument("--as-of", default=None, help="Valid-time ISO timestamp")
    p_query.add_argument("--tx-as-of", default=None, help="Transaction-time ISO timestamp")
    p_query.add_argument("--include-invalidated", action="store_true")
    p_query.add_argument("--limit", type=int, default=25)
    p_query.add_argument("--json", action="store_true", dest="as_json")

    p_compact = sub.add_parser("compact", help="Compact a file or directory via AST")
    p_compact.add_argument("path", help="File or directory to compact")
    p_compact.add_argument("--language", default=None)
    p_compact.add_argument("--json", action="store_true", dest="as_json")

    p_hook = sub.add_parser("hook", help="Run a Claude Code hook (stdin/stdout JSON)")
    p_hook.add_argument("event", choices=["SessionStart", "PreCompact", "Stop"])

    sub.add_parser("doctor", help="Check SQLite WAL, database health, and hook setup")
    sub.add_parser("mcp", help="Start stdio JSON-RPC MCP server")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    db_path = Path(args.db)

    if args.command == "init":
        with BitemporalGraph(db_path) as graph:
            st = graph.stats()
        print(f"Initialized bitemporal memory at {st['db_path']} (mode={st['journal_mode']})")
        if args.print_hooks:
            print(json.dumps(SETTINGS_HOOK_SNIPPET, indent=2))
        return 0

    if args.command == "assert":
        with BitemporalGraph(db_path) as graph:
            edge = graph.assert_fact(
                args.source,
                args.relation,
                args.target,
                confidence=args.confidence,
                source_file=args.source_file,
                valid_from=args.valid_from,
                is_invariant=args.invariant,
            )
        print(json.dumps(edge.to_dict(), indent=2))
        return 0

    if args.command == "query":
        with BitemporalGraph(db_path) as graph:
            if args.search:
                result = graph.retrieve_subgraph(
                    args.search, as_of=args.as_of, limit=args.limit
                )
                if args.as_json:
                    print(json.dumps(result, indent=2))
                else:
                    for edge in result["edges"]:
                        print(
                            f"[{edge['id']}] {edge['source']} --({edge['relation']})--> {edge['target']}"
                        )
                return 0

            edges = graph.query(
                entity=args.entity,
                relation=args.relation,
                target=args.target,
                as_of=args.as_of,
                tx_as_of=args.tx_as_of,
                include_invalidated=args.include_invalidated,
                limit=args.limit,
            )
            if args.as_json:
                print(json.dumps([e.to_dict() for e in edges], indent=2))
            else:
                for edge in edges:
                    status = "ACTIVE" if edge.is_active else f"ENDED({edge.valid_to})"
                    print(
                        f"[{edge.id}] {edge.source} --({edge.relation})--> {edge.target} [{status}]"
                    )
        return 0

    if args.command == "compact":
        compactor = ASTCompactor()
        target = Path(args.path)
        if target.is_dir():
            summary = compactor.compact_directory(target)
            print(json.dumps(summary, indent=2))
            return 0
        res = compactor.compact_file(target, language=args.language)
        if args.as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(res.compacted_text, end="")
            print(
                f"\n# Compaction: {res.original_tokens} -> {res.compacted_tokens} tokens "
                f"(-{res.token_reduction_pct}%)",
                file=sys.stderr,
            )
        return 0

    if args.command == "hook":
        run_hook_stdio(args.event, db_path=db_path)
        return 0

    if args.command == "doctor":
        with BitemporalGraph(db_path) as graph:
            st = graph.stats()
        settings_path = Path(".claude/settings.json")
        hooks_configured = False
        if settings_path.exists():
            try:
                cfg = json.loads(settings_path.read_text(encoding="utf-8"))
                hooks_configured = "hooks" in cfg and "SessionStart" in cfg["hooks"]
            except json.JSONDecodeError:
                hooks_configured = False

        report = {
            "python_version": sys.version.split()[0],
            "sqlite_version": sqlite3.sqlite_version,
            "graph": st,
            "claude_settings_found": settings_path.exists(),
            "hooks_configured": hooks_configured,
            "status": "healthy" if st["journal_mode"].lower() == "wal" else "degraded",
        }
        print(json.dumps(report, indent=2))
        return 0

    if args.command == "mcp":
        server = MCPServer(db_path=db_path)
        server.serve_stdio()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
