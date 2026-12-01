"""
main.py - FastAPI backend for the AI City Assistant agent.

Run with:  uvicorn main:app --reload

Environment variables (loaded from .env):
    GROQ_API_KEY, OPENWEATHER_API_KEY, TAVILY_API_KEY   (required)
    CORS_ORIGINS            comma-separated list (optional)
    SESSION_TTL_MINUTES     default 1440 (optional)
    APPROVAL_TTL_MINUTES    default 15 (optional)
    FRONTEND_DIR            folder with index.html (default: ./frontend or ./static next to main.py)

Keys are read from a .env file located NEXT TO main.py (not the shell's cwd).

The frontend is served by this app at  http://127.0.0.1:8000/app/

Human approval design
---------------------
The original `human_approval` middleware calls input(), which is a terminal
prompt and cannot work over HTTP. This file therefore implements a real
pending-approval workflow built on LangGraph's interrupt/resume mechanism
(HumanInTheLoopMiddleware + a checkpointer), which requires a small change in
agents.py (see the notes after this file).

If agents.py still has the terminal-based middleware (no checkpointer), this
backend FAILS CLOSED: /chat returns 503 instead of running the agent. It never
auto-approves and never fakes approval.

Conversation history is managed explicitly here and passed on every turn. The
checkpointer is used only to hold interrupted-run state, so each turn gets its
own unique thread_id and history is never duplicated.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from langgraph.types import Command
from pydantic import BaseModel, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
load_dotenv(ENV_FILE)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

APP_NAME = "AI City Assistant API"
AGENT_NAME = "City Assistant"
APP_VERSION = "1.0.0"

REQUIRED_ENV_VARS: tuple[str, ...] = (
    "GROQ_API_KEY",
    "OPENWEATHER_API_KEY",
    "TAVILY_API_KEY",
)

DEFAULT_CORS_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5500",  # VS Code Live Server
    "http://127.0.0.1:5500",
    "http://localhost:8000",  # frontend served by this app (/app/)
    "http://127.0.0.1:8000",
]
CORS_ORIGINS: list[str] = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", ",".join(DEFAULT_CORS_ORIGINS)).split(",")
    if origin.strip()
]

SESSION_TTL = timedelta(minutes=int(os.getenv("SESSION_TTL_MINUTES", "1440")))
APPROVAL_TTL = timedelta(minutes=int(os.getenv("APPROVAL_TTL_MINUTES", "15")))


def _find_frontend_dir() -> Path:
    """FRONTEND_DIR if set, else the first of ./frontend or ./static that has an index.html."""
    configured = os.getenv("FRONTEND_DIR")
    if configured:
        return Path(configured)
    for name in ("frontend", "static"):
        candidate = BASE_DIR / name
        if (candidate / "index.html").is_file():
            return candidate
    return BASE_DIR / "frontend"


FRONTEND_DIR = _find_frontend_dir()
FRONTEND_MOUNT_PATH = "/app"
MAX_SESSIONS = 1000
MAX_HISTORY_MESSAGES = 40  # user + assistant messages kept per session
MAX_MESSAGE_LENGTH = 4000

SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("city_assistant")


# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat()


_APPID_PATTERN = re.compile(r"(appid|api_key|apikey|key|token)=([^&\s]+)", re.IGNORECASE)


def redact(text: str) -> str:
    """Remove secret values and key-like query params from text before logging."""
    for name in REQUIRED_ENV_VARS:
        value = os.getenv(name)
        if value and len(value) >= 6:
            text = text.replace(value, "[REDACTED]")
    return _APPID_PATTERN.sub(r"\1=[REDACTED]", text)


def missing_env_vars() -> list[str]:
    return [name for name in REQUIRED_ENV_VARS if not os.getenv(name)]


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class AppError(Exception):
    """Application error with a safe, client-facing message."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return chain


