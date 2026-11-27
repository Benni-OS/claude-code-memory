"""Lightweight stdio JSON-RPC 2.0 MCP server for claude-code-memory."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from claude_code_memory.compactor import ASTCompactor
from claude_code_memory.graph import BitemporalGraph


TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "memory_assert",
        "description": "Assert a bitemporal fact (directed typed edge) into the knowledge graph.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "relation": {"type": "string"},
                "target": {"type": "string"},
                "source_type": {"type": "string", "default": "concept"},
                "target_type": {"type": "string", "default": "concept"},
                "valid_from": {"type": "string"},
                "confidence": {"type": "number", "default": 1.0},
                "source_file": {"type": "string"},
                "is_invariant": {"type": "boolean", "default": False},
            },
            "required": ["source", "relation", "target"],
        },
    },
    {
        "name": "memory_query",
        "description": "Query the bitemporal knowledge graph by entity, relation, or free-text tokens.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "relation": {"type": "string"},
                "target": {"type": "string"},
                "query_text": {"type": "string"},
                "as_of": {"type": "string"},
                "tx_as_of": {"type": "string"},
                "include_invalidated": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 25},
            },
        },
    },
    {
        "name": "memory_invalidate",
        "description": "Invalidate active fact(s) by edge_id or triple without deleting history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edge_id": {"type": "integer"},
                "source": {"type": "string"},
                "relation": {"type": "string"},
                "target": {"type": "string"},
                "valid_to": {"type": "string"},
                "force": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "memory_compact",
        "description": "Deterministically compact Python or TypeScript/JS source via AST extraction.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "source": {"type": "string"},
                "language": {"type": "string"},
            },
        },
    },
]


class MCPServer:
    """Stdio JSON-RPC 2.0 MCP Server exposing bitemporal memory & AST compaction."""

    def __init__(self, db_path: str | Path = ".claude/memory.db") -> None:
        self.db_path = Path(db_path)
        self.graph = BitemporalGraph(self.db_path)
        self.compactor = ASTCompactor()

    def close(self) -> None:
        self.graph.close()

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Dispatch a single JSON-RPC 2.0 request and return the response dict."""
        req_id = request.get("id")
        method = request.get("method", "")
        params = request.get("params") or {}

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "claude-code-memory",
                        "version": "0.1.0",
                    },
                },
            )

        if method == "ping":
            return self._ok(req_id, {})

        if method == "tools/list":
            return self._ok(req_id, {"tools": TOOLS_SCHEMA})

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            try:
                result_data = self._call_tool(str(name), arguments)
                return self._ok(
                    req_id,
                    {
                        "content": [
                            {"type": "text", "text": json.dumps(result_data, indent=2)}
                        ],
                        "isError": False,
                    },
                )
            except Exception as exc:
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                )

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "memory_assert":
            edge = self.graph.assert_fact(
                args["source"],
                args["relation"],
                args["target"],
                source_type=args.get("source_type", "concept"),
                target_type=args.get("target_type", "concept"),
                valid_from=args.get("valid_from"),
                confidence=float(args.get("confidence", 1.0)),
                source_file=args.get("source_file"),
                is_invariant=bool(args.get("is_invariant", False)),
            )
            return {"status": "asserted", "edge": edge.to_dict()}

        if name == "memory_query":
            if args.get("query_text"):
                return self.graph.retrieve_subgraph(
                    args["query_text"],
                    as_of=args.get("as_of"),
                    limit=int(args.get("limit", 25)),
                )
            edges = self.graph.query(
                entity=args.get("entity"),
                relation=args.get("relation"),
                target=args.get("target"),
                as_of=args.get("as_of"),
                tx_as_of=args.get("tx_as_of"),
                include_invalidated=bool(args.get("include_invalidated", False)),
                limit=int(args.get("limit", 25)),
            )
            return {"count": len(edges), "edges": [e.to_dict() for e in edges]}

        if name == "memory_invalidate":
            count = self.graph.invalidate_fact(
                edge_id=args.get("edge_id"),
                source=args.get("source"),
                relation=args.get("relation"),
                target=args.get("target"),
                valid_to=args.get("valid_to"),
                force=bool(args.get("force", False)),
            )
            return {"invalidated": count}

        if name == "memory_compact":
            if args.get("path"):
                res = self.compactor.compact_file(
                    args["path"], language=args.get("language")
                )
                return res.to_dict()
            if args.get("source") is not None:
                res = self.compactor.compact_source(
                    args["source"], language=args.get("language", "python")
                )
                return res.to_dict()
            raise ValueError("Provide either 'path' or 'source' for memory_compact.")

        raise ValueError(f"Unknown tool: {name}")

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def serve_stdio(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        """Run the blocking newline-delimited JSON-RPC stdio loop."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        try:
            for line in in_stream:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    req = json.loads(raw)
                except json.JSONDecodeError as exc:
                    err = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                    out_stream.write(json.dumps(err) + "\n")
                    out_stream.flush()
                    continue

                resp = self.handle_request(req)
                if resp is not None:
                    out_stream.write(json.dumps(resp) + "\n")
                    out_stream.flush()
        finally:
            self.close()
