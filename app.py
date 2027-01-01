import asyncio
import base64
import binascii
import ipaddress
import os
import socket
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
import secrets
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

DB_PATH = os.getenv("DATABASE_PATH", "uptimepilot.db")
CHECKER_SLEEP_SECONDS = 15
MAX_MONITORS = 10  # Demo safety limit. Raise after adding authentication/billing.

# HTTP Basic authentication protects the dashboard, API, static assets, and MCP endpoint.
AUTH_USERNAME = os.getenv("UPTIMEPILOT_USERNAME")
AUTH_PASSWORD = os.getenv("UPTIMEPILOT_PASSWORD")
if not AUTH_USERNAME or not AUTH_PASSWORD:
    raise RuntimeError(
        "Set UPTIMEPILOT_USERNAME and UPTIMEPILOT_PASSWORD environment variables before starting UptimePilot."
    )


def now_iso():
    return datetime.now(timezone.utc).isoformat()

def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL UNIQUE,
            interval_seconds INTEGER NOT NULL DEFAULT 300,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            last_checked_at TEXT,
            last_status TEXT,
            last_status_code INTEGER,
            last_response_ms REAL,
            last_error TEXT
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL,
            checked_at TEXT NOT NULL,
            is_up INTEGER NOT NULL,
            status_code INTEGER,
            response_ms REAL,
            error TEXT,
            FOREIGN KEY(monitor_id) REFERENCES monitors(id) ON DELETE CASCADE
        )""")

def validate_public_url(url: str):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Enter a complete http:// or https:// URL.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing usernames or passwords are not allowed.")
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        raise ValueError("The domain could not be resolved.")
    for item in addresses:
        ip = ipaddress.ip_address(item[4][0])
        if not ip.is_global:
            raise ValueError("Private, local, and reserved network addresses cannot be monitored.")
    return url

def monitor_dict(row):
    item = dict(row)
    item["enabled"] = bool(item["enabled"])
    return item

def add_monitor_logic(url: str, name: str | None = None, interval_seconds: int = 300):
    validate_public_url(url)
    if interval_seconds < 60 or interval_seconds > 3600:
        raise ValueError("Check interval must be between 60 and 3600 seconds.")
    clean_name = (name or urlparse(url).hostname or url).strip()[:80]
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM monitors").fetchone()[0]
        if count >= MAX_MONITORS:
            raise ValueError(f"Demo limit reached ({MAX_MONITORS} websites).")
        try:
            cur = conn.execute(
                "INSERT INTO monitors(name,url,interval_seconds,created_at) VALUES(?,?,?,?)",
                (clean_name, url, interval_seconds, now_iso())
            )
        except sqlite3.IntegrityError:
            raise ValueError("This website is already being monitored.")
        row = conn.execute("SELECT * FROM monitors WHERE id=?", (cur.lastrowid,)).fetchone()
        return monitor_dict(row)

def list_monitors_logic():
    with db() as conn:
        rows = conn.execute("SELECT * FROM monitors ORDER BY id DESC").fetchall()
        return [monitor_dict(r) for r in rows]

def update_monitor_logic(monitor_id: int, name: str | None = None,
                         interval_seconds: int | None = None, enabled: bool | None = None):
    if interval_seconds is not None and not 60 <= interval_seconds <= 3600:
        raise ValueError("Check interval must be between 60 and 3600 seconds.")
    fields, values = [], []
    if name is not None:
        fields.append("name=?"); values.append(name.strip()[:80])
    if interval_seconds is not None:
        fields.append("interval_seconds=?"); values.append(interval_seconds)
    if enabled is not None:
        fields.append("enabled=?"); values.append(1 if enabled else 0)
    if not fields:
        raise ValueError("Provide at least one field to update.")
    values.append(monitor_id)
    with db() as conn:
        cur = conn.execute(f"UPDATE monitors SET {', '.join(fields)} WHERE id=?", values)
        if cur.rowcount == 0:
            raise ValueError("Website not found.")
        return monitor_dict(conn.execute("SELECT * FROM monitors WHERE id=?", (monitor_id,)).fetchone())

def delete_monitor_logic(monitor_id: int):
    with db() as conn:
        conn.execute("DELETE FROM checks WHERE monitor_id=?", (monitor_id,))
        cur = conn.execute("DELETE FROM monitors WHERE id=?", (monitor_id,))
        if cur.rowcount == 0:
            raise ValueError("Website not found.")
    return {"deleted": True, "monitor_id": monitor_id}

def report_logic(monitor_id: int | None = None):
    with db() as conn:
        if monitor_id is None:
            monitors = conn.execute("SELECT * FROM monitors ORDER BY id DESC").fetchall()
            result = []
            for m in monitors:
                total, up = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(is_up),0) FROM checks WHERE monitor_id=?",
                    (m["id"],)
                ).fetchone()
                result.append({
                    "monitor_id": m["id"], "name": m["name"], "url": m["url"],
                    "checks": total, "uptime_percent": round((up / total) * 100, 2) if total else None,
                    "last_status": m["last_status"], "last_checked_at": m["last_checked_at"]
                })
            return result
        m = conn.execute("SELECT * FROM monitors WHERE id=?", (monitor_id,)).fetchone()
        if not m:
            raise ValueError("Website not found.")
        checks = conn.execute(
            "SELECT * FROM checks WHERE monitor_id=? ORDER BY id DESC LIMIT 100",
            (monitor_id,)
        ).fetchall()
        total, up = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(is_up),0) FROM checks WHERE monitor_id=?",
            (monitor_id,)
        ).fetchone()
        return {
            "monitor": monitor_dict(m), "checks": [dict(c) for c in checks],
            "uptime_percent": round((up / total) * 100, 2) if total else None,
            "total_checks": total
        }

async def check_one(monitor):
    checked_at = now_iso()
    status_code, response_ms, error = None, None, None
    is_up = 0
    try:
        # Redirects are disabled to prevent a public URL redirecting to a private address.
        timeout = httpx.Timeout(10.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            start = asyncio.get_running_loop().time()
            response = await client.get(monitor["url"], headers={"User-Agent": "UptimePilot/1.0"})
            response_ms = round((asyncio.get_running_loop().time() - start) * 1000, 2)
            status_code = response.status_code
            is_up = 1 if 200 <= status_code < 400 else 0
            if not is_up:
                error = f"HTTP {status_code}"
    except Exception as exc:
        error = str(exc)[:250]
    status = "up" if is_up else "down"
    with db() as conn:
        conn.execute("""
        INSERT INTO checks(monitor_id,checked_at,is_up,status_code,response_ms,error)
        VALUES(?,?,?,?,?,?)""", (monitor["id"], checked_at, is_up, status_code, response_ms, error))
        conn.execute("""
        UPDATE monitors SET last_checked_at=?, last_status=?, last_status_code=?,
        last_response_ms=?, last_error=? WHERE id=?""",
        (checked_at, status, status_code, response_ms, error, monitor["id"]))

async def monitoring_loop():
    while True:
        try:
            monitors = list_monitors_logic()
            current = datetime.now(timezone.utc)
            for monitor in monitors:
                if not monitor["enabled"]:
                    continue
                last = monitor.get("last_checked_at")
                due = True
                if last:
                    try:
                        last_dt = datetime.fromisoformat(last)
                        due = (current - last_dt).total_seconds() >= monitor["interval_seconds"]
                    except ValueError:
                        due = True
                if due:
                    await check_one(monitor)
        except Exception as exc:
            print(f"Monitoring loop error: {exc}")
        await asyncio.sleep(CHECKER_SLEEP_SECONDS)

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(monitoring_loop())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

app = FastAPI(title="UptimePilot", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def require_basic_auth(request: Request, call_next):
    """Require HTTP Basic auth on all routes except the public health check."""
    if request.url.path == "/health":
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "")
    username = password = ""
    try:
        scheme, encoded = auth_header.split(" ", 1)
        if scheme.lower() == "basic":
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        pass

    username_ok = secrets.compare_digest(username, AUTH_USERNAME)
    password_ok = secrets.compare_digest(password, AUTH_PASSWORD)
    if not (username_ok and password_ok):
        return Response(
            content="Authentication required",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="UptimePilot", charset="UTF-8"'},
        )

    return await call_next(request)
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
def dashboard():
    return FileResponse("static/index.html")

@app.get("/api/monitors")
def api_list_monitors():
    return list_monitors_logic()

class MonitorCreate(BaseModel):
    url: str
    name: str | None = None
    interval_seconds: int = Field(default=300, ge=60, le=3600)

class MonitorUpdate(BaseModel):
    name: str | None = None
    interval_seconds: int | None = Field(default=None, ge=60, le=3600)
    enabled: bool | None = None

@app.post("/api/monitors")
def api_add_monitor(payload: MonitorCreate):
    try:
        return add_monitor_logic(payload.url, payload.name, payload.interval_seconds)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@app.patch("/api/monitors/{monitor_id}")
def api_update_monitor(monitor_id: int, payload: MonitorUpdate):
    try:
        return update_monitor_logic(monitor_id, payload.name, payload.interval_seconds, payload.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@app.delete("/api/monitors/{monitor_id}")
def api_delete_monitor(monitor_id: int):
    try:
        return delete_monitor_logic(monitor_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

@app.get("/api/reports")
def api_reports():
    return report_logic()

@app.get("/api/reports/{monitor_id}")
def api_report(monitor_id: int):
    try:
        return report_logic(monitor_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

# FastAPI's built-in MCP integration exposes these tools at /mcp.
# It uses ordinary application logic; no AI model or AI API key is involved.
mcp = app.mcp()

@mcp.tool
def add_monitor(url: str, name: str = "", interval_seconds: int = 300) -> dict:
    """Start monitoring a public website. Interval must be 60-3600 seconds."""
    try:
        return add_monitor_logic(url, name or None, interval_seconds)
    except ValueError as exc:
        return {"error": str(exc)}

@mcp.tool
def list_monitors() -> list:
    """List all websites currently monitored by this UptimePilot workspace."""
    return list_monitors_logic()

@mcp.tool
def update_monitor(monitor_id: int, name: str = "", interval_seconds: int = 0,
                   enabled: bool | None = None) -> dict:
    """Update a website's display name, interval, or enabled state."""
    try:
        return update_monitor_logic(
            monitor_id, name or None, interval_seconds or None, enabled
        )
    except ValueError as exc:
        return {"error": str(exc)}

@mcp.tool
def delete_monitor(monitor_id: int) -> dict:
    """Stop monitoring and delete a website and its check history."""
    try:
        return delete_monitor_logic(monitor_id)
    except ValueError as exc:
        return {"error": str(exc)}

@mcp.tool
def get_uptime_report(monitor_id: int = 0) -> dict | list:
    """Get uptime statistics for all websites, or one website by its numeric ID."""
    try:
        return report_logic(monitor_id or None)
    except ValueError as exc:
        return {"error": str(exc)}

@app.get("/health")
def health():
    return {"status": "ok", "service": "uptimepilot"}