def classify_exception(exc: Exception) -> AppError:
    """Map arbitrary agent/tool exceptions to safe AppErrors (no secrets leaked)."""
    chain = _exception_chain(exc)
    modules = [type(e).__module__.lower() for e in chain]
    names = [type(e).__name__.lower() for e in chain]
    text = " ".join(str(e).lower() for e in chain)

    if any(m.startswith("tavily") for m in modules) or "tavily" in text:
        return AppError(502, "news_service_error", "The news service (Tavily) failed. Please try again later.")
    if any(m.startswith("requests") or m.startswith("urllib3") for m in modules) or "openweather" in text:
        return AppError(502, "weather_service_error", "The weather service (OpenWeatherMap) failed. Please try again later.")
    if any(m.startswith("groq") for m in modules) or any(m.startswith("langchain_groq") for m in modules):
        if any("ratelimit" in n for n in names):
            return AppError(429, "llm_rate_limited", "The language model is rate limited. Please retry shortly.")
        return AppError(502, "llm_service_error", "The language model service failed. Please try again later.")
    return AppError(500, "agent_execution_error", "The agent failed to process the request.")


# --------------------------------------------------------------------------- #
# Pydantic models
# --------------------------------------------------------------------------- #


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=MAX_MESSAGE_LENGTH, examples=["What is the weather in Ahmedabad?"])
    session_id: str | None = Field(default=None, pattern=SESSION_ID_PATTERN)

    @field_validator("message")
    @classmethod
    def message_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("message must not be empty")
        return value


class ApprovalDecision(BaseModel):
    approve: bool
    message: str | None = Field(default=None, max_length=500)


class ApprovalRequest(BaseModel):
    approval_id: str = Field(..., min_length=8, max_length=64)
    session_id: str = Field(..., pattern=SESSION_ID_PATTERN)
    decisions: list[ApprovalDecision] = Field(
        ..., min_length=1, description="One decision per pending action, in the same order."
    )


