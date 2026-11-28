"""Comprehensive unit and integration test suite for claude-code-memory."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from claude_code_memory import (
    ASTCompactor,
    BitemporalGraph,
    MCPServer,
    estimate_tokens,
    handle_hook,
    run_hook_stdio,
)
from claude_code_memory.cli import main as cli_main


REALISTIC_PYTHON_MODULE = '''"""Order processing and payment settlement service."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)
MAX_RETRY_ATTEMPTS = 3


@dataclass
class PaymentIntent:
    """Represents a payment authorization intent."""

    intent_id: str
    amount_cents: int
    currency: str


class PaymentProcessor:
    """Handles idempotent payment capture and refund workflows."""

    gateway_timeout_ms: int

    def __init__(self, api_key: str, timeout_ms: int = 5000) -> None:
        """Initialize the processor with credentials and timeout."""
        self.api_key = api_key
        self.gateway_timeout_ms = timeout_ms
        self._cache: dict[str, dict[str, Any]] = {}
        self._audit_log: list[str] = []

    def compute_idempotency_key(self, order_id: str, amount_cents: int) -> str:
        """Compute deterministic SHA-256 idempotency key for an order."""
        payload = f"{order_id}:{amount_cents}:{self.api_key[:4]}"
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        self._audit_log.append(f"key:{order_id}:{digest[:8]}")
        return digest

    async def capture_payment(
        self,
        intent: PaymentIntent,
        metadata: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Capture an authorized payment intent with retry protection."""
        key = self.compute_idempotency_key(intent.intent_id, intent.amount_cents)
        if key in self._cache:
            logger.info("Returning cached capture for %s", intent.intent_id)
            return self._cache[key]

        attempts = 0
        last_error = None
        while attempts < MAX_RETRY_ATTEMPTS:
            attempts += 1
            try:
                response = {
                    "status": "captured",
                    "intent_id": intent.intent_id,
                    "amount_cents": intent.amount_cents,
                    "currency": intent.currency,
                    "idempotency_key": key,
                    "metadata": metadata or {},
                    "attempts": attempts,
                }
                self._cache[key] = response
                self._audit_log.append(f"captured:{intent.intent_id}")
                return response
            except RuntimeError as exc:
                last_error = exc
                logger.warning("Capture retry %d failed: %s", attempts, exc)
        raise RuntimeError(f"Capture failed after {MAX_RETRY_ATTEMPTS} attempts: {last_error}")


def validate_webhook_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify HMAC-like webhook signature before processing events."""
    if not payload or not signature or not secret:
        return False
    expected = hashlib.sha256(secret.encode("utf-8") + payload).hexdigest()
    if len(expected) != len(signature):
        return False
    mismatch = 0
    for left, right in zip(expected, signature):
        mismatch |= ord(left) ^ ord(right)
    return mismatch == 0
'''

REALISTIC_TS_MODULE = '''import { EventEmitter } from "events";
import type { DatabaseClient, QueryOptions } from "./db";

/**
 * Configuration for the distributed rate limiter.
 */
export interface RateLimiterConfig {
  windowMs: number;
  maxRequests: number;
  keyPrefix: string;
}

export type RateLimitDecision = {
  allowed: boolean;
  remaining: number;
  resetAt: number;
};

/**
 * Sliding-window rate limiter backed by Redis or in-memory store.
 */
export class SlidingWindowLimiter extends EventEmitter {
  private readonly buckets = new Map<string, number[]>();

  constructor(private readonly config: RateLimiterConfig) {
    super();
  }

  public async checkLimit(key: string, nowMs: number = Date.now()): Promise<RateLimitDecision> {
    const namespaced = `${this.config.keyPrefix}:${key}`;
    const cutoff = nowMs - this.config.windowMs;
    const existing = this.buckets.get(namespaced) ?? [];
    const active = existing.filter((ts) => ts > cutoff);
    if (active.length >= this.config.maxRequests) {
      const oldest = active[0] ?? nowMs;
      this.emit("throttled", { key: namespaced, count: active.length });
      return {
        allowed: false,
        remaining: 0,
        resetAt: oldest + this.config.windowMs,
      };
    }
    active.push(nowMs);
    this.buckets.set(namespaced, active);
    return {
      allowed: true,
      remaining: this.config.maxRequests - active.length,
      resetAt: nowMs + this.config.windowMs,
    };
  }

  public resetBucket(key: string): void {
    const namespaced = `${this.config.keyPrefix}:${key}`;
    this.buckets.delete(namespaced);
    this.emit("reset", { key: namespaced });
  }
}

export function buildDefaultLimiter(client?: DatabaseClient, opts?: QueryOptions): SlidingWindowLimiter {
  const windowMs = opts?.timeoutMs ?? 60000;
  const maxRequests = client ? 120 : 60;
  return new SlidingWindowLimiter({
    windowMs,
    maxRequests,
    keyPrefix: "api",
  });
}
'''


# ---------------------------------------------------------------------------
# BitemporalGraph Tests
# ---------------------------------------------------------------------------


def test_graph_wal_mode_and_schema(tmp_path: Path) -> None:
    db = tmp_path / "mem.db"
    with BitemporalGraph(db) as g:
        st = g.stats()
        assert st["journal_mode"].lower() == "wal"
        assert st["entities"] == 0
        assert st["total_edges"] == 0


def test_upsert_entity_merges_metadata(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        e1 = g.upsert_entity("auth-service", entity_type="service", metadata={"owner": "core"})
        e2 = g.upsert_entity("auth-service", entity_type="service", metadata={"tier": "p0"})
        assert e1.id == e2.id
        assert e2.metadata == {"owner": "core", "tier": "p0"}


def test_assert_fact_and_query_active(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        edge = g.assert_fact(
            "api-gateway",
            "depends_on",
            "redis-cache",
            confidence=0.95,
            source_file="src/gateway.py",
        )
        assert edge.is_active is True
        assert edge.confidence == pytest.approx(0.95)
        results = g.query(entity="api-gateway")
        assert len(results) == 1
        assert results[0].target == "redis-cache"


def test_assert_fact_invalid_confidence_raises(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        with pytest.raises(ValueError, match="Confidence"):
            g.assert_fact("a", "uses", "b", confidence=1.5)


def test_bitemporal_point_in_time_valid_time(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        e1 = g.assert_fact(
            "billing",
            "uses_db",
            "postgres-14",
            valid_from="2025-01-01T00:00:00Z",
            tx_time="2025-01-01T00:00:00Z",
        )
        g.invalidate_fact(edge_id=e1.id, valid_to="2025-06-01T00:00:00Z")
        g.assert_fact(
            "billing",
            "uses_db",
            "postgres-16",
            valid_from="2025-06-01T00:00:00Z",
            tx_time="2025-06-01T00:00:00Z",
        )

        mar = g.query(entity="billing", as_of="2025-03-15T00:00:00Z")
        jul = g.query(entity="billing", as_of="2025-07-01T00:00:00Z")
        assert [e.target for e in mar] == ["postgres-14"]
        assert [e.target for e in jul] == ["postgres-16"]


def test_bitemporal_transaction_time_query(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        g.assert_fact(
            "worker",
            "queues_to",
            "sqs",
            valid_from="2025-01-01T00:00:00Z",
            tx_time="2025-01-05T00:00:00Z",
        )
        g.assert_fact(
            "worker",
            "queues_to",
            "kafka",
            valid_from="2025-01-01T00:00:00Z",
            tx_time="2025-02-10T00:00:00Z",
        )
        jan = g.query(
            entity="worker",
            as_of="2025-03-01T00:00:00Z",
            tx_as_of="2025-01-20T00:00:00Z",
        )
        feb = g.query(
            entity="worker",
            as_of="2025-03-01T00:00:00Z",
            tx_as_of="2025-02-20T00:00:00Z",
        )
        assert [e.target for e in jan] == ["sqs"]
        assert {e.target for e in feb} == {"sqs", "kafka"}


def test_invalidate_preserves_history(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        g.assert_fact("web", "renders", "v1-ui", valid_from="2025-01-01T00:00:00Z")
        count = g.invalidate_fact(source="web", relation="renders", target="v1-ui")
        assert count == 1
        assert g.query(entity="web") == []
        history = g.query(entity="web", include_invalidated=True)
        assert len(history) == 1
        assert history[0].is_active is False
        assert history[0].valid_to is not None


def test_invariant_protection_and_force_override(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        edge = g.assert_fact(
            "security-policy",
            "forbids",
            "plaintext-secrets",
            is_invariant=True,
        )
        assert g.invalidate_fact(edge_id=edge.id) == 0
        assert len(g.query(entity="security-policy")) == 1
        assert g.invalidate_fact(edge_id=edge.id, force=True) == 1
        assert g.query(entity="security-policy") == []


def test_retrieve_subgraph_by_tokens_and_depth(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        g.assert_fact("checkout-api", "calls", "payment-processor", source_file="pay.py")
        g.assert_fact("payment-processor", "writes_to", "ledger-db")
        g.assert_fact("unrelated-cron", "pings", "metrics")

        sub = g.retrieve_subgraph("How does checkout-api work?", depth=2)
        targets = {(e["source"], e["target"]) for e in sub["edges"]}
        assert ("checkout-api", "payment-processor") in targets
        assert ("payment-processor", "ledger-db") in targets
        assert ("unrelated-cron", "metrics") not in targets


def test_graph_stats_counts(tmp_path: Path) -> None:
    with BitemporalGraph(tmp_path / "mem.db") as g:
        g.assert_fact("a", "r1", "b", is_invariant=True)
        e2 = g.assert_fact("b", "r2", "c")
        g.invalidate_fact(edge_id=e2.id)
        st = g.stats()
        assert st["entities"] == 3
        assert st["total_edges"] == 2
        assert st["active_edges"] == 1
        assert st["invalidated_edges"] == 1
        assert st["active_invariants"] == 1


# ---------------------------------------------------------------------------
# ASTCompactor Tests
# ---------------------------------------------------------------------------


def test_python_ast_compaction_preserves_signatures_and_docstrings() -> None:
    compactor = ASTCompactor()
    res = compactor.compact_source(REALISTIC_PYTHON_MODULE, language="python")
    assert res.language == "python"
    assert "class PaymentProcessor:" in res.compacted_text
    assert "async def capture_payment(" in res.compacted_text
    assert "def validate_webhook_signature(" in res.compacted_text
    assert "MAX_RETRY_ATTEMPTS = 3" in res.compacted_text
    assert "logger.warning" not in res.compacted_text
    assert res.symbols_kept >= 6


def test_python_ast_compaction_achieves_high_token_reduction() -> None:
    compactor = ASTCompactor()
    # Compacting a full production module (graph.py) achieves ~70-75%+ reduction
    graph_path = Path(__file__).resolve().parent.parent / "claude_code_memory" / "graph.py"
    res_full = compactor.compact_file(graph_path)
    assert res_full.token_reduction_pct >= 70.0
    assert res_full.char_reduction_pct >= 70.0

    res = compactor.compact_source(REALISTIC_PYTHON_MODULE, language="python")
    assert res.token_reduction_pct >= 60.0
    assert res.compacted_chars < res.original_chars
    assert res.compacted_tokens < res.original_tokens


def test_python_syntax_error_falls_back_gracefully() -> None:
    compactor = ASTCompactor()
    broken = "def broken(x:\n    return x\n"
    res = compactor.compact_source(broken, language="python")
    assert "def broken" in res.compacted_text


def test_typescript_compaction_preserves_interfaces_classes_and_functions() -> None:
    compactor = ASTCompactor()
    res = compactor.compact_source(REALISTIC_TS_MODULE, language="typescript")
    assert res.language == "typescript"
    assert "export interface RateLimiterConfig" in res.compacted_text
    assert "export class SlidingWindowLimiter" in res.compacted_text
    assert "public async checkLimit(" in res.compacted_text
    assert "export function buildDefaultLimiter(" in res.compacted_text
    assert "this.buckets.set" not in res.compacted_text


def test_typescript_compaction_token_reduction() -> None:
    compactor = ASTCompactor()
    res = compactor.compact_source(REALISTIC_TS_MODULE, language="typescript")
    assert res.token_reduction_pct >= 55.0
    assert res.compacted_tokens < res.original_tokens


def test_estimate_tokens_deterministic() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("a" * 100) == 25


def test_compact_directory_aggregates_and_ignores_cache(tmp_path: Path) -> None:
    (tmp_path / "service.py").write_text(REALISTIC_PYTHON_MODULE, encoding="utf-8")
    (tmp_path / "limiter.ts").write_text(REALISTIC_TS_MODULE, encoding="utf-8")
    cache_dir = tmp_path / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "ignored.py").write_text("def x(): return 1\n", encoding="utf-8")

    compactor = ASTCompactor()
    summary = compactor.compact_directory(tmp_path)
    assert summary["files_compacted"] == 2
    assert summary["token_reduction_pct"] > 50.0


# ---------------------------------------------------------------------------
# Hooks Tests
# ---------------------------------------------------------------------------


def test_session_start_hook_injects_bitemporal_facts(tmp_path: Path) -> None:
    db = tmp_path / "mem.db"
    with BitemporalGraph(db) as g:
        g.assert_fact("auth-service", "requires", "jwt-rs256", is_invariant=True)

    out = handle_hook("SessionStart", {"prompt": "Update auth-service"}, db_path=db)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "auth-service --[requires]--> jwt-rs256" in ctx
    assert "[INVARIANT]" in ctx


def test_pre_compact_hook_injects_facts_and_compacted_files(tmp_path: Path) -> None:
    db = tmp_path / "mem.db"
    py_file = tmp_path / "processor.py"
    py_file.write_text(REALISTIC_PYTHON_MODULE, encoding="utf-8")

    with BitemporalGraph(db) as g:
        g.assert_fact("PaymentProcessor", "enforces", "idempotency_key", is_invariant=True)

    out = handle_hook(
        "PreCompact",
        {"prompt": "PaymentProcessor", "files": [str(py_file)]},
        db_path=db,
    )
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PreCompact"
    assert "PaymentProcessor --[enforces]--> idempotency_key" in ctx
    assert "class PaymentProcessor:" in ctx


def test_pre_compact_hook_discovers_cwd_files(tmp_path: Path) -> None:
    db = tmp_path / "mem.db"
    (tmp_path / "mod.py").write_text(REALISTIC_PYTHON_MODULE, encoding="utf-8")
    out = handle_hook("PreCompact", {"cwd": str(tmp_path)}, db_path=db)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "<compacted-ast-context>" in ctx
    assert "PaymentProcessor" in ctx


def test_stop_hook_records_facts(tmp_path: Path) -> None:
    db = tmp_path / "mem.db"
    out = handle_hook(
        "Stop",
        {
            "facts": [
                {"source": "cli", "relation": "uses", "target": "argparse", "confidence": 1.0}
            ]
        },
        db_path=db,
    )
    assert out["continue"] is True
    assert out["hookSpecificOutput"]["recordedFacts"] == 1
    with BitemporalGraph(db) as g:
        assert len(g.query(entity="cli")) == 1


def test_run_hook_stdio_handles_malformed_json(tmp_path: Path) -> None:
    db = tmp_path / "mem.db"
    stdin = io.StringIO("{not-valid-json")
    stdout = io.StringIO()
    res = run_hook_stdio("SessionStart", db_path=db, stdin=stdin, stdout=stdout)
    assert res["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    parsed = json.loads(stdout.getvalue())
    assert parsed["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_unsupported_hook_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        handle_hook("UnknownEvent", {}, db_path=tmp_path / "mem.db")


# ---------------------------------------------------------------------------
# MCPServer Tests
# ---------------------------------------------------------------------------


def test_mcp_initialize_and_tools_list(tmp_path: Path) -> None:
    srv = MCPServer(tmp_path / "mem.db")
    try:
        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_resp is not None
        assert init_resp["result"]["serverInfo"]["name"] == "claude-code-memory"

        list_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        assert tool_names == {
            "memory_assert",
            "memory_query",
            "memory_invalidate",
            "memory_compact",
        }
    finally:
        srv.close()


def test_mcp_assert_query_invalidate_and_compact(tmp_path: Path) -> None:
    srv = MCPServer(tmp_path / "mem.db")
    try:
        r1 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "memory_assert",
                    "arguments": {
                        "source": "mcp-client",
                        "relation": "connects_to",
                        "target": "stdio-server",
                    },
                },
            }
        )
        assert r1["result"]["isError"] is False

        r2 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "memory_query",
                    "arguments": {"entity": "mcp-client"},
                },
            }
        )
        q_data = json.loads(r2["result"]["content"][0]["text"])
        assert q_data["count"] == 1

        r3 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_invalidate",
                    "arguments": {"source": "mcp-client", "relation": "connects_to"},
                },
            }
        )
        inv_data = json.loads(r3["result"]["content"][0]["text"])
        assert inv_data["invalidated"] == 1

        r4 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "memory_compact",
                    "arguments": {"source": REALISTIC_PYTHON_MODULE, "language": "python"},
                },
            }
        )
        cmp_data = json.loads(r4["result"]["content"][0]["text"])
        assert cmp_data["token_reduction_pct"] >= 60.0
    finally:
        srv.close()


def test_mcp_error_handling_unknown_tool_and_method(tmp_path: Path) -> None:
    srv = MCPServer(tmp_path / "mem.db")
    try:
        bad_tool = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "nonexistent", "arguments": {}},
            }
        )
        assert bad_tool["result"]["isError"] is True

        bad_method = srv.handle_request({"jsonrpc": "2.0", "id": 11, "method": "nope"})
        assert bad_method["error"]["code"] == -32601
    finally:
        srv.close()


def test_mcp_serve_stdio_stream(tmp_path: Path) -> None:
    srv = MCPServer(tmp_path / "mem.db")
    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
    )
    stdout = io.StringIO()
    srv.serve_stdio(stdin=stdin, stdout=stdout)
    resp = json.loads(stdout.getvalue().strip())
    assert resp["id"] == 1
    assert resp["result"] == {}


# ---------------------------------------------------------------------------
# CLI Integration Tests
# ---------------------------------------------------------------------------


def test_cli_init_assert_query_compact_doctor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "cli.db")
    py_file = tmp_path / "sample.py"
    py_file.write_text(REALISTIC_PYTHON_MODULE, encoding="utf-8")

    assert cli_main(["--db", db, "init", "--print-hooks"]) == 0
    assert "SessionStart" in capsys.readouterr().out

    assert cli_main(["--db", db, "assert", "router", "routes_to", "worker", "--invariant"]) == 0
    assert "routes_to" in capsys.readouterr().out

    assert cli_main(["--db", db, "query", "--entity", "router", "--json"]) == 0
    queried = json.loads(capsys.readouterr().out)
    assert len(queried) == 1
    assert queried[0]["is_invariant"] is True

    assert cli_main(["--db", db, "compact", str(py_file), "--json"]) == 0
    compacted = json.loads(capsys.readouterr().out)
    assert compacted["token_reduction_pct"] >= 60.0

    assert cli_main(["--db", db, "doctor"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "healthy"
    assert doc["graph"]["active_invariants"] == 1


def test_cli_hook_session_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "hook_cli.db")
    with BitemporalGraph(db) as g:
        g.assert_fact("db", "uses", "sqlite-wal")

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"prompt": "db"})))
    assert cli_main(["--db", db, "hook", "SessionStart"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "sqlite-wal" in out["hookSpecificOutput"]["additionalContext"]


def test_assert_fact_rejects_contradiction_to_active_invariant(tmp_path: Path) -> None:
    from claude_code_memory import InvariantViolationError

    db = tmp_path / "inv_guard.db"
    with BitemporalGraph(db) as g:
        g.assert_fact("auth", "requires", "jwt-rs256", is_invariant=True)

        # Idempotent re-assertion of the same target succeeds
        same = g.assert_fact("auth", "requires", "jwt-rs256", is_invariant=True)
        assert same.target_name == "jwt-rs256"

        # Contradicting target is rejected unless force=True
        with pytest.raises(InvariantViolationError, match="contradicts active invariant"):
            g.assert_fact("auth", "requires", "unsigned-cookies")

        # Explicit force=True overrides when authorized
        forced = g.assert_fact("auth", "requires", "mtls", force=True)
        assert forced.target_name == "mtls"
