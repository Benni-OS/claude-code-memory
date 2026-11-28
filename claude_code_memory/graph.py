"""SQLite WAL-backed Bitemporal Knowledge Graph for architectural memory."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class InvariantViolationError(ValueError):
    """Raised when an assertion contradicts an active invariant edge."""


_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "not",
        "but",
        "can",
        "will",
        "how",
        "what",
        "when",
        "where",
        "why",
        "which",
        "who",
        "all",
        "any",
        "use",
        "using",
    }
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_timestamp(ts: str | datetime | None, default: str | None = None) -> str | None:
    """Normalize a timestamp string or datetime into UTC ISO-8601 format."""
    if ts is None:
        return default
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    text = ts.strip()
    if not text:
        return default
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def tokenize_query(text: str) -> list[str]:
    """Extract lowercase search tokens from free-form query text."""
    raw_tokens = re.findall(r"[a-zA-Z0-9_./-]+", text.lower())
    seen: set[str] = set()
    tokens: list[str] = []
    for tok in raw_tokens:
        cleaned = tok.strip("._-/")
        if len(cleaned) < 2 or cleaned in _STOPWORDS or cleaned in seen:
            continue
        seen.add(cleaned)
        tokens.append(cleaned)
    return tokens


@dataclass(frozen=True, slots=True)
class Entity:
    """A node in the bitemporal knowledge graph."""

    id: int
    name: str
    entity_type: str
    metadata: dict[str, Any]
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize entity to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Edge:
    """A bitemporal directed typed edge between two entities."""

    id: int
    source: str
    relation: str
    target: str
    valid_from: str
    valid_to: str | None
    tx_time: str
    confidence: float
    source_file: str | None
    is_invariant: bool
    metadata: dict[str, Any]

    @property
    def is_active(self) -> bool:
        """Return True if the edge has not been invalidated."""
        return self.valid_to is None

    def to_dict(self) -> dict[str, Any]:
        """Serialize edge to a JSON-compatible dictionary."""
        data = asdict(self)
        data["is_active"] = self.is_active
        return data


class BitemporalGraph:
    """SQLite WAL-backed bitemporal knowledge graph.

    Tracks both valid time (``valid_from``, ``valid_to``) and transaction time
    (``tx_time``). Invalidation sets ``valid_to`` without deleting history,
    enabling deterministic point-in-time queries and audit trails.
    """

    def __init__(self, db_path: str | Path = ".claude/memory.db") -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS entities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    entity_type TEXT NOT NULL DEFAULT 'concept',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS edges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                    relation TEXT NOT NULL,
                    target_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                    valid_from TEXT NOT NULL,
                    valid_to TEXT,
                    tx_time TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 1.0,
                    source_file TEXT,
                    is_invariant INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(name);
                CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id, relation);
                CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id, relation);
                CREATE INDEX IF NOT EXISTS idx_edges_bitemporal
                    ON edges(valid_from, valid_to, tx_time);
                """
            )

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    def __enter__(self) -> BitemporalGraph:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def upsert_entity(
        self,
        name: str,
        entity_type: str = "concept",
        metadata: dict[str, Any] | None = None,
    ) -> Entity:
        """Insert or update an entity node by unique name."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Entity name must not be empty.")
        now = utc_now_iso()
        meta_json = json.dumps(metadata or {}, sort_keys=True)
        with self._conn:
            existing = self._conn.execute(
                "SELECT * FROM entities WHERE name = ?", (clean_name,)
            ).fetchone()
            if existing is None:
                cur = self._conn.execute(
                    """
                    INSERT INTO entities (name, entity_type, metadata_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (clean_name, entity_type, meta_json, now, now),
                )
                row_id = cur.lastrowid
            else:
                merged_meta = json.loads(existing["metadata_json"])
                if metadata:
                    merged_meta.update(metadata)
                self._conn.execute(
                    """
                    UPDATE entities
                    SET entity_type = ?, metadata_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        entity_type or existing["entity_type"],
                        json.dumps(merged_meta, sort_keys=True),
                        now,
                        existing["id"],
                    ),
                )
                row_id = existing["id"]
        row = self._conn.execute("SELECT * FROM entities WHERE id = ?", (row_id,)).fetchone()
        return self._row_to_entity(row)

    def get_entity(self, name: str) -> Entity | None:
        """Fetch an entity by exact name."""
        row = self._conn.execute(
            "SELECT * FROM entities WHERE name = ?", (name.strip(),)
        ).fetchone()
        return self._row_to_entity(row) if row else None

    def assert_fact(
        self,
        source: str,
        relation: str,
        target: str,
        *,
        source_type: str = "concept",
        target_type: str = "concept",
        valid_from: str | datetime | None = None,
        valid_to: str | datetime | None = None,
        tx_time: str | datetime | None = None,
        confidence: float = 1.0,
        source_file: str | None = None,
        is_invariant: bool = False,
        metadata: dict[str, Any] | None = None,
        force: bool = False,
    ) -> Edge:
        """Record a new bitemporal typed edge between source and target entities."""
        if not 0.0 <= confidence <= 1.0:
            raise ValueError(f"Confidence must be between 0.0 and 1.0, got {confidence}")
        clean_rel = relation.strip()
        if not clean_rel:
            raise ValueError("Relation must not be empty.")

        now = utc_now_iso()
        norm_tx = normalize_timestamp(tx_time, default=now)
        norm_valid_from = normalize_timestamp(valid_from, default=norm_tx)
        norm_valid_to = normalize_timestamp(valid_to, default=None)

        src_entity = self.upsert_entity(source, entity_type=source_type)
        tgt_entity = self.upsert_entity(target, entity_type=target_type)

        if not force:
            conflict = self._conn.execute(
                """
                SELECT e.id, t.name AS existing_target
                FROM edges e
                JOIN entities t ON e.target_id = t.id
                WHERE e.source_id = ? AND e.relation = ? AND e.valid_to IS NULL AND e.is_invariant = 1
                  AND e.target_id != ?
                LIMIT 1
                """,
                (src_entity.id, clean_rel, tgt_entity.id),
            ).fetchone()
            if conflict is not None:
                raise InvariantViolationError(
                    f"Assertion ({source}) -[{clean_rel}]-> ({target}) contradicts active invariant "
                    f"#{conflict['id']} -> ({conflict['existing_target']}). Pass force=True or invalidate first."
                )

        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO edges (
                    source_id, relation, target_id,
                    valid_from, valid_to, tx_time,
                    confidence, source_file, is_invariant, metadata_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    src_entity.id,
                    clean_rel,
                    tgt_entity.id,
                    norm_valid_from,
                    norm_valid_to,
                    norm_tx,
                    float(confidence),
                    source_file,
                    1 if is_invariant else 0,
                    json.dumps(metadata or {}, sort_keys=True),
                ),
            )
            edge_id = cur.lastrowid

        return self.get_edge(edge_id)  # type: ignore[return-value]

    def get_edge(self, edge_id: int) -> Edge | None:
        """Fetch a single edge by ID."""
        row = self._conn.execute(
            """
            SELECT e.*, s.name AS source_name, t.name AS target_name
            FROM edges e
            JOIN entities s ON e.source_id = s.id
            JOIN entities t ON e.target_id = t.id
            WHERE e.id = ?
            """,
            (edge_id,),
        ).fetchone()
        return self._row_to_edge(row) if row else None

    def invalidate_fact(
        self,
        edge_id: int | None = None,
        *,
        source: str | None = None,
        relation: str | None = None,
        target: str | None = None,
        valid_to: str | datetime | None = None,
        force: bool = False,
    ) -> int:
        """Invalidate matching active edge(s) by setting valid_to without deleting history."""
        if edge_id is None and not (source or relation or target):
            raise ValueError("Provide edge_id or at least one of source/relation/target.")

        end_ts = normalize_timestamp(valid_to, default=utc_now_iso())
        clauses = ["e.valid_to IS NULL"]
        params: list[Any] = []

        if edge_id is not None:
            clauses.append("e.id = ?")
            params.append(edge_id)
        if source is not None:
            clauses.append("s.name = ?")
            params.append(source.strip())
        if relation is not None:
            clauses.append("e.relation = ?")
            params.append(relation.strip())
        if target is not None:
            clauses.append("t.name = ?")
            params.append(target.strip())
        if not force:
            clauses.append("e.is_invariant = 0")

        where_sql = " AND ".join(clauses)
        with self._conn:
            rows = self._conn.execute(
                f"""
                SELECT e.id
                FROM edges e
                JOIN entities s ON e.source_id = s.id
                JOIN entities t ON e.target_id = t.id
                WHERE {where_sql}
                """,
                params,
            ).fetchall()
            ids = [r["id"] for r in rows]
            if not ids:
                return 0
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"UPDATE edges SET valid_to = ? WHERE id IN ({placeholders})",
                [end_ts, *ids],
            )
            return len(ids)

    def query(
        self,
        entity: str | None = None,
        relation: str | None = None,
        target: str | None = None,
        *,
        as_of: str | datetime | None = None,
        tx_as_of: str | datetime | None = None,
        include_invalidated: bool = False,
        min_confidence: float = 0.0,
        limit: int = 100,
    ) -> list[Edge]:
        """Query edges with optional bitemporal point-in-time filtering."""
        clauses = ["e.confidence >= ?"]
        params: list[Any] = [float(min_confidence)]

        if entity is not None:
            clauses.append("(s.name = ? OR t.name = ?)")
            ent = entity.strip()
            params.extend([ent, ent])
        if relation is not None:
            clauses.append("e.relation = ?")
            params.append(relation.strip())
        if target is not None:
            clauses.append("t.name = ?")
            params.append(target.strip())

        if tx_as_of is not None:
            norm_tx = normalize_timestamp(tx_as_of)
            clauses.append("e.tx_time <= ?")
            params.append(norm_tx)

        if not include_invalidated:
            point = normalize_timestamp(as_of, default=utc_now_iso())
            clauses.append("e.valid_from <= ?")
            clauses.append("(e.valid_to IS NULL OR e.valid_to > ?)")
            params.extend([point, point])

        where_sql = " AND ".join(clauses)
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT e.*, s.name AS source_name, t.name AS target_name
            FROM edges e
            JOIN entities s ON e.source_id = s.id
            JOIN entities t ON e.target_id = t.id
            WHERE {where_sql}
            ORDER BY e.is_invariant DESC, e.confidence DESC, e.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [self._row_to_edge(r) for r in rows]

    def retrieve_subgraph(
        self,
        query_text: str,
        *,
        as_of: str | datetime | None = None,
        depth: int = 1,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Retrieve a relevant active subgraph matching query tokens."""
        tokens = tokenize_query(query_text)
        point = normalize_timestamp(as_of, default=utc_now_iso())

        if not tokens:
            edges = self.query(as_of=point, limit=limit)
            entity_names = {e.source for e in edges} | {e.target for e in edges}
            entities = [ent for name in sorted(entity_names) if (ent := self.get_entity(name))]
            return {
                "tokens": [],
                "entities": [e.to_dict() for e in entities],
                "edges": [e.to_dict() for e in edges],
            }

        like_clauses = []
        like_params: list[Any] = []
        for tok in tokens:
            pattern = f"%{tok}%"
            like_clauses.append(
                "(LOWER(s.name) LIKE ? OR LOWER(t.name) LIKE ? OR LOWER(e.relation) LIKE ? OR LOWER(COALESCE(e.source_file, '')) LIKE ?)"
            )
            like_params.extend([pattern, pattern, pattern, pattern])

        match_sql = " OR ".join(like_clauses)
        rows = self._conn.execute(
            f"""
            SELECT e.*, s.name AS source_name, t.name AS target_name
            FROM edges e
            JOIN entities s ON e.source_id = s.id
            JOIN entities t ON e.target_id = t.id
            WHERE e.valid_from <= ?
              AND (e.valid_to IS NULL OR e.valid_to > ?)
              AND ({match_sql})
            ORDER BY e.is_invariant DESC, e.confidence DESC, e.id DESC
            LIMIT ?
            """,
            [point, point, *like_params, limit],
        ).fetchall()

        matched_edges: dict[int, Edge] = {r["id"]: self._row_to_edge(r) for r in rows}
        frontier = {e.source for e in matched_edges.values()} | {
            e.target for e in matched_edges.values()
        }

        for _ in range(max(0, depth - 1)):
            if not frontier or len(matched_edges) >= limit:
                break
            next_frontier: set[str] = set()
            for name in sorted(frontier):
                for edge in self.query(entity=name, as_of=point, limit=limit):
                    if edge.id not in matched_edges:
                        matched_edges[edge.id] = edge
                        next_frontier.add(edge.source)
                        next_frontier.add(edge.target)
                    if len(matched_edges) >= limit:
                        break
            frontier = next_frontier

        edges_list = list(matched_edges.values())[:limit]
        entity_names = {e.source for e in edges_list} | {e.target for e in edges_list}
        entities = [ent for name in sorted(entity_names) if (ent := self.get_entity(name))]
        return {
            "tokens": tokens,
            "entities": [e.to_dict() for e in entities],
            "edges": [e.to_dict() for e in edges_list],
        }

    def stats(self) -> dict[str, Any]:
        """Return graph health and cardinality statistics."""
        wal_row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        entities_count = self._conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        total_edges = self._conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        active_edges = self._conn.execute(
            "SELECT COUNT(*) FROM edges WHERE valid_to IS NULL"
        ).fetchone()[0]
        invariants = self._conn.execute(
            "SELECT COUNT(*) FROM edges WHERE valid_to IS NULL AND is_invariant = 1"
        ).fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "journal_mode": wal_row[0] if wal_row else "unknown",
            "entities": entities_count,
            "total_edges": total_edges,
            "active_edges": active_edges,
            "invalidated_edges": total_edges - active_edges,
            "active_invariants": invariants,
        }

    @staticmethod
    def _row_to_entity(row: sqlite3.Row) -> Entity:
        return Entity(
            id=row["id"],
            name=row["name"],
            entity_type=row["entity_type"],
            metadata=json.loads(row["metadata_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_edge(row: sqlite3.Row) -> Edge:
        return Edge(
            id=row["id"],
            source=row["source_name"],
            relation=row["relation"],
            target=row["target_name"],
            valid_from=row["valid_from"],
            valid_to=row["valid_to"],
            tx_time=row["tx_time"],
            confidence=row["confidence"],
            source_file=row["source_file"],
            is_invariant=bool(row["is_invariant"]),
            metadata=json.loads(row["metadata_json"]),
        )