class PendingAction(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    description: str | None = None


class ApprovalInfo(BaseModel):
    approval_id: str
    expires_at: str
    actions: list[PendingAction]


class ChatResponse(BaseModel):
    success: bool = True
    user_message: str
    response: str | None = None
    agent: str = AGENT_NAME
    timestamp: str
    session_id: str
    status: str = Field(description="'completed' or 'approval_required'")
    approval: ApprovalInfo | None = None


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    success: bool = False
    error: ErrorDetail
    timestamp: str


class RootResponse(BaseModel):
    name: str
    version: str
    message: str
    status: str
    endpoints: list[dict[str, str]]


class HealthResponse(BaseModel):
    status: str
    backend: str
    agent_initialized: bool
    approval_mode: str
    api_keys_configured: dict[str, bool]
    startup_error: str | None
    timestamp: str


# --------------------------------------------------------------------------- #
# In-memory state (single-process; use Redis/DB for multi-worker deployments)
# --------------------------------------------------------------------------- #


@dataclass
class Session:
    messages: list[dict[str, str]] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_id: str | None = None
    last_used: datetime = field(default_factory=utc_now)


@dataclass
class PendingApproval:
    session_id: str
    thread_id: str
    user_message: str
    actions: list[PendingAction]
    expires_at: datetime


@dataclass
class AppState:
    agent: Any = None
    approval_mode: str = "unknown"  # "http_interrupt" | "unsupported" | "unknown"
    startup_error: str | None = None
    sessions: dict[str, Session] = field(default_factory=dict)
    pending: dict[str, PendingApproval] = field(default_factory=dict)


state = AppState()


def prune_state() -> None:
    """Drop expired approvals and idle sessions; cap total session count."""
    now = utc_now()

    for approval_id, pending in list(state.pending.items()):
        if pending.expires_at <= now:
            state.pending.pop(approval_id, None)
            release_thread(pending.thread_id)
            session = state.sessions.get(pending.session_id)
            if session and session.pending_id == approval_id:
                session.pending_id = None

    for session_id, session in list(state.sessions.items()):
        idle = now - session.last_used > SESSION_TTL
        if idle and session.pending_id is None and not session.lock.locked():
            state.sessions.pop(session_id, None)

    overflow = len(state.sessions) - MAX_SESSIONS
    if overflow > 0:
        candidates = sorted(
            (s for s in state.sessions.items() if s[1].pending_id is None and not s[1].lock.locked()),
            key=lambda item: item[1].last_used,
        )
        for session_id, _ in candidates[:overflow]:
            state.sessions.pop(session_id, None)


def get_or_create_session(session_id: str) -> Session:
    session = state.sessions.get(session_id)
    if session is None:
        session = Session()
        state.sessions[session_id] = session
    session.last_used = utc_now()
    return session


def release_thread(thread_id: str) -> None:
    """Delete a finished/abandoned run's checkpoints so memory does not grow forever."""
    saver = getattr(state.agent, "checkpointer", None)
    delete = getattr(saver, "delete_thread", None)
    if callable(delete):
        try:
            delete(thread_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not release thread: %s", type(exc).__name__)


# --------------------------------------------------------------------------- #
# Agent helpers
# --------------------------------------------------------------------------- #


def _load_agent() -> Any:
    # Imported lazily so missing keys / import errors are reported cleanly.
    from agents import agent as city_agent  # noqa: PLC0415

    return city_agent


def require_ready() -> None:
    if state.agent is None:
        raise AppError(503, "agent_unavailable", "The agent is not initialized. Check server configuration.")
    if state.approval_mode != "http_interrupt":
        raise AppError(
            503,
            "approval_not_supported",
            "The agent uses terminal-based approval (input()), which cannot work over HTTP. "
            "Update agents.py to use HumanInTheLoopMiddleware with a checkpointer. "
            "Refusing to run tools without explicit approval.",
        )


async def run_agent(agent_input: Any, thread_id: str) -> dict[str, Any]:
    """Run the synchronous agent in a worker thread so the event loop stays free."""
    config = {"configurable": {"thread_id": thread_id}}
    try:
        return await asyncio.to_thread(state.agent.invoke, agent_input, config)
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Agent execution failed: %s: %s", type(exc).__name__, redact(str(exc)))
        release_thread(thread_id)
        raise classify_exception(exc) from None


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return ""


def extract_final_text(result: Any) -> str:
    messages = result.get("messages") if isinstance(result, dict) else None
    if not messages:
        raise AppError(500, "empty_agent_result", "The agent returned no messages.")
    for message in reversed(messages):
        if getattr(message, "type", None) == "ai":
            text = _content_to_text(getattr(message, "content", "")).strip()
            if text:
                return text
    raise AppError(500, "empty_agent_result", "The agent returned an empty response.")


def extract_pending_actions(result: Any) -> list[PendingAction] | None:
    """Return pending tool actions if the run was interrupted, else None."""
    interrupts = result.get("__interrupt__") if isinstance(result, dict) else None
    if not interrupts:
        return None

    actions: list[PendingAction] = []
    for item in interrupts:
        value = getattr(item, "value", item)
        requests = value.get("action_requests", []) if isinstance(value, dict) else []
        for req in requests:
            if not isinstance(req, dict):
                continue
            args = req.get("args") or {}
            actions.append(
                PendingAction(
                    name=str(req.get("name", "unknown")),
                    args=args if isinstance(args, dict) else {},
                    description=req.get("description"),
                )
            )
    if not actions:
        # Interrupted but we cannot describe it: nothing was executed, so fail safely.
        raise AppError(500, "unrecognized_interrupt", "The agent paused in an unrecognized state.")
    return actions


def finalize_turn(
    session_id: str,
    session: Session,
    thread_id: str,
    user_message: str,
    result: dict[str, Any],
) -> ChatResponse:
    """Turn an agent result into either a completed reply or a pending approval."""
    actions = extract_pending_actions(result)

    if actions is not None:
        approval_id = uuid.uuid4().hex
        expires_at = utc_now() + APPROVAL_TTL
        state.pending[approval_id] = PendingApproval(
            session_id=session_id,
            thread_id=thread_id,
            user_message=user_message,
            actions=actions,
            expires_at=expires_at,
        )
        session.pending_id = approval_id
        return ChatResponse(
            user_message=user_message,
            response=None,
            timestamp=iso_now(),
            session_id=session_id,
            status="approval_required",
            approval=ApprovalInfo(
                approval_id=approval_id,
                expires_at=expires_at.isoformat(),
                actions=actions,
            ),
        )

    release_thread(thread_id)  # run finished: its checkpoints are no longer needed
    reply = extract_final_text(result)
    session.messages.extend(
        [
            {"role": "user", "content": user_message},
            {"role": "assistant", "content": reply},
        ]
    )
    if len(session.messages) > MAX_HISTORY_MESSAGES:
        session.messages = session.messages[-MAX_HISTORY_MESSAGES:]
    session.pending_id = None
    session.last_used = utc_now()
    return ChatResponse(
        user_message=user_message,
        response=reply,
        timestamp=iso_now(),
        session_id=session_id,
        status="completed",
    )


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    missing = missing_env_vars()
    if missing:
        state.startup_error = (
            "Missing required environment variables: " + ", ".join(missing)
            + ". Add them to a .env file next to main.py."
        )
        logger.error(
            "%s (looked for %s: %s)", state.startup_error, ENV_FILE,
            "file found but keys missing/misnamed" if ENV_FILE.is_file() else "FILE NOT FOUND",
        )
    else:
        try:
            state.agent = await asyncio.to_thread(_load_agent)
            if getattr(state.agent, "checkpointer", None) is not None:
                state.approval_mode = "http_interrupt"
                logger.info("Agent initialized with HTTP-compatible approval (interrupt/resume).")
            else:
                state.approval_mode = "unsupported"
                state.startup_error = (
                    "Agent has no checkpointer: terminal-based approval detected. "
                    "/chat is disabled until agents.py is updated."
                )
                logger.warning(state.startup_error)
        except Exception as exc:  # noqa: BLE001
            state.agent = None
            state.startup_error = f"Agent initialization failed ({type(exc).__name__})."
            logger.error("Agent initialization failed: %s: %s", type(exc).__name__, redact(str(exc)))
    yield
    state.sessions.clear()
    state.pending.clear()


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# --------------------------------------------------------------------------- #
# Exception handlers
# --------------------------------------------------------------------------- #


def error_json(status_code: int, code: str, message: str) -> JSONResponse:
    body = ErrorResponse(error=ErrorDetail(code=code, message=message), timestamp=iso_now())
    return JSONResponse(status_code=status_code, content=body.model_dump())


@app.exception_handler(AppError)
async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
    return error_json(exc.status_code, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # Do not echo submitted input back; report field and reason only.
    problems = [
        f"{'.'.join(str(p) for p in err.get('loc', []) if p != 'body')}: {err.get('msg', 'invalid')}"
        for err in exc.errors()
    ]
    return error_json(422, "invalid_request", "Invalid request. " + "; ".join(problems))


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    return error_json(exc.status_code, "http_error", str(exc.detail))


@app.exception_handler(Exception)
async def handle_unexpected_error(_: Request, exc: Exception) -> JSONResponse:
    logger.error("Unhandled error: %s: %s", type(exc).__name__, redact(str(exc)))
    return error_json(500, "internal_server_error", "An unexpected server error occurred.")


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #

ENDPOINTS: list[dict[str, str]] = [
    {"method": "GET", "path": "/", "description": "API information"},
    {"method": "GET", "path": "/health", "description": "Health check"},
    {"method": "POST", "path": "/chat", "description": "Send a message to the city assistant"},
    {"method": "POST", "path": "/chat/approve", "description": "Approve or reject pending tool calls"},
    {"method": "GET", "path": "/docs", "description": "Interactive API documentation"},
    {"method": "GET", "path": "/app/", "description": "Web frontend (served from the frontend folder)"},
]


@app.get("/", response_model=None)
async def root(request: Request) -> Response:
    """Browsers (Accept: text/html) are sent to the web app; API clients get JSON."""
    wants_html = "text/html" in request.headers.get("accept", "")
    if wants_html and (FRONTEND_DIR / "index.html").is_file():
        return RedirectResponse(url=f"{FRONTEND_MOUNT_PATH}/")

    healthy = state.agent is not None and state.approval_mode == "http_interrupt"
    body = RootResponse(
        name=APP_NAME,
        version=APP_VERSION,
        message=f"Welcome to the {APP_NAME}. Ask about weather or news for a city.",
        status="running" if healthy else "degraded",
        endpoints=ENDPOINTS,
    )
    return JSONResponse(content=body.model_dump())


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    agent_ready = state.agent is not None
    fully_ready = agent_ready and state.approval_mode == "http_interrupt"
    return HealthResponse(
        status="ok" if fully_ready else "degraded",
        backend="running",
        agent_initialized=agent_ready,
        approval_mode=state.approval_mode,
        # Reports configuration only (booleans); does not call external APIs.
        api_keys_configured={name: bool(os.getenv(name)) for name in REQUIRED_ENV_VARS},
        startup_error=state.startup_error,
        timestamp=iso_now(),
    )


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest) -> ChatResponse:
    require_ready()
    prune_state()

    session_id = request.session_id or str(uuid.uuid4())
    session = get_or_create_session(session_id)

    async with session.lock:
        if session.pending_id is not None and session.pending_id in state.pending:
            raise AppError(
                409,
                "approval_pending",
                f"This session has a tool call awaiting approval (approval_id={session.pending_id}). "
                "Resolve it via POST /chat/approve first.",
            )
        session.pending_id = None

        # Explicit history management: replay stored history plus the new message.
        agent_messages = [*session.messages, {"role": "user", "content": request.message}]
        # Unique thread per turn: the checkpointer only stores interrupt state,
        # so history is never duplicated by the checkpointer.
        thread_id = f"{session_id}:{uuid.uuid4().hex}"

        result = await run_agent({"messages": agent_messages}, thread_id)
        return finalize_turn(session_id, session, thread_id, request.message, result)


@app.post("/chat/approve", response_model=ChatResponse)
async def approve(request: ApprovalRequest) -> ChatResponse:
    require_ready()
    prune_state()

    pending = state.pending.get(request.approval_id)
    if pending is None or pending.session_id != request.session_id:
        raise AppError(404, "approval_not_found", "Approval request not found or expired.")

    session = state.sessions.get(request.session_id)
    if session is None:
        raise AppError(404, "session_not_found", "Session not found or expired.")

    if len(request.decisions) != len(pending.actions):
        raise AppError(
            422,
            "decision_count_mismatch",
            f"Expected {len(pending.actions)} decision(s), received {len(request.decisions)}.",
        )

    async with session.lock:
        # Re-check under the lock and pop so one approval can only be used once.
        pending = state.pending.pop(request.approval_id, None)
        if pending is None:
            raise AppError(404, "approval_not_found", "Approval request not found or expired.")
        session.pending_id = None

        decisions: list[dict[str, str]] = []
        for decision in request.decisions:
            if decision.approve:
                decisions.append({"type": "approve"})
            else:
                decisions.append({"type": "reject", "message": decision.message or "Tool call rejected by user."})

        result = await run_agent(Command(resume={"decisions": decisions}), pending.thread_id)
        return finalize_turn(request.session_id, session, pending.thread_id, pending.user_message, result)


# --------------------------------------------------------------------------- #
# Frontend (static files)
# --------------------------------------------------------------------------- #
# Mounted last so it never shadows the API routes above. Serving the UI from the
# same origin as the API also means the browser needs no CORS for it.

if (FRONTEND_DIR / "index.html").is_file():
    app.mount(FRONTEND_MOUNT_PATH, StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
else:
    logger.warning("Frontend not mounted: put index.html, style.css, script.js in %s", FRONTEND_DIR)
