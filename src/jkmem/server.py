import os
import logging
from typing import Dict, Any, Optional
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from jkmem.agent import MemoryAgent
from jkmem.llm import call_llm
from jkmem.memory_backends import get_memory_backend
from jkmem.medical.report_parser import ReportService
from jkmem.graph_store import get_graph_store

logger = logging.getLogger(__name__)
app = FastAPI(title="AskBob Medical Agent", version="1.1.0")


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

class ChatRequest(BaseModel):
    message: str
    user_id: str = "default"
    metadata: Optional[Dict[str, Any]] = None

class ReportRequest(BaseModel):
    report_text: str
    user_id: str = "default"
    patient_id: str
    title: Optional[str] = None

@app.on_event("startup")
async def startup_event():
    global agent, report_service, graph_store
    try:
        memory = get_memory_backend()
        try:
            graph_store = get_graph_store()
        except Exception as exc:
            graph_store = None
            logger.warning("Graph store initialization skipped: %s", exc)

        # Initialize Agent
        agent = MemoryAgent(memory=memory, llm_fn=call_llm, graph_store=graph_store)
        report_service = ReportService(memory_backend=memory, graph_store=graph_store)
        logger.info("Backend initialized successfully.")
    except Exception:
        logger.exception("Error initializing backend")


@app.on_event("shutdown")
async def shutdown_event():
    if graph_store:
        graph_store.close()

@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "agent_initialized": agent is not None,
        "auth_enabled": bool(_load_api_keys()),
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
