import hashlib
import json
import os
import re
import sqlite3
import threading
from typing import Any, Dict, List, Optional

from jkmem.cache import LruCache, MultiLevelCache, SqliteCache
from jkmem.mem0_config import build_mem0_config


class InMemoryBackend:
    def __init__(self) -> None:
        self._entries: List[Dict[str, str]] = []

    def add(
        self,
        messages: List[Dict[str, str]],
        user_id: str = "default",
        metadata: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> None:
        for msg in messages:
            if msg.get("role") == "assistant":
                content = msg.get("content", "")
                if content:
                    entry: Dict[str, Any] = {"user_id": user_id, "memory": content}
                    if metadata:
                        entry.update(metadata)
                    self._entries.append(entry)

    def search(
        self,
        query: str,
        user_id: str = "default",
        limit: int = 3,
        filters: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Dict[str, Any]:
        # Simple simplistic "semantic" search:
        # 1. Exact/Substring matches first
        # 2. If few matches, include recent conversation history as "Short Term Memory"
        
        query_lower = query.lower()
        matches = []
        user_entries = [e for e in self._entries if e.get("user_id") == user_id]
        
        # 1. Search content
        for entry in user_entries:
            if filters:
                if any(entry.get(key) != value for key, value in filters.items()):
                    continue
            
            # Substring match
            if query_lower in entry["memory"].lower():
                matches.append(entry)
        
        fallback_recent = os.getenv("JKMEM_SEARCH_FALLBACK_RECENT", "0") == "1"

        # 2. Optional fallback with recent context.
        if fallback_recent and len(matches) < limit:
             fallback_entries = user_entries
             if filters:
                fallback_entries = [
                    entry for entry in user_entries
                    if all(entry.get(key) == value for key, value in filters.items())
                ]
             # Get recent entries that aren't already matched
             # Reverse to get most recent
             for entry in reversed(fallback_entries):
                if entry not in matches:
                    matches.append(entry)
                    if len(matches) >= limit:
                        break
        
        return {"results": matches[:limit]}


class SqliteBackend:
    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path or _resolve_sqlite_path()
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path)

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
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._ensure_column(conn, "patient_id", "TEXT")
            self._ensure_column(conn, "encounter_id", "TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_user_id ON memory_entries(user_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_user_patient ON memory_entries(user_id, patient_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_entries_user_encounter ON memory_entries(user_id, encounter_id)"
            )
            self._init_fts(conn)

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
            # FTS5 can be unavailable on minimal sqlite builds.
            return

    def add(
        self,
        messages: List[Dict[str, str]],
        user_id: str = "default",
        metadata: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> None:
        entries: List[tuple[str, str, str, Optional[str], Optional[str]]] = []
        metadata_obj = metadata or {}
        patient_id = metadata_obj.get("patient_id")
        encounter_id = metadata_obj.get("encounter_id")
        for msg in messages:
            if msg.get("role") == "assistant":
                content = msg.get("content", "")
                if content:
                    entries.append(
                        (
                            user_id,
                            content,
                            json.dumps(metadata_obj),
                            str(patient_id) if patient_id is not None else None,
                            str(encounter_id) if encounter_id is not None else None,
                        )
                    )
        if not entries:
            return
        with self._lock:
            with self._connect() as conn:
                for entry in entries:
                    cursor = conn.execute(
                        """
                        INSERT INTO memory_entries (user_id, memory, metadata, patient_id, encounter_id)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        entry,
                    )
                    row_id = cursor.lastrowid
                    if row_id is None:
                        continue
                    try:
                        conn.execute(
                            "INSERT INTO memory_entries_fts(rowid, memory) VALUES (?, ?)",
                            (row_id, entry[1]),
                        )
                    except sqlite3.OperationalError:
                        # FTS not enabled in this sqlite build.
                        pass

    def _row_to_entry(self, row: tuple[Any, ...]) -> Dict[str, Any]:
        _, row_user, memory, metadata_raw, patient_id, encounter_id = row
        metadata_obj: Dict[str, Any] = {}
        if metadata_raw:
            try:
                metadata_obj = json.loads(metadata_raw)
            except json.JSONDecodeError:
                metadata_obj = {}
        entry: Dict[str, Any] = {
            "user_id": row_user,
            "memory": memory,
            "metadata": metadata_obj,
            "patient_id": patient_id,
            "encounter_id": encounter_id,
        }
        entry.update(metadata_obj)
        return entry

    def _fts_query(self, query: str) -> Optional[str]:
        tokens = re.findall(r"[A-Za-z0-9_\u4e00-\u9fff]+", query)
        if not tokens:
            return None
        return " OR ".join(tokens)

    def search(
        self,
        query: str,
        user_id: str = "default",
        limit: int = 3,
        filters: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Dict[str, Any]:
        filters = filters or {}
        patient_filter = filters.get("patient_id")
        encounter_filter = filters.get("encounter_id")
        params: List[Any] = [user_id]
        base_where = "m.user_id = ?"
        if patient_filter is not None:
            base_where += " AND m.patient_id = ?"
            params.append(str(patient_filter))
        if encounter_filter is not None:
            base_where += " AND m.encounter_id = ?"
            params.append(str(encounter_filter))

        like_query = f"%{query.lower()}%"
        result_rows: List[tuple[Any, ...]] = []

        with self._lock:
            with self._connect() as conn:
                fts_query = self._fts_query(query)
                if fts_query:
                    try:
                        fts_rows = conn.execute(
                            f"""
                            SELECT m.id, m.user_id, m.memory, m.metadata, m.patient_id, m.encounter_id
                            FROM memory_entries m
                            JOIN memory_entries_fts f ON f.rowid = m.id
                            WHERE {base_where} AND f.memory_entries_fts MATCH ?
                            ORDER BY bm25(f), m.id DESC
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
                        SELECT m.id, m.user_id, m.memory, m.metadata, m.patient_id, m.encounter_id
                        FROM memory_entries m
                        WHERE {base_where} AND lower(m.memory) LIKE ?
                        ORDER BY m.id DESC
                        LIMIT ?
                        """,
                        params + [like_query, limit],
                    ).fetchall()
                    existing_ids = {row[0] for row in result_rows}
                    for row in like_rows:
                        if row[0] not in existing_ids:
                            result_rows.append(row)
                            existing_ids.add(row[0])

                if len(result_rows) < limit:
                    fallback_recent = os.getenv("JKMEM_SEARCH_FALLBACK_RECENT", "0") == "1"
                    if fallback_recent:
                        fallback_rows = conn.execute(
                            f"""
                            SELECT m.id, m.user_id, m.memory, m.metadata, m.patient_id, m.encounter_id
                            FROM memory_entries m
                            WHERE {base_where}
                            ORDER BY m.id DESC
                            LIMIT ?
                            """,
                            params + [limit],
                        ).fetchall()
                        existing_ids = {row[0] for row in result_rows}
                        for row in fallback_rows:
                            if row[0] not in existing_ids:
                                result_rows.append(row)
                                existing_ids.add(row[0])
                            if len(result_rows) >= limit:
                                break

        entries = [self._row_to_entry(row) for row in result_rows[:limit]]
        return {"results": entries}


class Mem0Backend:
    def __init__(self) -> None:
        from mem0 import Memory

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
