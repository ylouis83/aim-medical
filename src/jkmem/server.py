import os
import logging
from typing import Dict, Any, Optional
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from jkmem.agent import MemoryAgent
from jkmem.llm import call_llm
from jkmem.memory_backends import get_memory_backend
from jkmem.medical.report_parser import ReportService
from jkmem.graph_store import get_graph_store

logger = logging.getLogger(__name__)
app = FastAPI(title="AskBob Medical Agent", version="1.2.0")


def _allowed_origins() -> list[str]:
    raw = os.getenv(
        "JKMEM_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000",
    )
    values = [item.strip() for item in raw.split(",") if item.strip()]
    return values or ["http://localhost:5173"]


def _load_api_keys() -> set[str]:
    raw = os.getenv("JKMEM_API_KEYS", "")
    return {item.strip() for item in raw.split(",") if item.strip()}


def _verify_api_key(
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    configured_keys = _load_api_keys()
    if not configured_keys:
        return

    token = x_api_key
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token or token not in configured_keys:
        raise HTTPException(status_code=401, detail="Unauthorized")

# Enable CORS for frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global State
agent: Optional[MemoryAgent] = None
report_service: Optional[ReportService] = None
graph_store: Optional[Any] = None
memory_backend: Optional[Any] = None
startup_error: Optional[str] = None

class ChatRequest(BaseModel):
    message: str
    user_id: str = "default"
    metadata: Optional[Dict[str, Any]] = None

class ReportRequest(BaseModel):
    report_text: str
    user_id: str = "default"
    patient_id: str
    encounter_id: Optional[str] = None
    title: Optional[str] = None


class MemorySearchRequest(BaseModel):
    query: str = Field(min_length=1)
    user_id: str = "default"
    limit: int = Field(default=10, ge=1, le=50)
    filters: Optional[Dict[str, Any]] = None


class MemoryMaintenanceRequest(BaseModel):
    user_id: Optional[str] = "default"
    filters: Optional[Dict[str, Any]] = None


def _build_filters(
    *,
    patient_id: Optional[str] = None,
    encounter_id: Optional[str] = None,
    state: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    filters: Dict[str, Any] = {}
    if patient_id:
        filters["patient_id"] = patient_id
    if encounter_id:
        filters["encounter_id"] = encounter_id
    if state:
        filters["state"] = state
    return filters or None


def _require_memory_backend() -> Any:
    if memory_backend is None:
        raise HTTPException(status_code=503, detail="Memory backend not initialized")
    return memory_backend


def _require_memory_capability(method_name: str) -> Any:
    backend = _require_memory_backend()
    method = getattr(backend, method_name, None)
    if not callable(method):
        raise HTTPException(
            status_code=501,
            detail=f"Memory backend does not support '{method_name}'",
        )
    return method

@app.on_event("startup")
async def startup_event():
    global agent, report_service, graph_store, memory_backend, startup_error
    startup_error = None
    try:
        memory_backend = get_memory_backend()
        try:
            graph_store = get_graph_store()
        except Exception as exc:
            graph_store = None
            logger.warning("Graph store initialization skipped: %s", exc)

        # Initialize Agent
        agent = MemoryAgent(memory=memory_backend, llm_fn=call_llm, graph_store=graph_store)
        report_service = ReportService(memory_backend=memory_backend, graph_store=graph_store)
        logger.info("Backend initialized successfully.")
    except Exception as exc:
        agent = None
        report_service = None
        graph_store = None
        memory_backend = None
        startup_error = str(exc)
        logger.exception("Error initializing backend")


@app.on_event("shutdown")
async def shutdown_event():
    if graph_store:
        graph_store.close()

@app.get("/health")
async def health_check():
    backend = memory_backend
    core_ready = agent is not None and backend is not None and report_service is not None
    return {
        "status": "ok" if core_ready and startup_error is None else "error",
        "agent_initialized": agent is not None,
        "report_service_initialized": report_service is not None,
        "auth_enabled": bool(_load_api_keys()),
        "startup_error": startup_error,
        "memory_backend": backend.__class__.__name__ if backend is not None else None,
        "memory_features": {
            "search": backend is not None and hasattr(backend, "search"),
            "list_recent": backend is not None and hasattr(backend, "list_recent"),
            "stats": backend is not None and hasattr(backend, "stats"),
            "run_maintenance": backend is not None and hasattr(backend, "run_maintenance"),
        },
    }

@app.post("/api/chat")
async def chat_endpoint(
    request: ChatRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verify_api_key(x_api_key=x_api_key, authorization=authorization)
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not initialized")
    
    try:
        result = agent.respond(
            message=request.message,
            user_id=request.user_id,
            metadata=request.metadata
        )
        # Handle both old str return (just in case) and new dict return
        if isinstance(result, str):
             return {"response": result, "memories": []}
        return {
            "response": result["content"],
            "memories": result["memories"],
            "graph_context": result.get("graph_context", {}),
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in /api/chat")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.post("/api/memory/search")
async def memory_search(
    request: MemorySearchRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verify_api_key(x_api_key=x_api_key, authorization=authorization)
    backend = _require_memory_backend()

    try:
        return backend.search(
            query=request.query,
            user_id=request.user_id,
            limit=request.limit,
            filters=request.filters,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in /api/memory/search")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/memory/recent")
async def memory_recent(
    user_id: str = "default",
    limit: int = 20,
    patient_id: Optional[str] = None,
    encounter_id: Optional[str] = None,
    state: Optional[str] = None,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verify_api_key(x_api_key=x_api_key, authorization=authorization)
    list_recent = _require_memory_capability("list_recent")

    try:
        return list_recent(
            user_id=user_id,
            limit=max(1, min(limit, 100)),
            filters=_build_filters(
                patient_id=patient_id,
                encounter_id=encounter_id,
                state=state,
            ),
            state=state,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in /api/memory/recent")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/memory/stats")
async def memory_stats(
    user_id: str = "default",
    patient_id: Optional[str] = None,
    encounter_id: Optional[str] = None,
    state: Optional[str] = None,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verify_api_key(x_api_key=x_api_key, authorization=authorization)
    get_stats = _require_memory_capability("stats")

    try:
        return get_stats(
            user_id=user_id,
            filters=_build_filters(
                patient_id=patient_id,
                encounter_id=encounter_id,
                state=state,
            ),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in /api/memory/stats")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.post("/api/memory/maintenance")
async def memory_maintenance(
    request: MemoryMaintenanceRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verify_api_key(x_api_key=x_api_key, authorization=authorization)
    run_maintenance = _require_memory_capability("run_maintenance")

    try:
        return run_maintenance(user_id=request.user_id, filters=request.filters)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in /api/memory/maintenance")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/api/upload_report")
async def upload_report(
    request: ReportRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verify_api_key(x_api_key=x_api_key, authorization=authorization)
    if not report_service:
        raise HTTPException(status_code=503, detail="Report service not initialized")
    
    try:
        result = report_service.parse_and_store(
            user_id=request.user_id,
            report_text=request.report_text,
            patient_id=request.patient_id,
            encounter_id=request.encounter_id,
            # document_id can be auto-generated
        )
        return {"status": "success", "data": result}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in /api/upload_report")
        raise HTTPException(status_code=500, detail="Internal server error")

if __name__ == "__main__":
    import uvicorn
    host = os.getenv("JKMEM_HOST", "0.0.0.0")
    port = int(os.getenv("JKMEM_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
