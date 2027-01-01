# UptimePilot — Volopay assignment MVP

A website uptime monitor operated through Claude using MCP. The application itself contains no AI model or AI API keys.

## What works
- Add, list, edit, and delete monitored websites from the dashboard.
- Automatic HTTP checks on a schedule (minimum interval 60 seconds).
- SQLite persistence and uptime history.
- MCP tools exposed at `/mcp`: `add_monitor`, `list_monitors`, `update_monitor`, `delete_monitor`, `get_uptime_report`.
- REST API for the dashboard.

## Run locally

Requires Python 3.11 or newer.

### Windows (PowerShell)
```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app:app --reload
```

### macOS / Linux
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload
```

Open:
- Dashboard: http://127.0.0.1:8000
- API docs: http://127.0.0.1:8000/docs
- Health: http://127.0.0.1:8000/health
- MCP endpoint: http://127.0.0.1:8000/mcp

## Connect Claude

For a locally running server, use Claude Desktop's local MCP configuration only if your Claude client supports local stdio servers. This project currently exposes remote Streamable HTTP at `/mcp`; for Claude's remote connector, deploy it to a public HTTPS URL first.

After deployment, add a custom connector in Claude using:
`https://YOUR-DEPLOYED-DOMAIN/mcp`

Claude's connector UI and availability may vary by plan/account. If Claude asks for authentication, this demo build is currently unauthenticated; do not expose it to the public internet for real customer data until authentication is added.

## Deploy to Render

1. Push this folder to a GitHub repository.
2. In Render, choose **New + → Blueprint** and select the repository.
3. Render reads `render.yaml`, installs dependencies, and starts Uvicorn.
4. Wait for deployment; open the generated `https://...onrender.com` URL.
5. Check `/health`, then `/mcp`.
6. Add the MCP URL to Claude as a custom connector.

The disk in `render.yaml` stores SQLite data across restarts. The monitoring loop runs inside the web process, so keep exactly one instance for this MVP. For production, move monitoring into a separate worker and use PostgreSQL/Redis.

## MCP tool examples

- `add_monitor(url="https://example.com", name="Example", interval_seconds=300)`
- `list_monitors()`
- `update_monitor(monitor_id=1, name="Main website", interval_seconds=300, enabled=True)`
- `get_uptime_report()`
- `get_uptime_report(monitor_id=1)`
- `delete_monitor(monitor_id=1)`

## Important limitations before public launch

This is an assignment/demo MVP, not a hardened commercial service:
- It is a single shared demo workspace, with no accounts or tenant isolation.
- Add authentication and per-customer data isolation before accepting real users.
- It blocks private/local IP destinations and does not follow redirects to reduce SSRF risk. DNS rebinding and advanced SSRF protections still require production hardening.
- Email/SMS alerts, billing, custom domains, and status pages are not implemented yet.
- Checks are HTTP reachability checks, not full browser-rendering or transaction tests.
- Keep one server instance because the scheduler runs in-process.
- Do not claim 99.9% uptime based on a few test checks. Report actual measurements only.

## No-AI verification

Search the repository for `openai`, `anthropic`, `api_key`, or model SDKs. There should be no AI provider integration. FastAPI's `/mcp` endpoint is a protocol server only; Claude performs reasoning on the customer's own account.
