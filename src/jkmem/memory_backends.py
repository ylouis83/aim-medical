import hashlib
import json
import math
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from jkmem.cache import LruCache, MultiLevelCache, SqliteCache

_WORD_RE = re.compile(r"[A-Za-z0-9_\u4e00-\u9fff]+")
HOTNESS_DECAY_HALF_LIFE_DAYS = 7.0
HOTNESS_COLD_THRESHOLD = 0.2
HOTNESS_ARCHIVE_THRESHOLD = 0.05


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _to_storage_timestamp(value: Optional[datetime] = None) -> str:
    current = (value or _utcnow()).astimezone(timezone.utc)
    return current.isoformat(timespec="seconds")


def _parse_timestamp(raw: Any) -> Optional[datetime]:
    if raw in (None, ""):
        return None
    if isinstance(raw, datetime):
        parsed = raw
    else:
        text = str(raw).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            try:
                parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_text(text: str) -> str:
    return " ".join((text or "").strip().split())


def _truncate(text: str, limit: int) -> str:
    cleaned = _normalize_text(text)
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(limit - 3, 0)].rstrip()}..."


def _tokenize(text: str) -> set[str]:
    return {token.lower() for token in _WORD_RE.findall(text)}


def _compute_dedup_hash(text: str) -> str:
    normalized = _normalize_text(text).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _compute_hotness(
    access_count: int,
    last_accessed_at: Optional[datetime],
    updated_at: Optional[datetime],
) -> float:
    now = _utcnow()
    last_activity = last_accessed_at or updated_at or now
    days_idle = max((now - last_activity).total_seconds() / 86400.0, 0.0)
    decay = math.pow(2, -days_idle / HOTNESS_DECAY_HALF_LIFE_DAYS)

    if access_count <= 0:
        return round(min(1.0, decay), 4)

    base = 0.7 + 0.3 * min(math.log1p(access_count) / math.log1p(20), 1.0)
    return round(min(1.0, base * decay), 4)


def _classify_state(hotness_score: float) -> str:
    if hotness_score < HOTNESS_ARCHIVE_THRESHOLD:
        return "archived"
    if hotness_score < HOTNESS_COLD_THRESHOLD:
        return "cold"
    return "active"


def _parse_kv_segments(text: str) -> Dict[str, str]:
    data: Dict[str, str] = {}
    for segment in text.split(";"):
        if "=" not in segment:
            continue
        key, value = segment.split("=", 1)
        key = key.strip().lower()
        value = _normalize_text(value)
        if key and value:
            data[key] = value
    return data


def _build_layer_summaries(memory_text: str) -> tuple[str, str]:
    cleaned = _normalize_text(memory_text)
    if not cleaned:
        return "", ""

    if ":" in cleaned:
        prefix, payload = cleaned.split(":", 1)
        prefix = prefix.strip().lower()
        payload = _normalize_text(payload)
    else:
        prefix, payload = "", cleaned

    if prefix == "patientstatement":
        sentence = payload
        if sentence and not sentence.lower().startswith("patient"):
            sentence = f"Patient reports {sentence}"
        return _truncate(sentence, 160), _truncate(payload, 400)

    if prefix == "reportobservation":
        values = _parse_kv_segments(payload)
        name = values.get("name", "Observation")
        value = values.get("value")
        unit = values.get("unit")
        category = values.get("category")
        reference_range = values.get("reference_range")

        headline_parts = [name]
        if value:
            headline_parts.append(value)
        if unit:
            headline_parts.append(unit)
        if category:
            headline_parts.append(f"({category})")

        detail_parts = [f"Observation {name}"]
        if category:
            detail_parts.append(f"category={category}")
        if value:
            detail_parts.append(f"value={value}")
        if unit:
            detail_parts.append(f"unit={unit}")
        if reference_range:
            detail_parts.append(f"reference_range={reference_range}")

        return _truncate(" ".join(headline_parts), 160), _truncate("; ".join(detail_parts), 400)

    if prefix == "reportdocument":
        values = _parse_kv_segments(payload)
        doc_type = values.get("doc_type")
        title = values.get("title")
        summary = values.get("summary")
        headline = f"{doc_type.title()} report" if doc_type else "Report document"
        if title and title.lower() not in headline.lower():
            headline = f"{headline}: {title}"
        detail_parts = [
            f"type={doc_type}" if doc_type else None,
            f"title={title}" if title else None,
            f"summary={summary}" if summary else None,
        ]
        return _truncate(headline, 160), _truncate("; ".join(part for part in detail_parts if part), 400)

    return _truncate(cleaned, 160), _truncate(cleaned, 400)


