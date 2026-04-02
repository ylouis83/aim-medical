import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional

Message = Dict[str, str]
_WORD_RE = re.compile(r"[A-Za-z0-9_\u4e00-\u9fff]+")


def _extract_results(memories: Any) -> List[Dict[str, Any]]:
    if isinstance(memories, dict):
        raw = memories.get("results", [])
    elif isinstance(memories, list):
        raw = memories
    else:
        raw = []
    return [item for item in raw if isinstance(item, dict)]


def _tokenize(text: str) -> set[str]:
    return {token.lower() for token in _WORD_RE.findall(text)}


def _score_entry(query_tokens: set[str], entry: Dict[str, Any]) -> float:
    text = " ".join(
        str(part)
        for part in (
            entry.get("memory"),
            entry.get("l1_summary"),
            entry.get("l0_summary"),
            entry.get("data"),
            entry.get("text"),
        )
        if part
    )
    if not text:
        return 0.0
    entry_tokens = _tokenize(text)
    if not entry_tokens:
        return 0.0
    overlap = len(query_tokens.intersection(entry_tokens))
    return overlap / max(len(query_tokens), 1)


def _rerank_memories(query: str, entries: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    query_tokens = _tokenize(query)
    if not query_tokens:
        return entries[:limit]
    ranked = sorted(entries, key=lambda item: _score_entry(query_tokens, item), reverse=True)
    return ranked[:limit]


def _format_memories(memories: Any) -> str:
    results = _extract_results(memories)

    lines = []
    for entry in results:
        text = (
            entry.get("l1_summary")
            or entry.get("l0_summary")
            or entry.get("memory")
            or entry.get("data")
            or entry.get("text")
        )
        if text:
            lines.append(f"- {text}")

    return "\n".join(lines) if lines else "- (none)"


def _format_graph_context(graph_context: Optional[Dict[str, Any]]) -> str:
    if not graph_context:
        return "- (none)"

    meds = graph_context.get("active_medications", [])
    timeline = graph_context.get("timeline", [])
    med_text = ", ".join(str(item.get("name") or item.get("medication_id")) for item in meds[:5]) or "none"
    timeline_text = ", ".join(
        f"{item.get('event_type')}:{item.get('ref_id')}" for item in timeline[:8]
    ) or "none"
    return f"- active_medications: {med_text}\n- recent_timeline: {timeline_text}"


def _safe_chat_memory_text(message: str) -> Optional[str]:
    cleaned = " ".join(message.strip().split())
    if not cleaned:
        return None
    return f"PatientStatement: {cleaned[:500]}"


def _actor_role_value(metadata: Optional[Dict[str, Any]]) -> Optional[str]:
    if not metadata:
        return None
    actor_role = metadata.get("actor_role")
    if actor_role is None:
        return None
    if hasattr(actor_role, "value"):
        actor_role = actor_role.value
    return str(actor_role).strip().lower() or None


def _should_persist_chat_memory(metadata: Optional[Dict[str, Any]]) -> bool:
    return _actor_role_value(metadata) == "patient"


def _resolve_patient_id(metadata: Optional[Dict[str, Any]], filters: Optional[Dict[str, Any]]) -> Optional[str]:
    if filters and filters.get("patient_id"):
        return str(filters["patient_id"])
    if metadata and metadata.get("patient_id"):
        return str(metadata["patient_id"])
    return None


class MemoryAgent:
    def __init__(
        self,
        memory: Any,
        llm_fn: Callable[[str, str], str],
        *,
        graph_store: Optional[Any] = None,
    ) -> None:
        self._memory = memory
        self._llm_fn = llm_fn
        self._graph = graph_store
        self._retrieval_limit = int(os.getenv("JKMEM_RETRIEVAL_LIMIT", "5"))
        self._graph_timeline_limit = int(os.getenv("JKMEM_GRAPH_TIMELINE_LIMIT", "10"))

    def _load_graph_context(self, *, user_id: str, patient_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not self._graph or not patient_id:
            return None
        try:
            return {
                "active_medications": self._graph.get_active_medications(patient_id, user_id=user_id),
                "timeline": self._graph.get_patient_timeline(
                    patient_id, user_id=user_id, limit=self._graph_timeline_limit
                ),
            }
        except Exception as exc:
            logging.warning("Graph context lookup failed: %s", exc)
            return None

    def respond(
        self,
        message: str,
        user_id: str = "default",
        *,
        metadata: Optional[Dict[str, Any]] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        merged_filters: Dict[str, Any] = dict(filters or {})
        if metadata:
            for key in ("patient_id", "encounter_id"):
                if metadata.get(key) and key not in merged_filters:
                    merged_filters[key] = metadata[key]

        memories = self._memory.search(
            query=message, user_id=user_id, limit=self._retrieval_limit, filters=merged_filters or None
        )
        memory_results = _extract_results(memories)
        memory_results = _rerank_memories(message, memory_results, limit=self._retrieval_limit)
        memories_text = _format_memories({"results": memory_results})
        graph_context = self._load_graph_context(
            user_id=user_id,
            patient_id=_resolve_patient_id(metadata, merged_filters),
        )
        system_prompt = (
            "You are a helpful medical assistant. Use verified memory and graph context when relevant.\n"
            "If context is insufficient, say uncertainty and ask clarifying questions.\n"
            f"Memories:\n{memories_text}\n"
            f"Graph Context:\n{_format_graph_context(graph_context)}"
        )
        response = self._llm_fn(system_prompt, message)

        safe_text = _safe_chat_memory_text(message) if _should_persist_chat_memory(metadata) else None
        if safe_text:
            safe_metadata = dict(metadata or {})
            safe_metadata.setdefault("source_type", "chat")
            safe_metadata.setdefault("actor_role", "patient")
            safe_metadata.setdefault("confidence", 0.6)
            try:
                self._memory.add(
                    [{"role": "assistant", "content": safe_text}],
                    user_id=user_id,
                    metadata=safe_metadata,
                    infer=False,
                )
            except Exception as exc:
                logging.warning("Failed to persist safe memory: %s", exc)
        return {
            "content": response,
            "memories": memory_results,
            "graph_context": graph_context or {},
        }
