# AI City Assistant

A full-stack AI assistant that answers questions about Indian cities. It fetches live weather and the latest news through tools, and it asks the user for approval before running any tool.

- **Backend:** FastAPI wrapping a LangChain agent (Groq LLM, OpenWeatherMap, Tavily).
- **Frontend:** plain HTML, CSS and JavaScript with no frameworks, served by the backend itself.
- **Human-in-the-loop:** the agent pauses before each tool call and resumes only after the user approves or rejects it in the browser.

One command starts everything:

```bash
uvicorn main:app --reload
```

Then open **http://127.0.0.1:8000**. Browsers are redirected to the web app at `/app/`.

---

## Features

- Chat with an AI agent about weather, news and general city questions
- Live weather (OpenWeatherMap) and latest news (Tavily) as agent tools
- Approve or reject every tool call in a modal. Nothing runs without consent
- Separate chat sessions, with history kept in the backend (memory) and the browser (localStorage)
- Dark and light themes, responsive layout, backend status badge
- Safe rendering of AI output. Text is escaped before formatting, so it cannot inject HTML

---

## Project structure

```
AgentProject/
├── agents.py            # LangChain agent, tools, LLM, HTTP-compatible approval
├── main.py              # FastAPI backend (also serves the frontend)
├── requirements.txt
├── .env                 # API keys (never commit this)
├── README.md
└── static/              # frontend folder (a folder named "frontend" works too)
    ├── index.html       # structure, modals
    ├── style.css        # themes, layout, animations
    └── script.js        # API calls, sessions, approvals, rendering
```

- `agents.py`, `main.py` and `.env` must sit in the same folder.
- The frontend folder can be named `static` or `frontend`. `main.py` uses whichever contains `index.html`. Set `FRONTEND_DIR` in `.env` to use another location.
- The folder name never appears in the browser. The URL is always `/app/`.

---

## Tech stack, and why each piece is used

| Layer | Technology | Role | Why it was chosen |
|---|---|---|---|
| API server | **FastAPI** | HTTP endpoints, validation, docs, static files | Async-first, automatic OpenAPI docs at `/docs`, tight Pydantic integration |
| ASGI server | **Uvicorn** | Runs the FastAPI app | Fast, standard FastAPI server, with `--reload` for development |
| Validation | **Pydantic v2** | Request and response models | Rejects bad input before it reaches the agent. Same models produce the API docs |
| Config | **python-dotenv** | Loads `.env` | Keeps secrets out of source code |
| Agent framework | **LangChain 1.x** (`create_agent`) | Tool-calling agent loop | Handles the LLM, tool call, tool result and answer cycle |
| Agent runtime | **LangGraph** | Checkpointing, interrupt and resume | Lets a run pause for human approval and continue later |
| LLM | **Groq** with `openai/gpt-oss-120b` | Reasoning and tool selection | Very low-latency inference for a chat experience |
| Weather | **OpenWeatherMap API** | Current weather tool | Simple, reliable current-conditions endpoint |
| News | **Tavily Search API** | Latest news tool | Search API built for LLM agents, returns clean titles, URLs and snippets |
| HTTP client | **requests** | Weather API calls (10 second timeout) | Simple and sufficient for the synchronous tool |
| Frontend | **HTML5, CSS3, vanilla JS (ES6+)** | UI | No build step, nothing extra to install or maintain |

---

## Engineering explanation

### 1. Architecture

```
Browser  ──  http://127.0.0.1:8000/app/   (static files served by FastAPI)
   │  fetch + JSON (same origin, no CORS needed)
   ▼
FastAPI (main.py) ── validation, sessions, approvals, error mapping
   │  asyncio.to_thread
   ▼
LangChain agent (agents.py) ── LangGraph checkpointer
   ├── Groq LLM
   ├── get_weather ── OpenWeatherMap
   └── get_news ───── Tavily
```

`main.py` never rebuilds the agent. It imports the existing one (`from agents import agent`) once, at startup, using FastAPI's `lifespan` hook, and reuses it for every request.

### 2. Request flow

1. The browser sends `POST /chat` with `{message, session_id}`.
2. Pydantic validates the body: it trims the text, rejects empty messages and enforces a length limit and a safe session ID format.
3. The backend loads that session's stored history and appends the new message.
4. The agent runs in a worker thread (`asyncio.to_thread`) so the event loop is never blocked by synchronous LangChain code.
5. The agent either finishes with an answer (`status: "completed"`) or pauses because it wants to call a tool (`status: "approval_required"`).