def _matches_filters(
    entry: Dict[str, Any],
    filters: Optional[Dict[str, Any]] = None,
    *,
    state: Optional[str] = None,
    include_archived: bool = False,
) -> bool:
    active_filters = filters or {}
    for key, value in active_filters.items():
        if key == "state" or value is None:
            continue
        if str(entry.get(key)) != str(value):
            return False

    target_state = state if state is not None else active_filters.get("state")
    if target_state and target_state != "all":
        return entry.get("state") == target_state
    if not include_archived and entry.get("state") == "archived":
        return False
    return True


def _build_stats(entries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    states = {"active": 0, "cold": 0, "archived": 0}
    unique_patients = set()
    unique_encounters = set()
    l0_ready = 0
    l1_ready = 0
    duplicates_prevented = 0
    hotness_total = 0.0
    hottest_score = 0.0

    for entry in entries:
        state = str(entry.get("state") or "active")
        states[state] = states.get(state, 0) + 1
        patient_id = entry.get("patient_id")
        encounter_id = entry.get("encounter_id")
        if patient_id:
            unique_patients.add(str(patient_id))
        if encounter_id:
            unique_encounters.add(str(encounter_id))
        if entry.get("l0_summary"):
            l0_ready += 1
        if entry.get("l1_summary"):
            l1_ready += 1
        duplicates_prevented += int(entry.get("duplicate_count") or 0)
        hotness = float(entry.get("hotness_score") or 0.0)
        hotness_total += hotness
        hottest_score = max(hottest_score, hotness)

    total = len(entries)
    return {
        "total": total,
        "states": states,
        "tiers": {
            "l0_ready": l0_ready,
            "l1_ready": l1_ready,
        },
        "scopes": {
            "patients": len(unique_patients),
            "encounters": len(unique_encounters),
        },
        "duplicates_prevented": duplicates_prevented,
        "avg_hotness": round(hotness_total / total, 4) if total else 0.0,
        "hottest_score": round(hottest_score, 4),
    }


class InMemoryBackend:
    def __init__(self) -> None:
        self._entries: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._next_id = 1

    def _serialize_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        metadata_obj = dict(entry.get("metadata") or {})
        item = {
            "id": entry["id"],
            "user_id": entry["user_id"],
            "memory": entry["memory"],
            "metadata": metadata_obj,
            "patient_id": entry.get("patient_id"),
            "encounter_id": entry.get("encounter_id"),
            "created_at": entry.get("created_at"),
            "updated_at": entry.get("updated_at"),
            "state": entry.get("state", "active"),
            "l0_summary": entry.get("l0_summary"),
            "l1_summary": entry.get("l1_summary"),
            "summary": entry.get("l1_summary") or entry.get("l0_summary") or entry["memory"],
            "access_count": int(entry.get("access_count") or 0),
            "last_accessed_at": entry.get("last_accessed_at"),
            "hotness_score": float(entry.get("hotness_score") or 0.0),
            "dedup_hash": entry.get("dedup_hash"),
            "duplicate_count": int(entry.get("duplicate_count") or 0),
        }
        item.update(metadata_obj)
        return item

    def _prepare_entry(
        self,
        *,
        content: str,
        user_id: str,
        metadata_obj: Dict[str, Any],
    ) -> Dict[str, Any]:
        created_at = _to_storage_timestamp()
        patient_id = metadata_obj.get("patient_id")
        encounter_id = metadata_obj.get("encounter_id")
        l0_summary, l1_summary = _build_layer_summaries(content)
        return {
            "id": self._next_id,
            "user_id": user_id,
            "memory": content,
            "metadata": dict(metadata_obj),
            "patient_id": str(patient_id) if patient_id is not None else None,
            "encounter_id": str(encounter_id) if encounter_id is not None else None,
            "created_at": created_at,
            "updated_at": created_at,
            "state": "active",
            "l0_summary": l0_summary,
            "l1_summary": l1_summary,
            "access_count": 0,
            "last_accessed_at": None,
            "hotness_score": 1.0,
            "dedup_hash": _compute_dedup_hash(content),
            "duplicate_count": 0,
        }

    def _find_duplicate(
        self,
        *,
        user_id: str,
        dedup_hash: str,
        patient_id: Optional[str],
        encounter_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        for entry in reversed(self._entries):
            if entry["user_id"] != user_id:
                continue
            if entry.get("dedup_hash") != dedup_hash:
                continue
            if entry.get("patient_id") != patient_id:
                continue
            if entry.get("encounter_id") != encounter_id:
                continue
            if entry.get("state") == "archived":
                continue
            return entry
        return None

    def _touch_entry(self, entry: Dict[str, Any]) -> None:
        now = _utcnow()
        entry["access_count"] = int(entry.get("access_count") or 0) + 1
        entry["last_accessed_at"] = _to_storage_timestamp(now)
        updated_at = _parse_timestamp(entry.get("updated_at"))
        hotness = _compute_hotness(entry["access_count"], now, updated_at)
        entry["hotness_score"] = hotness
        entry["state"] = _classify_state(hotness)

    def _filtered_entries(
        self,
        *,
        user_id: str,
        filters: Optional[Dict[str, Any]] = None,
        state: Optional[str] = None,
        include_archived: bool = False,
    ) -> List[Dict[str, Any]]:
        return [
            entry
            for entry in self._entries
            if entry.get("user_id") == user_id
            and _matches_filters(
                entry,
                filters,
                state=state,
                include_archived=include_archived,
            )
        ]

    def add(
        self,
        messages: List[Dict[str, str]],
        user_id: str = "default",
        metadata: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Dict[str, Any]:
        metadata_obj = metadata or {}
        added = 0
        duplicates = 0
        with self._lock:
            for msg in messages:
                if msg.get("role") != "assistant":
                    continue
                content = _normalize_text(msg.get("content", ""))
                if not content:
                    continue
                prepared = self._prepare_entry(content=content, user_id=user_id, metadata_obj=metadata_obj)
                duplicate = self._find_duplicate(
                    user_id=user_id,
                    dedup_hash=prepared["dedup_hash"],
                    patient_id=prepared.get("patient_id"),
                    encounter_id=prepared.get("encounter_id"),
                )
                if duplicate:
                    duplicate["duplicate_count"] = int(duplicate.get("duplicate_count") or 0) + 1
                    duplicate["updated_at"] = _to_storage_timestamp()
                    duplicate["hotness_score"] = max(float(duplicate.get("hotness_score") or 0.0), 1.0)
                    duplicate["state"] = "active"
                    duplicates += 1
                    continue
                self._entries.append(prepared)
                self._next_id += 1
                added += 1
        return {"added": added, "duplicates": duplicates}

    def search(
        self,
        query: str,
        user_id: str = "default",
        limit: int = 3,
        filters: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Dict[str, Any]:
        cleaned_query = _normalize_text(query)
        if not cleaned_query:
            return self.list_recent(user_id=user_id, limit=limit, filters=filters)

        query_tokens = _tokenize(cleaned_query)
        matches: List[tuple[float, Dict[str, Any]]] = []

        with self._lock:
            candidates = self._filtered_entries(user_id=user_id, filters=filters)
            for entry in candidates:
                searchable = " ".join(
                    part
                    for part in (
                        entry.get("memory"),
                        entry.get("l0_summary"),
                        entry.get("l1_summary"),
                    )
                    if part
                )
                lowered = searchable.lower()
                score = 0.0
                if cleaned_query.lower() in lowered:
                    score += 2.0
                overlap = len(query_tokens.intersection(_tokenize(searchable)))
                if query_tokens:
                    score += overlap / len(query_tokens)
                if score > 0:
                    matches.append((score, entry))

            matches.sort(
                key=lambda item: (
                    item[0],
                    float(item[1].get("hotness_score") or 0.0),
                    _parse_timestamp(item[1].get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc),
                    int(item[1]["id"]),
                ),
                reverse=True,
            )

            selected_entries = [item[1] for item in matches[:limit]]
            fallback_recent = os.getenv("JKMEM_SEARCH_FALLBACK_RECENT", "0") == "1"
            if fallback_recent and len(selected_entries) < limit:
                already_selected = {entry["id"] for entry in selected_entries}
                recent_entries = sorted(
                    candidates,
                    key=lambda entry: (
                        _parse_timestamp(entry.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc),
                        int(entry["id"]),
                    ),
                    reverse=True,
                )
                for entry in recent_entries:
                    if entry["id"] in already_selected:
                        continue
                    selected_entries.append(entry)
                    already_selected.add(entry["id"])
                    if len(selected_entries) >= limit:
                        break

            results = []
            for entry in selected_entries[:limit]:
                self._touch_entry(entry)
                results.append(self._serialize_entry(entry))
        return {"results": results}

    def list_recent(
        self,
        user_id: str = "default",
        limit: int = 20,
        filters: Optional[Dict[str, Any]] = None,
        state: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            recent_entries = sorted(
                self._filtered_entries(user_id=user_id, filters=filters, state=state),
                key=lambda entry: (
                    _parse_timestamp(entry.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc),
                    int(entry["id"]),
                ),
                reverse=True,
            )
            return {"results": [self._serialize_entry(entry) for entry in recent_entries[:limit]]}

    def stats(
        self,
        user_id: str = "default",
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            entries = [
                self._serialize_entry(entry)
                for entry in self._filtered_entries(
                    user_id=user_id,
                    filters=filters,
                    include_archived=True,
                )
            ]
        return {"stats": _build_stats(entries)}

    def run_maintenance(
        self,
        user_id: Optional[str] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        updated = 0
        with self._lock:
            entries = self._entries if user_id is None else [
                entry for entry in self._entries if entry.get("user_id") == user_id
            ]
            for entry in entries:
                if not _matches_filters(entry, filters, include_archived=True):
                    continue
                l0_summary, l1_summary = _build_layer_summaries(entry.get("memory", ""))
                hotness = _compute_hotness(
                    int(entry.get("access_count") or 0),
                    _parse_timestamp(entry.get("last_accessed_at")),
                    _parse_timestamp(entry.get("updated_at")) or _parse_timestamp(entry.get("created_at")),
                )
                state = _classify_state(hotness)
                changed = False
                if not entry.get("l0_summary") and l0_summary:
                    entry["l0_summary"] = l0_summary
                    changed = True
                if not entry.get("l1_summary") and l1_summary:
                    entry["l1_summary"] = l1_summary
                    changed = True
                if not entry.get("dedup_hash"):
                    entry["dedup_hash"] = _compute_dedup_hash(entry.get("memory", ""))
                    changed = True
                if abs(float(entry.get("hotness_score") or 0.0) - hotness) > 1e-6:
                    entry["hotness_score"] = hotness
                    changed = True
                if entry.get("state") != state:
                    entry["state"] = state
                    changed = True
                if changed:
                    updated += 1
            stats_entries = [
                self._serialize_entry(entry)
                for entry in entries
                if _matches_filters(entry, filters, include_archived=True)
            ]
        return {"updated": updated, "stats": _build_stats(stats_entries)}


class SqliteBackend:
    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path or _resolve_sqlite_path()
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        return conn

    def _select_columns(self, alias: Optional[str] = None) -> str:
        columns = (
            "id",
            "user_id",
            "memory",
            "metadata",
            "patient_id",
            "encounter_id",
            "created_at",
            "updated_at",
            "state",
            "l0_summary",
            "l1_summary",
            "access_count",
            "last_accessed_at",
            "hotness_score",
            "dedup_hash",
            "duplicate_count",
        )
        if not alias:
            return ", ".join(columns)
        return ", ".join(f"{alias}.{column}" for column in columns)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    memory TEXT NOT NULL,
                    metadata TEXT,
                    patient_id TEXT,
                    encounter_id TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    state TEXT DEFAULT 'active',
                    l0_summary TEXT,
                    l1_summary TEXT,
                    access_count INTEGER DEFAULT 0,
                    last_accessed_at TEXT,
                    hotness_score REAL DEFAULT 1.0,
                    dedup_hash TEXT,
                    duplicate_count INTEGER DEFAULT 0
                )
                """
            )
            self._ensure_column(conn, "patient_id", "TEXT")
            self._ensure_column(conn, "encounter_id", "TEXT")
            self._ensure_column(conn, "updated_at", "TEXT DEFAULT CURRENT_TIMESTAMP")
            self._ensure_column(conn, "state", "TEXT DEFAULT 'active'")
            self._ensure_column(conn, "l0_summary", "TEXT")
            self._ensure_column(conn, "l1_summary", "TEXT")
            self._ensure_column(conn, "access_count", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "last_accessed_at", "TEXT")
            self._ensure_column(conn, "hotness_score", "REAL DEFAULT 1.0")
            self._ensure_column(conn, "dedup_hash", "TEXT")
            self._ensure_column(conn, "duplicate_count", "INTEGER DEFAULT 0")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_user_id ON memory_entries(user_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_user_patient ON memory_entries(user_id, patient_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_user_encounter ON memory_entries(user_id, encounter_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_user_state ON memory_entries(user_id, state)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_dedup ON memory_entries(user_id, dedup_hash)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_hotness ON memory_entries(hotness_score)"
            )
            self._init_fts(conn)
            self._backfill_derived_fields(conn)

    def _ensure_column(self, conn: sqlite3.Connection, name: str, sql_type: str) -> None:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(memory_entries)").fetchall()
        }
        if name not in columns:
            conn.execute(f"ALTER TABLE memory_entries ADD COLUMN {name} {sql_type}")

    def _init_fts(self, conn: sqlite3.Connection) -> None:
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_entries_fts
                USING fts5(memory)
                """
            )
            count = conn.execute("SELECT COUNT(*) FROM memory_entries_fts").fetchone()[0]
            if count == 0:
                conn.execute(
                    """
                    INSERT INTO memory_entries_fts(rowid, memory)
                    SELECT id, memory FROM memory_entries
                    """
                )
        except sqlite3.OperationalError:
            return

    def _build_scope_where(
        self,
        *,
        alias: str,
        user_id: Optional[str],
        filters: Optional[Dict[str, Any]] = None,
        state: Optional[str] = None,
        include_archived: bool = False,
    ) -> tuple[str, List[Any]]:
        active_filters = filters or {}
        clauses: List[str] = []
        params: List[Any] = []

        if user_id is not None:
            clauses.append(f"{alias}.user_id = ?")
            params.append(user_id)

        patient_filter = active_filters.get("patient_id")
        if patient_filter is not None:
            clauses.append(f"{alias}.patient_id = ?")
            params.append(str(patient_filter))

        encounter_filter = active_filters.get("encounter_id")
        if encounter_filter is not None:
            clauses.append(f"{alias}.encounter_id = ?")
            params.append(str(encounter_filter))

        target_state = state if state is not None else active_filters.get("state")
        if target_state and target_state != "all":
            clauses.append(f"{alias}.state = ?")
            params.append(target_state)
        elif not include_archived:
            clauses.append(f"{alias}.state != ?")
            params.append("archived")

        return " AND ".join(clauses) if clauses else "1 = 1", params

    def _find_duplicate_row(
        self,
        conn: sqlite3.Connection,
        *,
        user_id: str,
        dedup_hash: str,
        patient_id: Optional[str],
        encounter_id: Optional[str],
    ) -> Optional[sqlite3.Row]:
        clauses = ["user_id = ?", "dedup_hash = ?", "state != ?"]
        params: List[Any] = [user_id, dedup_hash, "archived"]

        if patient_id is None:
            clauses.append("patient_id IS NULL")
        else:
            clauses.append("patient_id = ?")
            params.append(patient_id)

        if encounter_id is None:
            clauses.append("encounter_id IS NULL")
        else:
            clauses.append("encounter_id = ?")
            params.append(encounter_id)

        return conn.execute(
            f"""
            SELECT {self._select_columns()}
            FROM memory_entries
            WHERE {" AND ".join(clauses)}
            ORDER BY id DESC
            LIMIT 1
            """,
            params,
        ).fetchone()

    def _serialize_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        metadata_raw = row["metadata"]
        metadata_obj: Dict[str, Any] = {}
        if metadata_raw:
            try:
                metadata_obj = json.loads(metadata_raw)
            except json.JSONDecodeError:
                metadata_obj = {}

        item: Dict[str, Any] = {
            "id": row["id"],
            "user_id": row["user_id"],
            "memory": row["memory"],
            "metadata": metadata_obj,
            "patient_id": row["patient_id"],
            "encounter_id": row["encounter_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "state": row["state"] or "active",
            "l0_summary": row["l0_summary"],
            "l1_summary": row["l1_summary"],
            "summary": row["l1_summary"] or row["l0_summary"] or row["memory"],
            "access_count": int(row["access_count"] or 0),
            "last_accessed_at": row["last_accessed_at"],
            "hotness_score": float(row["hotness_score"] or 0.0),
            "dedup_hash": row["dedup_hash"],
            "duplicate_count": int(row["duplicate_count"] or 0),
        }
        item.update(metadata_obj)
        return item

    def _apply_row_updates(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        touch: bool,
        touched_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        touched_at = touched_at or _utcnow()
        created_at_text = row["created_at"] or _to_storage_timestamp(touched_at)
        updated_at_text = row["updated_at"] or created_at_text
        updated_at_dt = _parse_timestamp(updated_at_text) or touched_at
        access_count = int(row["access_count"] or 0)
        last_accessed_dt = _parse_timestamp(row["last_accessed_at"])

        if touch:
            access_count += 1
            last_accessed_dt = touched_at

        l0_summary = row["l0_summary"]
        l1_summary = row["l1_summary"]
        if not l0_summary or not l1_summary:
            generated_l0, generated_l1 = _build_layer_summaries(row["memory"])
            l0_summary = l0_summary or generated_l0
            l1_summary = l1_summary or generated_l1

        dedup_hash = row["dedup_hash"] or _compute_dedup_hash(row["memory"])
        hotness_score = _compute_hotness(access_count, last_accessed_dt, updated_at_dt)
        state = _classify_state(hotness_score)
        last_accessed_text = _to_storage_timestamp(last_accessed_dt) if last_accessed_dt else None

        needs_update = (
            touch
            or row["updated_at"] != updated_at_text
            or row["l0_summary"] != l0_summary
            or row["l1_summary"] != l1_summary
            or row["dedup_hash"] != dedup_hash
            or int(row["access_count"] or 0) != access_count
            or row["last_accessed_at"] != last_accessed_text
            or abs(float(row["hotness_score"] or 0.0) - hotness_score) > 1e-6
            or (row["state"] or "active") != state
        )

        if needs_update:
            conn.execute(
                """
                UPDATE memory_entries
                SET updated_at = ?,
                    l0_summary = ?,
                    l1_summary = ?,
                    access_count = ?,
                    last_accessed_at = ?,
                    hotness_score = ?,
                    state = ?,
                    dedup_hash = ?
                WHERE id = ?
                """,
                (
                    updated_at_text,
                    l0_summary,
                    l1_summary,
                    access_count,
                    last_accessed_text,
                    hotness_score,
                    state,
                    dedup_hash,
                    row["id"],
                ),
            )

        item = self._serialize_row(row)
        item["updated_at"] = updated_at_text
        item["l0_summary"] = l0_summary
        item["l1_summary"] = l1_summary
        item["summary"] = l1_summary or l0_summary or row["memory"]
        item["access_count"] = access_count
        item["last_accessed_at"] = last_accessed_text
        item["hotness_score"] = hotness_score
        item["state"] = state
        item["dedup_hash"] = dedup_hash
        return item

    def _backfill_derived_fields(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(f"SELECT {self._select_columns()} FROM memory_entries").fetchall()
        for row in rows:
            self._apply_row_updates(conn, row, touch=False)

    def _fts_query(self, query: str) -> Optional[str]:
        tokens = re.findall(r"[A-Za-z0-9_\u4e00-\u9fff]+", query)
        if not tokens:
            return None
        return " OR ".join(tokens)

    def add(
        self,
        messages: List[Dict[str, str]],
        user_id: str = "default",
        metadata: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Dict[str, Any]:
        metadata_obj = metadata or {}
        added = 0
        duplicates = 0

        with self._lock:
            with self._connect() as conn:
                for msg in messages:
                    if msg.get("role") != "assistant":
                        continue
                    content = _normalize_text(msg.get("content", ""))
                    if not content:
                        continue

                    now_text = _to_storage_timestamp()
                    patient_id = metadata_obj.get("patient_id")
                    encounter_id = metadata_obj.get("encounter_id")
                    patient_value = str(patient_id) if patient_id is not None else None
                    encounter_value = str(encounter_id) if encounter_id is not None else None
                    l0_summary, l1_summary = _build_layer_summaries(content)
                    dedup_hash = _compute_dedup_hash(content)

                    duplicate = self._find_duplicate_row(
                        conn,
                        user_id=user_id,
                        dedup_hash=dedup_hash,
                        patient_id=patient_value,
                        encounter_id=encounter_value,
                    )
                    if duplicate:
                        conn.execute(
                            """
                            UPDATE memory_entries
                            SET duplicate_count = COALESCE(duplicate_count, 0) + 1,
                                updated_at = ?,
                                hotness_score = ?,
                                state = 'active'
                            WHERE id = ?
                            """,
                            (now_text, 1.0, duplicate["id"]),
                        )
                        duplicates += 1
                        continue

                    cursor = conn.execute(
                        """
                        INSERT INTO memory_entries (
                            user_id,
                            memory,
                            metadata,
                            patient_id,
                            encounter_id,
                            created_at,
                            updated_at,
                            state,
                            l0_summary,
                            l1_summary,
                            access_count,
                            last_accessed_at,
                            hotness_score,
                            dedup_hash,
                            duplicate_count
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            user_id,
                            content,
                            json.dumps(metadata_obj),
                            patient_value,
                            encounter_value,
                            now_text,
                            now_text,
                            "active",
                            l0_summary,
                            l1_summary,
                            0,
                            None,
                            1.0,
                            dedup_hash,
                            0,
                        ),
                    )
                    row_id = cursor.lastrowid
                    if row_id is None:
                        continue
                    try:
                        conn.execute(
                            "INSERT INTO memory_entries_fts(rowid, memory) VALUES (?, ?)",
                            (row_id, content),
                        )
                    except sqlite3.OperationalError:
                        pass
                    added += 1

        return {"added": added, "duplicates": duplicates}

    def search(
        self,
        query: str,
        user_id: str = "default",
        limit: int = 3,
        filters: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Dict[str, Any]:
        cleaned_query = _normalize_text(query)
        if not cleaned_query:
            return self.list_recent(user_id=user_id, limit=limit, filters=filters)

        where_clause, params = self._build_scope_where(alias="m", user_id=user_id, filters=filters)
        like_query = f"%{cleaned_query.lower()}%"
        result_rows: List[sqlite3.Row] = []

        with self._lock:
            with self._connect() as conn:
                fts_query = self._fts_query(cleaned_query)
                if fts_query:
                    try:
                        fts_rows = conn.execute(
                            f"""
                            SELECT {self._select_columns('m')}
                            FROM memory_entries m
                            JOIN memory_entries_fts f ON f.rowid = m.id
                            WHERE {where_clause} AND f.memory_entries_fts MATCH ?
                            ORDER BY bm25(f), COALESCE(m.hotness_score, 1.0) DESC, COALESCE(m.updated_at, m.created_at) DESC, m.id DESC
                            LIMIT ?
                            """,
                            params + [fts_query, limit],
                        ).fetchall()
                        result_rows.extend(fts_rows)
                    except sqlite3.OperationalError:
                        pass

                if len(result_rows) < limit:
                    like_rows = conn.execute(
                        f"""
                        SELECT {self._select_columns('m')}
                        FROM memory_entries m
                        WHERE {where_clause} AND lower(m.memory) LIKE ?
                        ORDER BY COALESCE(m.hotness_score, 1.0) DESC, COALESCE(m.updated_at, m.created_at) DESC, m.id DESC
                        LIMIT ?
                        """,
                        params + [like_query, limit],
                    ).fetchall()
                    existing_ids = {row["id"] for row in result_rows}
                    for row in like_rows:
                        if row["id"] not in existing_ids:
                            result_rows.append(row)
                            existing_ids.add(row["id"])

                if len(result_rows) < limit and os.getenv("JKMEM_SEARCH_FALLBACK_RECENT", "0") == "1":
                    fallback_rows = conn.execute(
                        f"""
                        SELECT {self._select_columns('m')}
                        FROM memory_entries m
                        WHERE {where_clause}
                        ORDER BY COALESCE(m.updated_at, m.created_at) DESC, m.id DESC
                        LIMIT ?
                        """,
                        params + [limit],
                    ).fetchall()
                    existing_ids = {row["id"] for row in result_rows}
                    for row in fallback_rows:
                        if row["id"] not in existing_ids:
                            result_rows.append(row)
                            existing_ids.add(row["id"])
                        if len(result_rows) >= limit:
                            break

                touched_at = _utcnow()
                entries = [
                    self._apply_row_updates(conn, row, touch=True, touched_at=touched_at)
                    for row in result_rows[:limit]
                ]
        return {"results": entries}

    def list_recent(
        self,
        user_id: str = "default",
        limit: int = 20,
        filters: Optional[Dict[str, Any]] = None,
        state: Optional[str] = None,
    ) -> Dict[str, Any]:
        where_clause, params = self._build_scope_where(alias="m", user_id=user_id, filters=filters, state=state)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT {self._select_columns('m')}
                    FROM memory_entries m
                    WHERE {where_clause}
                    ORDER BY COALESCE(m.updated_at, m.created_at) DESC, m.id DESC
                    LIMIT ?
                    """,
                    params + [limit],
                ).fetchall()
                entries = [self._apply_row_updates(conn, row, touch=False) for row in rows]
        return {"results": entries}

    def stats(
        self,
        user_id: str = "default",
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        where_clause, params = self._build_scope_where(
            alias="m",
            user_id=user_id,
            filters=filters,
            include_archived=True,
        )
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT {self._select_columns('m')}
                    FROM memory_entries m
                    WHERE {where_clause}
                    """,
                    params,
                ).fetchall()
                entries = [self._apply_row_updates(conn, row, touch=False) for row in rows]
        return {"stats": _build_stats(entries)}

    def run_maintenance(
        self,
        user_id: Optional[str] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        where_clause, params = self._build_scope_where(
            alias="m",
            user_id=user_id,
            filters=filters,
            include_archived=True,
        )
        updated = 0
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT {self._select_columns('m')}
                    FROM memory_entries m
                    WHERE {where_clause}
                    """,
                    params,
                ).fetchall()
                entries = []
                for row in rows:
                    before = self._serialize_row(row)
                    after = self._apply_row_updates(conn, row, touch=False)
                    if (
                        before["l0_summary"] != after["l0_summary"]
                        or before["l1_summary"] != after["l1_summary"]
                        or before["state"] != after["state"]
                        or before["dedup_hash"] != after["dedup_hash"]
                        or abs(float(before["hotness_score"]) - float(after["hotness_score"])) > 1e-6
                    ):
                        updated += 1
                    entries.append(after)
        return {"updated": updated, "stats": _build_stats(entries)}


class Mem0Backend:
    def __init__(self) -> None:
        from mem0 import Memory
        from jkmem.mem0_config import build_mem0_config

        self._memory = Memory(config=build_mem0_config())
        self._cache = _build_cache()
        self._user_versions: Dict[str, int] = {}
        self._version_lock = threading.Lock()

    def add(
        self,
        messages: List[Dict[str, str]],
        user_id: str,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        result = self._memory.add(messages, user_id=user_id, metadata=metadata, **kwargs)
        with self._version_lock:
            self._user_versions[user_id] = self._user_versions.get(user_id, 0) + 1
        return result

    def search(
        self,
        query: str,
        user_id: str,
        limit: int = 3,
        filters: Optional[Dict[str, Any]] = None,
        threshold: Optional[float] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        with self._version_lock:
            namespace_version = self._user_versions.get(user_id, 0)
        cache_key = None
        if self._cache:
            cache_key = _build_cache_key(
                query=query,
                user_id=user_id,
                limit=limit,
                filters=filters,
                threshold=threshold,
                extra=kwargs,
                namespace_version=namespace_version,
            )
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached
        result = self._memory.search(
            query,
            user_id=user_id,
            limit=limit,
            filters=filters,
            threshold=threshold,
            **kwargs,
        )
        if self._cache and cache_key:
            self._cache.set(cache_key, result)
        return result


def _build_cache_key(
    *,
    query: str,
    user_id: str,
    limit: int,
    filters: Optional[Dict[str, Any]],
    threshold: Optional[float],
    extra: Dict[str, Any],
    namespace_version: int = 0,
) -> str:
    payload = {
        "query": query,
        "user_id": user_id,
        "namespace_version": namespace_version,
        "limit": limit,
        "filters": filters or {},
        "threshold": threshold,
        "extra": extra,
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _build_cache() -> Optional[MultiLevelCache]:
    if os.getenv("JKMEM_CACHE_ENABLED", "1") != "1":
        return None
    l1_capacity = int(os.getenv("JKMEM_CACHE_L1_CAPACITY", "512"))
    l1_ttl = int(os.getenv("JKMEM_CACHE_L1_TTL", "300"))
    l1 = LruCache(capacity=l1_capacity, ttl_seconds=l1_ttl)

    l2_path = os.getenv("JKMEM_CACHE_L2_PATH", "data/cache/search_cache.db")
    l2_ttl = int(os.getenv("JKMEM_CACHE_L2_TTL", "900"))
    l2 = None
    if os.getenv("JKMEM_CACHE_L2_ENABLED", "1") == "1":
        l2 = SqliteCache(l2_path, ttl_seconds=l2_ttl)
    return MultiLevelCache(l1, l2)


def _project_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _resolve_sqlite_path() -> str:
    default_path = os.path.join(_project_root(), "data", "memory", "memories.db")
    path = os.getenv("JKMEM_SQLITE_PATH", default_path)
    if not os.path.isabs(path):
        path = os.path.join(_project_root(), path)
    return path


def get_memory_backend() -> Any:
    if os.getenv("JKMEM_USE_SQLITE") == "1":
        return SqliteBackend()

    if os.getenv("JKMEM_USE_MEM0", "0") == "1":
        try:
            return Mem0Backend()
        except Exception as exc:
            raise RuntimeError(
                "mem0 backend requested but mem0 is not installed or configured. "
                "Run `pip install -r requirements.txt` and set mem0 env vars."
            ) from exc

    return InMemoryBackend()