### 3. Human approval over HTTP

A terminal prompt (`input()`) cannot work inside a web server, so approval uses LangGraph's interrupt and resume mechanism:

1. When the agent wants a tool, `HumanInTheLoopMiddleware` **pauses the run** and saves its state in the checkpointer. No tool has executed.
2. `/chat` returns the pending actions (tool name, arguments, description) and an `approval_id`.
3. The frontend shows a modal. The user clicks Approve or Reject.
4. The browser sends `POST /chat/approve`. The backend resumes the saved run with `Command(resume={"decisions": [...]})`.
5. Approved tools run. Rejected tools return a rejection message to the agent.

Safety properties:
- **Fail closed.** If the agent has no checkpointer, `/chat` returns `503` instead of running tools unapproved.
- **One-time use.** An `approval_id` is removed when used, so it cannot be replayed.
- **Expiry.** Approvals expire after `APPROVAL_TTL_MINUTES` (default 15).
- **Session binding.** An approval only works for the session that created it.
- A session with a pending approval rejects new messages with `409`.

### 4. Conversation memory

The backend stores each session's history itself and replays it to the agent on every turn. It does not depend on the agent remembering anything.

- History is a dictionary keyed by `session_id`, so sessions cannot mix.
- Only the last 40 messages are kept per session.
- Idle sessions expire after `SESSION_TTL_MINUTES` (default 24 hours), and the total number of sessions is capped at 1000.
- A per-session `asyncio.Lock` prevents two simultaneous requests from corrupting one session.
- The checkpointer holds only paused runs. Each turn gets a unique `thread_id`, and its checkpoints are deleted as soon as the run finishes, fails or its approval expires, so memory does not grow over time.

The browser keeps its own copy of the conversation in `localStorage`, so the UI survives a refresh. That copy is for display only. If the backend restarts, the browser still shows the old messages but the backend starts the session fresh.

### 5. Serving the frontend

- `main.py` mounts the frontend folder at `/app` after all API routes, so static files can never shadow an endpoint.
- `GET /` returns JSON for API clients. When the request comes from a browser (`Accept: text/html`), it redirects to `/app/`.
- `script.js` detects that it is served from `/app` and calls the API on its own origin, so changing the port needs no frontend changes.

### 6. Error handling and security

- Central handlers return one consistent JSON shape: `{"success": false, "error": {"code", "message"}, "timestamp"}`.
- Exceptions are classified into Tavily, weather, LLM, rate-limit and generic errors, each mapped to a suitable status code (`502`, `429`, `500`).
- Raw exception text is never sent to clients. Logs pass through a redaction function that strips API keys and `appid=`-style query parameters.
- `/health` only reports whether keys are configured (true or false), never their values.
- CORS is limited to an allow-list that is configurable through `CORS_ORIGINS`.
- The frontend escapes all AI output before adding its own formatting tags, and only `http` and `https` links are made clickable.

---

## Setup

### 1. Install

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
```

Use `python -m pip` (not bare `pip`) so packages go into the same Python that runs the server. Select the `.venv` interpreter in VS Code (`Cmd/Ctrl + Shift + P`, then `Python: Select Interpreter`) to remove yellow import underlines.

### 2. Environment variables

Create `.env` next to `main.py`. The file name must be exactly `.env` (not `.env.txt`). Do not use quotes around values.

```env
GROQ_API_KEY=your_groq_key
OPENWEATHER_API_KEY=your_openweather_key
TAVILY_API_KEY=your_tavily_key

# Optional
CORS_ORIGINS=http://localhost:3000,http://localhost:5173,http://127.0.0.1:5173,http://localhost:5500,http://127.0.0.1:5500,http://localhost:8000,http://127.0.0.1:8000
SESSION_TTL_MINUTES=1440
APPROVAL_TTL_MINUTES=15
FRONTEND_DIR=
```

The default CORS list already covers React and Vite dev servers, VS Code Live Server (port 5500) and the backend itself. Setting `CORS_ORIGINS` replaces the defaults, so include every origin you use.

### 3. Run

```bash
uvicorn main:app --reload
```

| URL | What it is |
|---|---|
| http://127.0.0.1:8000 | Opens the web app (redirects to `/app/`) |
| http://127.0.0.1:8000/docs | Interactive API docs |
| http://127.0.0.1:8000/health | Backend, agent and key status |

Terminal chat without the web UI (optional, asks for approval in the terminal too):

```bash
python agents.py
```

---

## API reference

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | JSON app info for API clients. Redirects browsers to `/app/` |
| GET | `/health` | Backend status, agent initialization, approval mode, which keys are configured |
| POST | `/chat` | Send a message. Returns a completed answer or an approval request |
| POST | `/chat/approve` | Approve or reject the pending tool calls |
| GET | `/app/` | The web frontend |

**POST /chat**

```json
{ "message": "Show me the latest news in Ahmedabad", "session_id": "optional-8-to-64-chars" }
```

Response when approval is needed:

```json
{
  "success": true,
  "status": "approval_required",
  "response": null,
  "session_id": "…",
  "approval": {
    "approval_id": "…",
    "expires_at": "2026-12-01T10:15:00+00:00",
    "actions": [{ "name": "get_news", "args": { "city": "Ahmedabad" }, "description": "Get latest news about a city" }]
  }
}
```

**POST /chat/approve**

```json
{
  "approval_id": "…",
  "session_id": "…",
  "decisions": [{ "approve": true }]
}
```

Send one decision per pending action, in the same order. To reject, use `{"approve": false, "message": "User rejected this action."}`.

---

## Testing checklist

Open http://127.0.0.1:8000 and confirm the sidebar badge says **Connected**. Then:

| # | Question | Expected result |
|---|---|---|
| 1 | `What's the current weather in Ahmedabad?` | Approval modal for `get_weather` (`city: Ahmedabad`). After **Approve**, a weather answer appears |
| 2 | `Show me the latest news in Mumbai.` | Modal for `get_news`. After **Approve**, news items with clickable links appear |
| 3 | `What is the weather in Vadodara?` | Modal appears. After **Reject**, the agent answers without weather data |
| 4 | `Which city did I ask about first?` | Answers "Ahmedabad" from memory, with no modal |
| 5 | Click **New chat**, then `Which city did I ask about before?` | The agent does not know, which proves sessions do not mix |

No tool result may appear before you click Approve.

---

## Known limitations

- **In-memory state:** sessions, pending approvals and checkpoints are lost on restart and are not shared across workers. Run a single worker, or move state to Redis or a database for multi-worker deployments.
- **Approval middleware is not verified:** `main.py` checks that a checkpointer exists, but cannot confirm `HumanInTheLoopMiddleware` is configured. Do not remove the middleware from `agents.py`.
- **Consumed approvals:** an approval is used up even if the resumed run then fails. The user must resend the message.
- **Weather scope:** the weather tool appends `,IN` to every city, so it targets Indian cities only.
- **Rich cards depend on the LLM:** the frontend shows weather and news cards only when the agent returns the raw tool format. Otherwise it shows normal formatted text.
- **Backend session expiry:** after a backend restart, the browser still shows old messages, but the agent no longer remembers them.

---

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `No module named 'langgraph'` (or any package) | Packages are not in the Python running the server. Activate `.venv`, then run `python -m pip install -r requirements.txt` and start with `python -m uvicorn main:app --reload` |
| `No module named 'agents'` | `agents.py` is missing or misnamed. It must be exactly `agents.py`, next to `main.py` |
| `Missing required environment variables` | `.env` is missing, named `.env.txt`, or the key names are wrong. The terminal says whether the file was found |
| `Frontend not mounted` | No `index.html` in `static/` or `frontend/` next to `main.py` |
| `address already in use` | Port 8000 is taken. Stop the old server (`lsof -ti :8000 \| xargs kill -9`) or use `--port 8001` |
| `/health` shows `degraded` | Check `startup_error` and `api_keys_configured` in the response |
| `/chat` returns `503 approval_not_supported` | The agent has no checkpointer. Use the provided `agents.py` |
| `409 approval_pending` | The session is waiting for an approval. Approve or reject it first |
| Browser shows a CORS error | The page origin is not in `CORS_ORIGINS`. Add it to `.env` and restart the server |
| Yellow underlines in VS Code | Wrong interpreter selected. Choose the `.venv` interpreter |
| `quote>` or `dquote>` in the terminal | A quote was left open. Press `Ctrl + C` and rerun the command without smart quotes |
