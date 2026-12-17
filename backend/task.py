"""
Telegram Bot Automation — backend

Login once; the Telegram session is saved in the backend.
Button names and Excel details are sent to the bot as messages
(buttons are not clicked).

Secrets (API hash, session) live in data/ and are gitignored.
The API hash is never returned in full.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import py_compile
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from telethon import TelegramClient, events
from telethon.tl import functions, types
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend" / "index.html"


def load_dotenv() -> None:
    """Simple .env loader — no extra dependency. Real env wins."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()

DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data")).expanduser()
if not DATA_DIR.is_absolute():
    DATA_DIR = (ROOT / DATA_DIR).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

CONFIG_FILE = DATA_DIR / "config.json"
DATASET_FILE = DATA_DIR / "dataset.json"
RESULTS_FILE = DATA_DIR / "results.json"
APPROVED_FILE = DATA_DIR / "approved.json"  # approved usernames (cleared on download/refresh)
RESUME_FILE = DATA_DIR / "resume.json"
SESSION_PATH = DATA_DIR / "telegram"  # legacy single-account session (migrated)
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
SESSIONS_DIR = DATA_DIR / "sessions"
MAX_ACCOUNTS = 10




# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def now_text() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def col_letter(index: int) -> str:
    index += 1
    out = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        out = chr(65 + rem) + out
    return out


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data: Any, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp-{threading.get_ident()}-{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    if private:
        try:
            path.chmod(0o600)
        except OSError:
            pass


def mask_phone(phone: str) -> str:
    phone = (phone or "").strip()
    if len(phone) <= 4:
        return phone
    return phone[:3] + "*" * max(3, len(phone) - 6) + phone[-3:]


class ApiError(Exception):
    """HTTP error — status code and detail."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


WAIT_DEFAULT_SECONDS = 10.0
WAIT_MAX_SECONDS = 3600.0
WAIT_MAX_RETRIES = 20


def parse_wait_seconds(text: str) -> float | None:
    """Extract wait seconds from a bot rate-limit reply.
    E.g. "Please wait 12 sec." -> 12. A bare "wait" is not enough;
    a duration is required. Rate-limit wording without a duration
    defaults to 10 seconds.
    """
    if not text:
        return None
    lower = text.lower()
    strong = any(
        phrase in lower
        for phrase in (
            "too often",
            "too many requests",
            "too many request",
            "rate limit",
            "rate-limit",
            "slow down",
            "flood",
            "cooldown",
            "cool down",
        )
    )
    context = strong or any(
        phrase in lower
        for phrase in ("wait", "try again", "retry", "অপেক্ষা", "আবার চেষ্টা")
    )
    if not context:
        return None

    seconds: float | None = None
    # mm:ss duration, e.g. "wait 1:30"
    match = re.search(r"\b(\d{1,3}):([0-5]\d)\b", lower)
    if match:
        seconds = int(match.group(1)) * 60 + int(match.group(2))
    else:
        match = re.search(
            r"(\d+(?:\.\d+)?)\s*"
            r"(hours?|hrs?|minutes?|mins?|seconds?|secs?|s\b|h\b|ঘণ্টা|মিনিট|সেকেন্ড)",
            lower,
        )
        if match:
            value = float(match.group(1))
            unit = match.group(2)
            if unit.startswith(("hour", "hr", "h")) or unit == "ঘণ্টা":
                seconds = value * 3600
            elif unit.startswith(("minute", "min")) or unit == "মিনিট":
                seconds = value * 60
            else:
                seconds = value
        elif strong or "try again" in lower:
            # bare number, e.g. "try again in 30"
            match = re.search(r"\b(?:in|after)\s+(\d+(?:\.\d+)?)\b", lower)
            if match:
                seconds = float(match.group(1))

    if seconds is None:
        return WAIT_DEFAULT_SECONDS if strong else None
    if seconds <= 0:
        return None
    return min(seconds, WAIT_MAX_SECONDS)


# Bot replies that mean: abandon the rest of the current row and
# start the next row from Button 1. Add future phrases here (plain
# lowercase words; emoji/punctuation in the reply are ignored).
SKIP_ROW_PHRASES = (
    "this login is already used",
    "login is already used",
    "already used please choose another",
)


def is_skip_row_reply(text: str) -> bool:
    """True if the bot reply means skip the rest of the current row.
    Case-insensitive; emoji, punctuation and extra whitespace ignored.
    E.g. "❌ This login is already used. Please choose another." """
    if not text:
        return False
    normalized = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    normalized = re.sub(r"\s+", " ", normalized)
    return any(phrase in normalized for phrase in SKIP_ROW_PHRASES)


# Bot reply meaning success, e.g. "✅ Report approved, +$0.06\nlogin: Juai2so".
# The login value is saved as an approved username during the run.
def parse_approved_reply(text: str) -> dict[str, str] | None:
    """Return {username, amount} for a report-approved reply, else None.
    Case-insensitive; emoji ignored. Amount is captured when present."""
    if not text:
        return None
    if not re.search(r"report\s+approved", text, re.IGNORECASE):
        return None
    login = re.search(r"login\s*[:\-]?\s*@?([A-Za-z0-9_.\-]+)", text, re.IGNORECASE)
    if not login:
        return None
    username = login.group(1).strip("._-")
    if not username:
        return None
    amount_match = re.search(r"\+\s*\$\s*([0-9]+(?:\.[0-9]+)?)", text)
    if not amount_match:
        amount_match = re.search(r"\$\s*([0-9]+(?:\.[0-9]+)?)", text)
    amount = f"+${amount_match.group(1)}" if amount_match else ""
    return {"username": username, "amount": amount}


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
config: dict[str, Any] = read_json(CONFIG_FILE, {})
dataset: dict[str, Any] = read_json(DATASET_FILE, {})
results: list[dict[str, Any]] = read_json(RESULTS_FILE, [])
approved: list[dict[str, Any]] = read_json(APPROVED_FILE, []) or []

telegram_state = "not_configured" if not config.get("api_id") else "disconnected"
telegram_error = ""
account_name = ""
account_username = ""
account_phone_masked = ""
avatar_bytes: bytes | None = None
avatar_missing = False
client: TelegramClient | None = None
client_account_id: str | None = None  # account (or pending login) the client belongs to
client_lock: asyncio.Lock | None = None
accounts_store: dict[str, Any] = {"active_id": None, "accounts": []}
pending_login: dict[str, Any] | None = None  # add / re-login in progress
state_lock = threading.RLock()

logs: deque[dict[str, Any]] = deque(maxlen=1000)
log_counter = 0

run_state: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "current_row": None,
    "total_rows": 0,
    "current_step": None,
    "current_step_label": "",
    "total_messages": 0,
    "sent": 0,
    "last_sent": "",
    "last_reply": "",
    "last_reply_time": "",
    "paused": False,
    "wait_remaining": 0,
    "wait_total": 0,
    "wait_message": "",
    "error": "",
    # Stop = pause here; Start resumes from this exact position.
    "user_paused": False,
    "stop_requested": False,
    "can_resume": False,
    "resume_row": None,
    "resume_step": None,
    "resume_step_label": "",
}
run_task: asyncio.Task | None = None
stop_requested = False
run_context: dict[str, Any] = {"row": None, "step": None}

# "Delete all contacts & chats" job for the active account.
# Deletes every dialog (private chats, bots, groups, supergroups,
# broadcast channels, archived included) with revoke=False — own
# history removed / group or channel left, private chats are NOT
# deleted for the other person — and then deletes every contact.
# Only Saved Messages (the account itself) and Telegram's official
# service chat (777000) are kept. Deletions run at full speed with
# NO wait/delay anywhere (Muhammad, 2026-12-17: no waiting at all,
# as fast as possible): up to DELETE_CONCURRENCY dialogs at once
# and up to DELETE_CONTACT_CONCURRENCY contact batches at once,
# zero sleeps in the job. If Telegram returns FloodWait for an
# item, it is set aside — everything else keeps deleting at full
# speed — and set-aside items are retried once at the very end
# without sleeping; still failing then counts as failed.
# Stop halts new work; the in-flight chunk may finish.
DELETE_CONCURRENCY = 20  # simultaneous dialog deletions
DELETE_CONTACT_CONCURRENCY = 10  # simultaneous contact batches
DELETE_CONTACT_BATCH_SIZE = 100
TELEGRAM_SERVICE_ID = 777000
delete_state: dict[str, Any] = {
    "active": False,
    "phase": "",
    "total": 0,
    "done": 0,
    "deleted_chats": 0,
    "deleted_contacts": 0,
    "failed": 0,
    "current": "",
    "waiting": "",
    "stop_requested": False,
    "started_at": None,
    "finished_at": None,
    "summary": "",
    "error": "",
}
delete_task: asyncio.Task | None = None

# Resume position persisted to data/resume.json so even a backend
# restart resumes where Stop paused. Shape:
# {row, step} = 0-based NEXT row/step to send, phase "steps"|"final",
# recorded = current step already sent+recorded (bot-wait resend must
# not double-count), sent, dataset_key, last_message, last_label,
# final_resend.
resume_state: dict[str, Any] = read_json(RESUME_FILE, {}) or {}
STEP_LABELS = ["Button 1", "Button 2", "Button 3",
               "Column A", "Column B", "Column C", "Column D"]


def dataset_key() -> str:
    return "|".join([
        str(dataset.get("filename") or ""),
        str(dataset.get("uploaded_at") or ""),
        str(len(dataset.get("rows", []))),
    ])


def sync_resume_status() -> None:
    """Mirror resume_state into run_state for the status API/frontend."""
    if resume_state:
        row = int(resume_state.get("row", 0))
        step = int(resume_state.get("step", 0))
        run_state["can_resume"] = True
        run_state["user_paused"] = not run_state["running"]
        run_state["resume_row"] = row + 1
        run_state["resume_step"] = step + 1
        run_state["resume_step_label"] = (
            "Final reply wait" if resume_state.get("phase") == "final"
            else (STEP_LABELS[step] if step < len(STEP_LABELS) else f"Step {step + 1}")
        )
    else:
        run_state["can_resume"] = False
        run_state["user_paused"] = False
        run_state["resume_row"] = None
        run_state["resume_step"] = None
        run_state["resume_step_label"] = ""


def save_resume() -> None:
    if resume_state:
        write_json(RESUME_FILE, resume_state, private=True)
    else:
        try:
            RESUME_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    sync_resume_status()


def set_resume_position(row: int, step: int, recorded: bool = False,
                        phase: str = "steps", final_resend: bool = False,
                        last_message: str = "", last_label: str = "") -> None:
    resume_state.clear()
    resume_state.update({
        "row": row, "step": step, "phase": phase, "recorded": recorded,
        "sent": run_state.get("sent", 0), "dataset_key": dataset_key(),
        "last_message": last_message, "last_label": last_label,
        "final_resend": final_resend,
    })
    save_resume()


def clear_resume() -> None:
    resume_state.clear()
    save_resume()


# Restore a paused position from before a backend restart.
if resume_state:
    _rows = dataset.get("rows", [])
    _data = _rows[1:] if False and _rows else _rows
    run_state["total_rows"] = len(_data)
    run_state["sent"] = int(resume_state.get("sent", 0) or 0)
    sync_resume_status()


def add_log(message: str, level: str = "info") -> dict[str, Any]:
    global log_counter
    with state_lock:
        log_counter += 1
        entry = {"id": log_counter, "time": now_text(), "level": level, "message": message}
        logs.append(entry)
    print(f"[{entry['time']}] {message}", flush=True)
    return entry


# --------------------------------------------------------------------------- #
# Auto-update — no repeated git pull / restart in Termux. When no run
# is active, the backend pulls from GitHub by itself: HTML changes apply
# on page refresh, and if backend/task.py changed, the backend restarts
# itself once (the Telegram session and the Stop/Resume position are on
# disk, so nothing is lost). A run in progress is never interrupted —
# the update waits until the run finishes. The new backend file must
# compile before any restart, so a broken update can never brick the
# site. Disable with AUTO_UPDATE=0 in .env.
# --------------------------------------------------------------------------- #
_auto_update_lock = threading.Lock()
_auto_update_last_check = 0.0
_auto_update_last_fail_log = 0.0
_update_thread_lock = threading.Lock()
_update_thread_running = False


def _auto_update_enabled() -> bool:
    return os.environ.get("AUTO_UPDATE", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def maybe_auto_update(force: bool = False, timeout: float = 15.0) -> str:
    """git pull when possible. Any failure is silently ignored — offline,
    no git, or local changes still serve the existing page. Concurrent
    requests share one pull. Returns "" (nothing pulled), "frontend"
    (only page files changed) or "backend" (backend/task.py changed)."""
    global _auto_update_last_check, _auto_update_last_fail_log
    if not _auto_update_enabled():
        return ""
    if run_state["running"] or delete_state["active"]:
        return ""
    try:
        interval = float(os.environ.get("AUTO_UPDATE_INTERVAL", "30"))
    except ValueError:
        interval = 30.0
    now = time.monotonic()
    if not force and now - _auto_update_last_check < interval:
        return ""
    if not _auto_update_lock.acquire(blocking=False):
        return ""
    try:
        now = time.monotonic()
        if not force and now - _auto_update_last_check < interval:
            return ""
        _auto_update_last_check = now
        if not (ROOT / ".git").exists():
            return ""
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        try:
            result = subprocess.run(
                ["git", "pull", "--ff-only"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except Exception as exc:  # no git / timeout / offline — page still opens
            if now - _auto_update_last_fail_log > 600:
                _auto_update_last_fail_log = now
                add_log(f"Auto-update check failed ({exc}) — showing the existing page.", "warning")
            return ""
        output = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            if now - _auto_update_last_fail_log > 600:
                _auto_update_last_fail_log = now
                add_log("Auto-update did not run (offline or local changes) — showing the existing page.", "warning")
            return ""
        if "Already up to date" in output:
            return ""
        if "backend/task.py" in output:
            add_log("New backend update pulled from GitHub — restarting by itself, no Termux command needed.")
            return "backend"
        add_log("New update pulled from GitHub — refresh the page to see it.")
        return "frontend"
    finally:
        _auto_update_lock.release()


def _restart_for_update() -> bool:
    """Replace this process with the freshly pulled backend code.
    Only called when no run is active. The new file must compile first;
    a hash guard stops any restart loop. Session/resume live on disk."""
    if run_state["running"] or delete_state["active"]:
        return False
    backend_file = Path(__file__).resolve()
    try:
        py_compile.compile(str(backend_file), doraise=True)
        digest = hashlib.sha256(backend_file.read_bytes()).hexdigest()
    except Exception as exc:
        add_log(f"New backend code did not pass its check ({exc}) — keeping the current version.", "warning")
        return False
    if os.environ.get("AUTO_RESTART_HASH") == digest:
        return False  # already restarted into exactly this code
    os.environ["AUTO_RESTART_HASH"] = digest
    add_log("Restarting backend with the new code… the page will reconnect by itself.")
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, str(backend_file), *sys.argv[1:]])
    return True  # unreachable — execv replaces the process


def check_for_update_in_background() -> None:
    """Called from the status poll (the GitHub Pages page talks straight
    to this backend, so updates must not depend on opening the local
    page). At most one background check every 30 seconds, never while
    a run is active, and the status reply is never delayed by git."""
    global _update_thread_running
    if not _auto_update_enabled() or run_state["running"] or delete_state["active"]:
        return
    try:
        interval = float(os.environ.get("AUTO_UPDATE_INTERVAL", "30"))
    except ValueError:
        interval = 30.0
    with _update_thread_lock:
        if _update_thread_running:
            return
        if _auto_update_last_check and time.monotonic() - _auto_update_last_check < interval:
            return
        _update_thread_running = True

    def worker() -> None:
        global _update_thread_running
        try:
            if maybe_auto_update() == "backend":
                time.sleep(1.0)  # let the current reply reach the page
                _restart_for_update()
        finally:
            with _update_thread_lock:
                _update_thread_running = False

    threading.Thread(target=worker, name="auto-update", daemon=True).start()


def save_config() -> None:
    write_json(CONFIG_FILE, config, private=True)


def save_results() -> None:
    write_json(RESULTS_FILE, results, private=True)



def save_approved() -> None:
    if approved:
        write_json(APPROVED_FILE, approved, private=True)
    else:
        try:
            APPROVED_FILE.unlink(missing_ok=True)
        except OSError:
            pass


def clear_approved() -> int:
    """Remove all saved approved usernames from the server."""
    count = len(approved)
    approved.clear()
    save_approved()
    return count


def record_approved(text: str, row: Any = None,
                    message_id: Any = None) -> dict[str, Any] | None:
    """Save the username from a report-approved bot reply (once)."""
    parsed = parse_approved_reply(text)
    if not parsed:
        return None
    if message_id is not None:
        key = f"msg:{message_id}"
    else:
        key = f"{parsed['username']}|{row}|{parsed['amount']}"
    if any(entry.get("_key") == key for entry in approved):
        return None  # same approval already saved — do not double-save
    entry = {
        "username": parsed["username"],
        "amount": parsed["amount"],
        "date": datetime.now().astimezone().strftime("%Y-%m-%d"),
        "time": now_text(),
        "row": row,
        "_key": key,
    }
    approved.append(entry)
    save_approved()
    add_log(f"✅ Approved saved: {parsed['username']}"
            + (f" ({parsed['amount']})" if parsed["amount"] else ""))
    return entry


def build_approved_xlsx() -> tuple[bytes, str, str]:
    """Excel file with only the approved usernames. Raises if none."""
    if not approved:
        raise ApiError(400, "No approved usernames yet.")
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Approved"
    sheet.append(["Username", "Amount", "Date"])
    for entry in approved:
        sheet.append([entry.get("username", ""), entry.get("amount", ""),
                      entry.get("date", "")])
    sheet.column_dimensions["A"].width = 28
    sheet.column_dimensions["B"].width = 14
    sheet.column_dimensions["C"].width = 14
    buffer = io.BytesIO()
    workbook.save(buffer)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d")
    return (
        buffer.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        f"approved-{stamp}.xlsx",
    )


def download_approved_xlsx() -> tuple[bytes, str, str]:
    """Build the Excel file, then clear the list from the server."""
    body, content_type, filename = build_approved_xlsx()
    clear_approved()
    return body, content_type, filename


def clear_approved_endpoint() -> dict[str, Any]:
    # Page refresh clears saved approvals — but never mid-run.
    if run_state["running"]:
        raise ApiError(400, "A run is active — approved usernames kept.")
    count = clear_approved()
    return {"ok": True, "cleared": count,
            "message": "Approved usernames cleared from the server."}


def public_config() -> dict[str, Any]:
    """API hash is never returned — only whether it is set."""
    active = active_account()
    return {
        "api_id": (active or {}).get("api_id", config.get("api_id")),
        "api_hash_set": bool((active or {}).get("api_hash") or config.get("api_hash")),
        "phone": (active or {}).get("phone", config.get("phone", "")),
        "phone_masked": mask_phone((active or {}).get("phone", config.get("phone", ""))),
        "bot": config.get("bot", ""),
        "steps": config.get("steps", []),
        "has_header": False,
    }


def dataset_summary() -> dict[str, Any]:
    rows = dataset.get("rows", [])
    has_header = False
    header = rows[0] if has_header and rows else []
    data_rows = rows[1:] if has_header else rows
    width = max((len(r) for r in rows), default=0)
    return {
        "filename": dataset.get("filename"),
        "uploaded_at": dataset.get("uploaded_at"),
        "has_header": has_header,
        "header": header,
        "width": width,
        "columns": [
            {"index": i, "letter": col_letter(i), "name": header[i] if i < len(header) else ""}
            for i in range(width)
        ],
        "total_rows": len(data_rows),
        "preview_rows": data_rows[:5],
    }


def data_rows_for(has_header: bool = False) -> list[list[Any]]:
    # Data always starts from the first row (no header row).
    return dataset.get("rows", [])


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def normalize_steps(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError(400, "Invalid steps list.")
    steps: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ApiError(400, "Invalid step data.")
        column = item.get("column", 0)
        wait = item.get("wait", 2)
        steps.append(
            {
                "type": str(item.get("type", "")),
                "text": "" if item.get("text") is None else str(item.get("text")),
                "column": column if isinstance(column, int) and not isinstance(column, bool) else -1,
                "template": "{value}" if item.get("template") is None else str(item.get("template")),
                "wait": wait if isinstance(wait, (int, float)) and not isinstance(wait, bool) else -1,
            }
        )
    return steps


def payload_str(payload: dict[str, Any], key: str, default: str = "") -> str:
    value = payload.get(key, default)
    return default if value is None else str(value)


def payload_bool(payload: dict[str, Any], key: str, default: bool = True) -> bool:
    value = payload.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


def validate_workflow(bot: str, steps: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    bot = (bot or "").strip()
    if not bot:
        errors.append("Bot username is empty.")
    elif not re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", bot):
        errors.append("Bot username looks wrong, e.g. @botname.")
    if not steps:
        errors.append("Add at least one step.")
    if len(steps) > 100:
        errors.append("Maximum 100 steps.")
    for i, step in enumerate(steps, start=1):
        kind = step.get("type")
        if kind not in ("button", "excel"):
            errors.append(f"Step {i} has an invalid type.")
            continue
        if kind == "button" and not str(step.get("text", "")).strip():
            errors.append(f"Step {i}: button name is empty.")
        if kind == "excel":
            column = step.get("column", 0)
            if not isinstance(column, int) or not (0 <= column <= 100):
                errors.append(f"Step {i}: invalid Excel column.")
            if "{value}" not in str(step.get("template", "{value}")):
                errors.append(f"Step {i} has no {{value}}, so the Excel value will not be inserted.")
        wait = step.get("wait", 0)
        if not isinstance(wait, (int, float)) or not (0 <= wait <= 3600):
            errors.append(f"Step {i}: wait must be between 0 and 3600 seconds.")
        if len(str(step.get("text", ""))) > 4096 or len(str(step.get("template", ""))) > 4096:
            errors.append(f"Step {i} text is too long.")
    if steps and not any(s.get("type") == "excel" for s in steps):
        warnings.append("No Excel steps — only button names will be sent.")
    return errors, warnings




# --------------------------------------------------------------------------- #
# Telegram accounts (multiple logins, one active at a time)
# Accounts + sessions live only in data/ (gitignored). API hash and
# session files are never returned by any endpoint or written to logs.
# --------------------------------------------------------------------------- #
def save_accounts() -> None:
    write_json(ACCOUNTS_FILE, accounts_store, private=True)


def account_list() -> list[dict[str, Any]]:
    return accounts_store.setdefault("accounts", [])


def find_account(account_id: str | None) -> dict[str, Any] | None:
    if not account_id:
        return None
    for account in account_list():
        if account.get("id") == account_id:
            return account
    return None


def active_account() -> dict[str, Any] | None:
    return find_account(accounts_store.get("active_id"))


def session_path_for(account: dict[str, Any]) -> Path:
    return SESSIONS_DIR / str(account.get("session") or account.get("id"))


def public_account(account: dict[str, Any]) -> dict[str, Any]:
    """Safe account info for the website — never the API hash/session."""
    return {
        "id": account.get("id"),
        "name": account.get("name", ""),
        "username": account.get("username", ""),
        "phone_masked": account.get("phone_masked") or mask_phone(account.get("phone", "")),
        "api_id": account.get("api_id"),
        "active": account.get("id") == accounts_store.get("active_id"),
        "needs_login": bool(account.get("needs_login")),
        "created": account.get("created", ""),
    }


def public_accounts() -> list[dict[str, Any]]:
    return [public_account(a) for a in account_list()]


def sync_config_to_active() -> None:
    """Keep legacy config api_id/api_hash/phone mirroring the active
    account, so older code paths and the old frontend keep working."""
    active = active_account()
    if active:
        config["api_id"] = active.get("api_id")
        config["api_hash"] = active.get("api_hash", "")
        config["phone"] = active.get("phone", "")
    else:
        for key in ("api_id", "api_hash", "phone"):
            config.pop(key, None)
    save_config()


def load_account_cache(account: dict[str, Any] | None) -> None:
    global account_name, account_username, account_phone_masked
    global avatar_bytes, avatar_missing
    account_name = (account or {}).get("name", "") or ""
    account_username = (account or {}).get("username", "") or ""
    account_phone_masked = (account or {}).get("phone_masked", "") or \
        mask_phone((account or {}).get("phone", ""))
    avatar_bytes = None
    avatar_missing = False


def set_active(account_id: str | None) -> None:
    accounts_store["active_id"] = account_id
    save_accounts()
    load_account_cache(active_account())
    sync_config_to_active()


def migrate_accounts() -> None:
    """Load accounts.json; on first run turn the legacy single login
    (config + data/telegram.session) into account #1, copying the
    session file so the existing login is kept exactly as it was."""
    global accounts_store, telegram_state
    stored = read_json(ACCOUNTS_FILE, None)
    if isinstance(stored, dict) and isinstance(stored.get("accounts"), list):
        accounts_store = stored
        if not find_account(accounts_store.get("active_id")):
            accounts_store["active_id"] = (
                account_list()[0].get("id") if account_list() else None)
        load_account_cache(active_account())
        sync_config_to_active()
        telegram_state = "disconnected" if active_account() else "not_configured"
        return
    legacy_session = Path(str(SESSION_PATH) + ".session")
    if config.get("api_id") and config.get("api_hash"):
        account_id = uuid.uuid4().hex[:12]
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        if legacy_session.exists():
            for suffix in (".session", ".session-journal"):
                src = Path(str(SESSION_PATH) + suffix)
                dst = SESSIONS_DIR / (account_id + suffix)
                if src.exists() and not dst.exists():
                    dst.write_bytes(src.read_bytes())
                    try:
                        dst.chmod(0o600)
                    except OSError:
                        pass
        account_list().append({
            "id": account_id,
            "name": "",
            "username": "",
            "phone": config.get("phone", ""),
            "phone_masked": mask_phone(config.get("phone", "")),
            "api_id": config.get("api_id"),
            "api_hash": config.get("api_hash", ""),
            "session": account_id,
            "needs_login": False,
            "created": now_text(),
        })
        accounts_store["active_id"] = account_id
        save_accounts()
        load_account_cache(active_account())
        telegram_state = "disconnected"
    else:
        accounts_store = {"active_id": None, "accounts": []}
        telegram_state = "not_configured"


async def get_client_lock() -> asyncio.Lock:
    global client_lock
    if client_lock is None:
        client_lock = asyncio.Lock()
    return client_lock


async def disconnect_client() -> None:
    global client, client_account_id
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass
    client = None
    client_account_id = None


async def connect_client(account_id: str, session_path: Path,
                         api_id: Any, api_hash: str) -> TelegramClient:
    """Connect the single Telethon client for one account/pending login."""
    global client, client_account_id
    if client is not None and client_account_id != account_id:
        await disconnect_client()
    if client is None:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        client = TelegramClient(str(session_path), int(api_id), str(api_hash))
        client_account_id = account_id
    if not client.is_connected():
        await client.connect()
    return client


async def get_client() -> TelegramClient:
    """Client for the active account (used by runs and avatar)."""
    active = active_account()
    if not active or not active.get("api_id") or not active.get("api_hash"):
        raise ApiError(status_code=400, detail="Login to Telegram first.")
    return await connect_client(active["id"], session_path_for(active),
                                 active["api_id"], active["api_hash"])


def cache_account(me: Any, account: dict[str, Any] | None = None) -> None:
    """Remember display name / username / masked phone for the profile."""
    global account_name, account_username, account_phone_masked
    if me is None:
        return
    name = " ".join(
        x for x in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if x
    )
    username = getattr(me, "username", "") or ""
    phone = getattr(me, "phone", "") or ""
    masked = mask_phone("+" + str(phone).lstrip("+")) if phone else ""
    target = account if account is not None else active_account()
    if target is not None:
        if name:
            target["name"] = name
        target["username"] = username
        if masked:
            target["phone_masked"] = masked
        if phone:
            target["phone"] = "+" + str(phone).lstrip("+")
        save_accounts()
    if target is None or target.get("id") == accounts_store.get("active_id"):
        if name:
            account_name = name
        account_username = username
        if masked:
            account_phone_masked = masked


def clear_account_cache() -> None:
    global account_name, account_username, account_phone_masked
    global avatar_bytes, avatar_missing
    account_name = ""
    account_username = ""
    account_phone_masked = ""
    avatar_bytes = None
    avatar_missing = False


async def refresh_telegram_state() -> bool:
    """Check if the active account session is still authorized."""
    global telegram_state, telegram_error
    active = active_account()
    if not active:
        telegram_state = "not_configured"
        return False
    if pending_login is not None:
        # Adding/re-logging in another account — the active account
        # session is untouched on disk; report its known state.
        return telegram_state == "authorized"
    try:
        tg = await get_client()
        authorized = await tg.is_user_authorized()
        if authorized:
            telegram_state = "authorized"
            telegram_error = ""
            if active.get("needs_login"):
                active["needs_login"] = False
                save_accounts()
            if not account_name:
                try:
                    cache_account(await tg.get_me())
                except Exception:
                    pass
        else:
            telegram_state = "disconnected"
            if not active.get("needs_login"):
                active["needs_login"] = True
                save_accounts()
        return authorized
    except Exception as exc:  # network / session problem
        telegram_state = "error"
        telegram_error = str(exc)
        return False


migrate_accounts()


# --------------------------------------------------------------------------- #
# API — status / config
# --------------------------------------------------------------------------- #
def health() -> dict[str, Any]:
    return {"ok": True, "time": now_text()}


def status() -> dict[str, Any]:
    active = active_account()
    return {
        "ok": True,
        "time": now_text(),
        "telegram": {
            "state": telegram_state,
            "error": telegram_error,
            "configured": bool(active),
            "api_hash_set": bool(active and active.get("api_hash")),
            "phone_masked": account_phone_masked or
                mask_phone((active or {}).get("phone", "")),
            "name": account_name,
            "username": account_username,
            "active_account_id": accounts_store.get("active_id"),
            "accounts": public_accounts(),
            "pending_login": bool(pending_login),
            "account": {
                "id": (active or {}).get("id"),
                "name": account_name,
                "username": account_username,
                "phone_masked": account_phone_masked or
                    mask_phone((active or {}).get("phone", "")),
                "needs_login": bool(active and active.get("needs_login")),
            },
        },
        "bot": config.get("bot", ""),
        "dataset": dataset_summary(),
        "run": run_state,
        "delete_all": dict(delete_state),
        "results_count": len(results),
        "approved_count": len(approved),
        "approved_last": approved[-1].get("username", "") if approved else "",
    }


def get_config() -> dict[str, Any]:
    return public_config()


def save_config_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    api_id = payload.get("api_id")
    if api_id is not None:
        if not isinstance(api_id, int) or isinstance(api_id, bool) or api_id <= 0:
            raise ApiError(status_code=400, detail="Invalid API ID.")
        config["api_id"] = api_id
    api_hash = payload_str(payload, "api_hash").strip()
    if api_hash:
        if len(api_hash) < 16:
            raise ApiError(status_code=400, detail="API hash looks too short.")
        config["api_hash"] = api_hash
    phone = payload_str(payload, "phone").strip()
    if phone:
        config["phone"] = phone
    active = active_account()
    if active and (api_id is not None or api_hash or phone):
        if api_id is not None:
            active["api_id"] = api_id
        if api_hash:
            active["api_hash"] = api_hash
        if phone:
            active["phone"] = phone
            active["phone_masked"] = mask_phone(phone)
        save_accounts()
    config["bot"] = payload_str(payload, "bot").strip()
    config["steps"] = normalize_steps(payload.get("steps"))
    config["has_header"] = False
    save_config()
    errors, warnings = validate_workflow(config["bot"], config["steps"])
    return {"ok": True, "config": public_config(), "errors": errors, "warnings": warnings}


def validate_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    steps = normalize_steps(payload.get("steps"))
    errors, warnings = validate_workflow(payload_str(payload, "bot"), steps)
    rows = data_rows_for(False)
    wait_per_row = sum(float(s.get("wait", 0)) for s in steps)
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "total_rows": len(rows),
        "messages_per_row": len(steps),
        "total_messages": len(rows) * len(steps),
        "wait_seconds_per_row": wait_per_row,
        "estimated_wait_minutes": round(len(rows) * wait_per_row / 60, 1),
    }


# --------------------------------------------------------------------------- #
# API — Telegram login / accounts
# --------------------------------------------------------------------------- #
def _digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def _check_account_change_allowed() -> None:
    if run_state["running"]:
        raise ApiError(status_code=400,
                       detail="A run is active — stop it first, then switch accounts.")
    if delete_state["active"]:
        raise ApiError(status_code=400,
                       detail="Deleting contacts & chats is in progress — stop it first, then switch accounts.")


def _delete_session_files(session_name: str) -> None:
    for suffix in (".session", ".session-journal"):
        try:
            (SESSIONS_DIR / (session_name + suffix)).unlink(missing_ok=True)
        except OSError:
            pass


async def _cancel_pending_locked() -> None:
    """Drop a pending add/re-login and reconnect the active account."""
    global pending_login, telegram_state
    pending = pending_login
    pending_login = None
    await disconnect_client()
    if pending and pending.get("is_new"):
        _delete_session_files(pending["id"])
    if active_account():
        await refresh_telegram_state()
    else:
        telegram_state = "not_configured"


async def _finalize_login_locked(me: Any) -> dict[str, Any]:
    """Pending login succeeded: save the account and make it active."""
    global pending_login, telegram_state, telegram_error
    pending = pending_login or {}
    account = find_account(pending.get("target_id"))
    if account is None:
        account = {
            "id": pending.get("id") or uuid.uuid4().hex[:12],
            "name": "", "username": "",
            "phone": pending.get("phone", ""),
            "phone_masked": mask_phone(pending.get("phone", "")),
            "api_id": pending.get("api_id"),
            "api_hash": pending.get("api_hash", ""),
            "session": pending.get("id"),
            "needs_login": False,
            "created": now_text(),
        }
        account_list().append(account)
    else:
        account.update({
            "api_id": pending.get("api_id", account.get("api_id")),
            "api_hash": pending.get("api_hash", account.get("api_hash", "")),
            "phone": pending.get("phone", account.get("phone", "")),
            "phone_masked": mask_phone(pending.get("phone", account.get("phone", ""))),
            "needs_login": False,
        })
    pending_login = None
    accounts_store["active_id"] = account["id"]
    save_accounts()
    load_account_cache(account)
    sync_config_to_active()
    cache_account(me, account)
    telegram_state = "authorized"
    telegram_error = ""
    return account


async def send_code(payload: dict[str, Any]) -> dict[str, Any]:
    """Start a login: first account, add another account
    (add_account=true), or re-login an existing account (account_id).
    The current active account stays logged in on disk either way."""
    global pending_login, telegram_state, telegram_error
    _check_account_change_allowed()
    add_account = payload_bool(payload, "add_account", False)
    target = find_account(payload_str(payload, "account_id").strip() or None)
    phone = payload_str(payload, "phone").strip() or (target or {}).get("phone", "")
    if not add_account and not target and active_account() and \
            _digits(phone) and _digits(phone) != _digits(active_account().get("phone", "")):
        add_account = True  # different number = another account, keep current
    if not target and _digits(phone):
        for account in account_list():
            if _digits(account.get("phone", "")) == _digits(phone):
                target = account
                break
    api_id = payload.get("api_id") or (target or {}).get("api_id") or config.get("api_id")
    if not isinstance(api_id, int) or isinstance(api_id, bool) or api_id <= 0:
        raise ApiError(status_code=400, detail="Invalid API ID.")
    if not re.fullmatch(r"\+?[0-9\s\-()]{7,20}", phone or ""):
        raise ApiError(status_code=400, detail="Write the phone number with country code, e.g. +8801... or +33...")
    api_hash = payload_str(payload, "api_hash").strip() or \
        (target or {}).get("api_hash", "") or config.get("api_hash", "")
    if len(api_hash) < 16:
        raise ApiError(status_code=400, detail="Enter the API hash.")
    if not target and len(account_list()) >= MAX_ACCOUNTS:
        raise ApiError(status_code=400,
                       detail=f"Maximum {MAX_ACCOUNTS} accounts. Logout one first.")
    async with await get_client_lock():
        if pending_login is not None:
            await _cancel_pending_locked()
        pending_id = target["id"] if target else uuid.uuid4().hex[:12]
        pending_login = {
            "id": pending_id,
            "target_id": target["id"] if target else None,
            "is_new": target is None,
            "api_id": api_id,
            "api_hash": api_hash,
            "phone": phone,
            "phone_code_hash": None,
            "awaiting_2fa": False,
        }
        try:
            session_path = session_path_for(target) if target else SESSIONS_DIR / pending_id
            tg = await connect_client(pending_id, session_path, api_id, api_hash)
            if await tg.is_user_authorized():
                me = await tg.get_me()
                account = await _finalize_login_locked(me)
                return {"ok": True, "state": telegram_state,
                        "message": "Already logged in, no OTP needed.",
                        "account": public_account(account),
                        "accounts": public_accounts()}
            sent = await tg.send_code_request(phone)
            pending_login["phone_code_hash"] = sent.phone_code_hash
            if not active_account():
                telegram_state = "awaiting_code"
            telegram_error = ""
            add_log(f"Telegram OTP sent to {mask_phone(phone)}.")
            return {"ok": True, "state": "awaiting_code",
                    "message": "OTP sent. Enter the code from the Telegram app."}
        except ApiError:
            raise
        except Exception as exc:
            await _cancel_pending_locked()
            telegram_error = str(exc)
            raise ApiError(status_code=400, detail=f"Could not send OTP: {exc}") from exc


async def verify(payload: dict[str, Any]) -> dict[str, Any]:
    global telegram_state, telegram_error, pending_login
    _check_account_change_allowed()
    async with await get_client_lock():
        if pending_login is None:
            active = active_account()
            if not active:
                raise ApiError(status_code=400, detail="Send the OTP with your phone number first.")
            pending_login = {
                "id": active["id"], "target_id": active["id"], "is_new": False,
                "api_id": active.get("api_id"), "api_hash": active.get("api_hash", ""),
                "phone": active.get("phone", ""), "phone_code_hash": None,
                "awaiting_2fa": telegram_state == "awaiting_2fa",
            }
        pending = pending_login
        phone = pending.get("phone", "")
        try:
            tg = await connect_client(
                pending["id"],
                session_path_for(find_account(pending.get("target_id")) or
                                 {"id": pending["id"], "session": pending["id"]}),
                pending["api_id"], pending["api_hash"])
            if pending.get("awaiting_2fa"):
                if not payload_str(payload, "password"):
                    raise ApiError(status_code=400, detail="Enter the 2FA password.")
                await tg.sign_in(password=payload_str(payload, "password"))
            else:
                code = payload_str(payload, "code").strip().replace(" ", "")
                if not code:
                    raise ApiError(status_code=400, detail="Enter the OTP code.")
                try:
                    await tg.sign_in(phone=phone, code=code,
                                     phone_code_hash=pending.get("phone_code_hash"))
                except SessionPasswordNeededError:
                    if payload_str(payload, "password"):
                        await tg.sign_in(password=payload_str(payload, "password"))
                    else:
                        pending["awaiting_2fa"] = True
                        if not active_account() or \
                                accounts_store.get("active_id") == pending.get("target_id"):
                            telegram_state = "awaiting_2fa"
                        return {
                            "ok": False,
                            "state": "awaiting_2fa",
                            "message": "This account has 2FA. Enter the 2FA password and press again.",
                        }
            me = await tg.get_me()
            account = await _finalize_login_locked(me)
            name = account.get("name", "")
            add_log(f"Telegram logged in: {name or mask_phone(phone)}. Session saved.")
            return {"ok": True, "state": telegram_state,
                    "message": "Logged in. No need to login again.",
                    "name": name, "account": public_account(account),
                    "accounts": public_accounts()}
        except ApiError:
            raise
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as exc:
            raise ApiError(status_code=400, detail="OTP code is wrong or expired. Send OTP again.") from exc
        except Exception as exc:
            telegram_error = str(exc)
            raise ApiError(status_code=400, detail=f"Login failed: {exc}") from exc


async def cancel_add_account(payload: dict[str, Any]) -> dict[str, Any]:
    _check_account_change_allowed()
    async with await get_client_lock():
        if pending_login is not None:
            await _cancel_pending_locked()
    return {"ok": True, "state": telegram_state, "message": "Cancelled.",
            "accounts": public_accounts()}


async def switch_account(payload: dict[str, Any]) -> dict[str, Any]:
    global telegram_state, telegram_error
    _check_account_change_allowed()
    account = find_account(payload_str(payload, "id").strip() or
                           payload_str(payload, "account_id").strip() or None)
    if account is None:
        raise ApiError(status_code=404, detail="Account not found.")
    async with await get_client_lock():
        if pending_login is not None:
            await _cancel_pending_locked()
        if accounts_store.get("active_id") != account["id"]:
            await disconnect_client()
            set_active(account["id"])
        try:
            tg = await get_client()
            if await tg.is_user_authorized():
                account["needs_login"] = False
                save_accounts()
                telegram_state = "authorized"
                telegram_error = ""
                try:
                    cache_account(await tg.get_me(), account)
                except Exception:
                    pass
                add_log(f"Switched to Telegram account: "
                        f"{account.get('name') or account.get('phone_masked')}.")
                return {"ok": True, "state": telegram_state, "needs_login": False,
                        "message": "Account switched.",
                        "account": public_account(account),
                        "accounts": public_accounts()}
            account["needs_login"] = True
            save_accounts()
            telegram_state = "disconnected"
            return {"ok": True, "state": telegram_state, "needs_login": True,
                    "message": "This account needs login again. Enter the OTP.",
                    "account": public_account(account),
                    "accounts": public_accounts()}
        except Exception as exc:
            telegram_state = "error"
            telegram_error = str(exc)
            raise ApiError(status_code=400,
                           detail=f"Could not switch account: {exc}") from exc


async def logout(payload: dict[str, Any]) -> dict[str, Any]:
    """Logout and remove one account (default: the active one).
    If the active account is removed, another account becomes active."""
    global telegram_state, pending_login
    _check_account_change_allowed()
    account_id = payload_str(payload, "id").strip() or \
        payload_str(payload, "account_id").strip() or accounts_store.get("active_id")
    account = find_account(account_id)
    async with await get_client_lock():
        if pending_login is not None:
            await _cancel_pending_locked()
        if account is None:
            telegram_state = "not_configured" if not account_list() else telegram_state
            return {"ok": True, "state": telegram_state, "message": "Logged out.",
                    "accounts": public_accounts()}
        was_active = accounts_store.get("active_id") == account["id"]
        try:
            tg = await connect_client(account["id"], session_path_for(account),
                                      account["api_id"], account["api_hash"])
            if await tg.is_user_authorized():
                await tg.log_out()
        except Exception:
            pass
        await disconnect_client()
        _delete_session_files(str(account.get("session") or account["id"]))
        accounts_store["accounts"] = [a for a in account_list()
                                      if a.get("id") != account["id"]]
        if was_active:
            remaining = account_list()
            set_active(remaining[0]["id"] if remaining else None)
            if remaining:
                await refresh_telegram_state()
            else:
                telegram_state = "not_configured"
                clear_account_cache()
        else:
            save_accounts()
            if active_account():
                await refresh_telegram_state()
        if payload_bool(payload, "clear_credentials", False) and not account_list():
            sync_config_to_active()
    add_log("Telegram account logged out and removed.")
    return {"ok": True, "state": telegram_state, "message": "Logged out.",
            "accounts": public_accounts(),
            "active_account_id": accounts_store.get("active_id")}


async def get_avatar(account_id: str | None = None) -> bytes | None:
    """Active account profile photo bytes (cached), or None.
    Other accounts use letter avatars in the switch list."""
    global avatar_bytes, avatar_missing
    if account_id and account_id != accounts_store.get("active_id"):
        return None
    if avatar_bytes:
        return avatar_bytes
    active = active_account()
    if avatar_missing or not active or pending_login is not None:
        return None
    try:
        tg = await get_client()
        if not await tg.is_user_authorized():
            return None
        if not account_name:
            try:
                cache_account(await tg.get_me())
            except Exception:
                pass
        data = await tg.download_profile_photo("me", file=bytes)
        if isinstance(data, (bytes, bytearray)) and data:
            avatar_bytes = bytes(data)
            return avatar_bytes
        avatar_missing = True
        return None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# API — Excel / CSV upload
# --------------------------------------------------------------------------- #
def parse_csv(raw: bytes) -> list[list[Any]]:
    text = raw.decode("utf-8-sig", errors="replace")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = [[(cell or "").strip() for cell in row] for row in csv.reader(io.StringIO(text), dialect)]
    return [r for r in rows if any(str(c).strip() for c in r)]


def parse_xlsx(raw: bytes) -> list[list[Any]]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb.active
    rows: list[list[Any]] = []
    for row in ws.iter_rows(values_only=True):
        values = ["" if v is None else v for v in row]
        while values and str(values[-1]).strip() == "":
            values.pop()
        if any(str(v).strip() for v in values):
            rows.append(values)
    wb.close()
    return rows


def upload(name: str, raw: bytes, has_header: bool = False) -> dict[str, Any]:
    has_header = False  # data always starts from the first row
    global dataset
    name = name or "upload"
    lower = name.lower()
    if len(raw) > 20 * 1024 * 1024:
        raise ApiError(status_code=400, detail="File is larger than 20 MB.")
    try:
        if lower.endswith(".csv"):
            rows = parse_csv(raw)
        elif lower.endswith(".xlsx"):
            rows = parse_xlsx(raw)
        elif lower.endswith(".xls"):
            raise ApiError(status_code=400, detail="Old .xls files are not supported — upload .xlsx or .csv.")
        else:
            raise ApiError(status_code=400, detail="Upload only .xlsx or .csv files.")
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(status_code=400, detail=f"Could not read the file: {exc}") from exc
    if not rows:
        raise ApiError(status_code=400, detail="No data found in the file.")
    dataset = {
        "filename": name,
        "uploaded_at": now_text(),
        "has_header": has_header,
        "rows": rows,
    }
    write_json(DATASET_FILE, dataset, private=True)
    config["has_header"] = has_header
    save_config()
    # A new file resets any pause position — next Start is fresh.
    clear_resume()
    if not run_state["running"]:
        run_state.update({"sent": 0, "finished_at": None, "error": "",
                          "total_rows": len(data_rows_for(has_header))})
    summary = dataset_summary()
    add_log(f"File uploaded: {name} — {summary['total_rows']} data rows.")
    return {"ok": True, "dataset": summary}


def get_dataset() -> dict[str, Any]:
    return {"ok": True, "dataset": dataset_summary()}


def delete_dataset() -> dict[str, Any]:
    """Remove the saved Excel/CSV dataset from the backend so storage
    does not fill up. Also resets the pause position (rows are gone)."""
    global dataset
    if run_state["running"]:
        raise ApiError(status_code=400,
                       detail="A run is active — stop it first, then delete the file.")
    dataset = {}
    try:
        DATASET_FILE.unlink(missing_ok=True)
    except OSError:
        write_json(DATASET_FILE, {}, private=True)
    clear_resume()
    run_state.update({"sent": 0, "total_rows": 0, "total_messages": 0,
                      "current_row": None, "current_step": None,
                      "current_step_label": "", "finished_at": None,
                      "error": ""})
    add_log("Excel file deleted from backend.")
    return {"ok": True, "message": "Excel file deleted from backend.",
            "dataset": dataset_summary()}


# --------------------------------------------------------------------------- #
# Delete all contacts & chats (active account)
# Scope: every dialog from iter_dialogs() — private chats, bots,
# basic groups, supergroups and broadcast channels, archived
# included — deleted with revoke=False (own history removed, group
# or channel left; a private chat is not deleted for the other
# person), then every contact deleted in batches. Only Saved
# Messages (the account itself) and Telegram's official service
# chat (777000) are excluded. One failure never stops the job.
# --------------------------------------------------------------------------- #
def _check_delete_allowed() -> None:
    if run_state["running"]:
        raise ApiError(status_code=400,
                       detail="A run is active — stop it first, then delete contacts & chats.")
    if delete_state["active"]:
        raise ApiError(status_code=400,
                       detail="Already deleting contacts & chats — wait for it to finish.")
    if pending_login is not None:
        raise ApiError(status_code=400,
                       detail="Finish adding the account (or cancel) first.")
    if not active_account():
        raise ApiError(status_code=400, detail="Login to Telegram first.")


def _dialog_name(dialog: Any) -> str:
    name = getattr(dialog, "name", "") or \
        getattr(getattr(dialog, "entity", None), "title", "") or ""
    return str(name).strip() or "Unnamed chat"


def _dialog_kind(dialog: Any, me_id: Any) -> str | None:
    """private | bot | group | channel, or None when excluded
    (Saved Messages / Telegram service chat 777000)."""
    entity = getattr(dialog, "entity", dialog)
    entity_id = getattr(entity, "id", None)
    if getattr(entity, "is_self", False):
        return None
    if entity_id is not None and me_id is not None and entity_id == me_id:
        return None
    if entity_id == TELEGRAM_SERVICE_ID:
        return None
    if getattr(dialog, "is_group", False):
        return "group"  # basic group or supergroup/megagroup
    if getattr(dialog, "is_channel", False):
        return "channel"  # broadcast channel (megagroups are groups)
    if getattr(dialog, "is_user", False) or entity_id is not None:
        return "bot" if getattr(entity, "bot", False) else "private"
    return "private"


async def _collect_dialogs(tg: Any, me_id: Any) -> list[tuple[Any, str]]:
    """Every in-scope dialog of the account, archived included."""
    dialogs: list[tuple[Any, str]] = []
    seen: set[Any] = set()
    async for dialog in tg.iter_dialogs():
        kind = _dialog_kind(dialog, me_id)
        if kind is None:
            continue  # Saved Messages or Telegram service chat — keep
        entity = getattr(dialog, "entity", dialog)
        key = (kind, getattr(entity, "id", None) or getattr(dialog, "id", None))
        if key[1] is not None:
            if key in seen:
                continue
            seen.add(key)
        dialogs.append((dialog, kind))
    return dialogs


async def _fetch_contacts(tg: Any, me_id: Any) -> list[Any]:
    """All contacts of the account (self / 777000 excluded)."""
    result = await tg(functions.contacts.GetContactsRequest(hash=0))
    if isinstance(result, types.contacts.ContactsNotModified):
        return []
    users = getattr(result, "users", None) or []
    contacts: list[Any] = []
    seen: set[Any] = set()
    for user in users:
        user_id = getattr(user, "id", None)
        if user_id is None or user_id == me_id or user_id == TELEGRAM_SERVICE_ID:
            continue
        if getattr(user, "is_self", False) or user_id in seen:
            continue
        seen.add(user_id)
        contacts.append(user)
    return contacts


def _delete_counts(dialogs: list[tuple[Any, str]], contacts: list[Any]) -> dict[str, int]:
    counts = {"contacts": len(contacts), "private_chats": 0, "bots": 0,
              "groups": 0, "channels": 0}
    for _dialog, kind in dialogs:
        if kind == "private":
            counts["private_chats"] += 1
        elif kind == "bot":
            counts["bots"] += 1
        elif kind == "group":
            counts["groups"] += 1
        elif kind == "channel":
            counts["channels"] += 1
    counts["dialogs"] = len(dialogs)
    counts["total"] = len(dialogs) + len(contacts)
    return counts


async def _delete_scan_data(tg: Any) -> tuple[list[tuple[Any, str]], list[Any], dict[str, int]]:
    me = await tg.get_me()
    me_id = getattr(me, "id", None)
    dialogs = await _collect_dialogs(tg, me_id)
    contacts = await _fetch_contacts(tg, me_id)
    return dialogs, contacts, _delete_counts(dialogs, contacts)


async def scan_delete_all() -> dict[str, Any]:
    """Count contacts + chats of the active account (confirm dialog)."""
    _check_delete_allowed()
    if not await refresh_telegram_state():
        raise ApiError(status_code=400, detail="Not logged in to Telegram. Login first.")
    _check_delete_allowed()
    tg = await get_client()
    try:
        _dialogs, _contacts, counts = await _delete_scan_data(tg)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(status_code=400,
                       detail=f"Could not read contacts & chats: {exc}") from exc
    account_label = account_name or (
        ("@" + account_username) if account_username else "") or "this account"
    return {"ok": True, "counts": counts, "account": account_label,
            "message": (f"{counts['contacts']} contacts and "
                        f"{counts['dialogs']} chats found.")}


def _delete_progress() -> None:
    delete_state["done"] = (delete_state["deleted_chats"]
                            + delete_state["deleted_contacts"]
                            + delete_state["failed"])


async def delete_all_job() -> None:
    """Delete every chat, then every contact, of the active account.

    Full speed, no waiting anywhere (2026-12-17): zero sleeps in
    this job; dialogs are deleted DELETE_CONCURRENCY at a time and
    contact batches DELETE_CONTACT_CONCURRENCY at a time, chunk by
    chunk. A FloodWait never pauses the job — the item is set
    aside, everything else keeps deleting, and set-aside items are
    retried once at the very end (still no sleep); failing again
    counts as failed. Stop is checked before each chunk and before
    each item starts; an in-flight chunk may finish.
    """
    stopped = False
    deferred_dialogs: list[tuple[Any, str]] = []
    deferred_batches: list[tuple[int, list[Any]]] = []
    try:
        tg = await get_client()
        dialogs, contacts, counts = await _delete_scan_data(tg)
        delete_state["total"] = counts["total"]
        if not counts["total"]:
            delete_state["summary"] = "Nothing to delete — no contacts or chats found."
            add_log("🗑 Delete all: no contacts or chats found on this account.")
            return
        add_log(
            "🗑 Deleting everything started — "
            f"{counts['dialogs']} chats ({counts['private_chats']} private, "
            f"{counts['bots']} bots, {counts['groups']} groups, "
            f"{counts['channels']} channels) and {counts['contacts']} contacts. "
            "Saved Messages and the Telegram service chat are kept.",
            "warning")

        async def _one_dialog(dialog: Any, kind: str,
                              final_retry: bool = False) -> str:
            if delete_state["stop_requested"]:
                return "stopped"
            name = _dialog_name(dialog)
            entity = getattr(dialog, "entity", dialog)
            delete_state["current"] = name
            try:
                # revoke=False: remove own history / leave the group
                # or channel; never delete a private chat for the
                # other person.
                await tg.delete_dialog(entity, revoke=False)
            except FloodWaitError:
                if not final_retry:
                    deferred_dialogs.append((dialog, kind))
                    add_log(f"⏳ Telegram flood limit on {kind} chat "
                            f"“{name}” — set aside, will retry at the end. "
                            "Continuing at full speed.", "warning")
                    return "deferred"
                delete_state["failed"] += 1
                add_log(f"⚠ Could not delete {kind} chat “{name}”: "
                        "Telegram flood limit again on the final retry.",
                        "warning")
                _delete_progress()
                return "failed"
            except Exception as exc:
                delete_state["failed"] += 1
                add_log(f"⚠ Could not delete {kind} chat “{name}”: {exc}",
                        "warning")
                _delete_progress()
                return "failed"
            delete_state["deleted_chats"] += 1
            add_log(f"🗑 Deleted {kind} chat: {name} "
                    f"({delete_state['deleted_chats'] + delete_state['failed']}"
                    f"/{counts['dialogs']} chats)")
            _delete_progress()
            return "deleted"

        async def _one_batch(offset: int, batch: list[Any],
                             final_retry: bool = False) -> str:
            if delete_state["stop_requested"]:
                return "stopped"
            delete_state["current"] = (
                f"Contacts {offset + 1}–{offset + len(batch)} "
                f"of {len(contacts)}")
            try:
                await tg(functions.contacts.DeleteContactsRequest(id=[
                    types.InputUser(user_id=user.id,
                                    access_hash=getattr(user, "access_hash", 0) or 0)
                    for user in batch
                ]))
            except FloodWaitError:
                if not final_retry:
                    deferred_batches.append((offset, batch))
                    add_log(f"⏳ Telegram flood limit on {len(batch)} "
                            "contacts — set aside, will retry at the end. "
                            "Continuing at full speed.", "warning")
                    return "deferred"
                delete_state["failed"] += len(batch)
                add_log(f"⚠ Could not delete {len(batch)} contacts: "
                        "Telegram flood limit again on the final retry.",
                        "warning")
                _delete_progress()
                return "failed"
            except Exception as exc:
                delete_state["failed"] += len(batch)
                add_log(f"⚠ Could not delete {len(batch)} contacts: {exc}",
                        "warning")
                _delete_progress()
                return "failed"
            delete_state["deleted_contacts"] += len(batch)
            add_log(f"🗑 Deleted {len(batch)} contacts "
                    f"({delete_state['deleted_contacts']}"
                    f"/{len(contacts)} contacts)")
            _delete_progress()
            return "deleted"

        async def _run_chunks(items: list[Any], size: int,
                              worker: Any) -> bool:
            """Run worker over items in concurrent chunks, no delay.

            Returns True when Stop cut the work short.
            """
            for start in range(0, len(items), size):
                if delete_state["stop_requested"]:
                    return True
                chunk = items[start:start + size]
                results = await asyncio.gather(
                    *(worker(item) for item in chunk))
                if "stopped" in results:
                    return True
            return delete_state["stop_requested"] and \
                delete_state["done"] < counts["total"]

        delete_state["phase"] = "chats"
        stopped = await _run_chunks(
            dialogs, DELETE_CONCURRENCY,
            lambda item: _one_dialog(item[0], item[1]))

        if not stopped and contacts:
            delete_state["phase"] = "contacts"
            batches = [(i, contacts[i:i + DELETE_CONTACT_BATCH_SIZE])
                       for i in range(0, len(contacts),
                                      DELETE_CONTACT_BATCH_SIZE)]
            stopped = await _run_chunks(
                batches, DELETE_CONTACT_CONCURRENCY,
                lambda item: _one_batch(item[0], item[1]))

        # Final retry of flood-limited items — still no sleeping.
        if not stopped and (deferred_dialogs or deferred_batches):
            delete_state["phase"] = "retrying flood-limited items"
            add_log("🗑 Retrying "
                    f"{len(deferred_dialogs)} chats and "
                    f"{sum(len(b) for _o, b in deferred_batches)} contacts "
                    "that hit Telegram's flood limit…", "warning")
            retry_dialogs = list(deferred_dialogs)
            retry_batches = list(deferred_batches)
            deferred_dialogs.clear()
            deferred_batches.clear()
            stopped = await _run_chunks(
                retry_dialogs, DELETE_CONCURRENCY,
                lambda item: _one_dialog(item[0], item[1],
                                         final_retry=True))
            if not stopped and retry_batches:
                stopped = await _run_chunks(
                    retry_batches, DELETE_CONTACT_CONCURRENCY,
                    lambda item: _one_batch(item[0], item[1],
                                            final_retry=True))

        summary = (f"Deleted {delete_state['deleted_chats']} chats and "
                   f"{delete_state['deleted_contacts']} contacts"
                   + (f", {delete_state['failed']} failed"
                      if delete_state["failed"] else "")
                   + (" — stopped early, the rest were not touched."
                      if stopped else "."))
        delete_state["summary"] = summary
        add_log(f"🗑 Delete all {'stopped' if stopped else 'finished'}: {summary}",
                "warning" if stopped or delete_state["failed"] else "info")
    except Exception as exc:
        delete_state["error"] = str(exc)
        delete_state["summary"] = f"Deleting stopped with a problem: {exc}"
        add_log(f"🗑 Delete all problem: {exc}", "error")
    finally:
        delete_state["active"] = False
        delete_state["phase"] = ""
        delete_state["current"] = ""
        delete_state["waiting"] = ""
        _delete_progress()
        delete_state["finished_at"] = now_text()


async def start_delete_all(payload: dict[str, Any]) -> dict[str, Any]:
    global delete_task
    _check_delete_allowed()
    if not await refresh_telegram_state():
        raise ApiError(status_code=400, detail="Not logged in to Telegram. Login first.")
    _check_delete_allowed()
    # No await between this check and marking active — no double start.
    delete_state.update({
        "active": True, "phase": "", "total": 0, "done": 0,
        "deleted_chats": 0, "deleted_contacts": 0, "failed": 0,
        "current": "", "waiting": "", "stop_requested": False,
        "started_at": now_text(), "finished_at": None,
        "summary": "", "error": "",
    })
    delete_task = asyncio.create_task(delete_all_job())
    return {"ok": True, "message": "Deleting all contacts & chats started.",
            "delete_all": dict(delete_state)}


def stop_delete_all() -> dict[str, Any]:
    if not delete_state["active"]:
        return {"ok": True, "message": "Not deleting right now.",
                "delete_all": dict(delete_state)}
    delete_state["stop_requested"] = True
    add_log("Stop pressed — deleting will halt after the current batch.", "warning")
    return {"ok": True, "message": "Stopping… it will halt after the current batch.",
            "delete_all": dict(delete_state)}


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
async def interruptible_sleep(seconds: float) -> None:
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if stop_requested:
            return
        await asyncio.sleep(min(0.5, end - time.monotonic()))


async def run_workflow(bot: str, steps: list[dict[str, Any]], has_header: bool,
                       reply_wait: float, resume: dict[str, Any] | None = None) -> None:
    """Run rows x steps. Stop pauses at the exact position (persisted);
    the next Start resumes there — completed steps are never re-sent,
    a step the bot rejected with a wait reply is re-sent on resume."""
    global stop_requested
    rows = data_rows_for(has_header)
    resuming = bool(resume)
    start_row = int(resume.get("row", 0)) if resume else 0
    start_step = int(resume.get("step", 0)) if resume else 0
    start_phase = str(resume.get("phase", "steps")) if resume else "steps"
    start_recorded = bool(resume.get("recorded")) if resume else False
    run_state.update(
        {
            "running": True,
            "started_at": now_text(),
            "finished_at": None,
            "current_row": None,
            "total_rows": len(rows),
            "current_step": None,
            "current_step_label": "",
            "total_messages": len(rows) * len(steps),
            "sent": int(resume.get("sent", 0) or 0) if resume else 0,
            "last_sent": run_state.get("last_sent", "") if resume else "",
            "last_reply": run_state.get("last_reply", "") if resume else "",
            "last_reply_time": run_state.get("last_reply_time", "") if resume else "",
            "paused": False,
            "wait_remaining": 0,
            "wait_total": 0,
            "wait_message": "",
            "error": "",
            "user_paused": False,
            "stop_requested": False,
        }
    )
    sync_resume_status()
    handler = None
    # bot wait instructions collect here: (time, seconds, reply text)
    pending_waits: deque[tuple[float, float, str]] = deque()
    # bot skip-row replies collect here: (time, reply text, row at arrival)
    pending_skips: deque[tuple[float, str, Any]] = deque()
    last_message = str(resume.get("last_message", "")) if resume else ""
    last_label = str(resume.get("last_label", "")) if resume else ""
    stopped = False
    completed = False
    skip_final_wait = False  # last row skipped by bot reply: finish cleanly

    def step_label_for(step_index: int, step: dict[str, Any]) -> str:
        if step["type"] == "button":
            return f"Button {step_index}"
        return f"{col_letter(int(step.get('column', 0)))} column"

    def advance(row_idx: int, step_idx: int) -> None:
        """Persist the NEXT position after a finished/skipped step."""
        nxt_row, nxt_step = row_idx, step_idx + 1
        if nxt_step >= len(steps):
            nxt_row, nxt_step = row_idx + 1, 0
        if nxt_row >= len(rows):
            if last_message and reply_wait > 0:
                set_resume_position(len(rows) - 1, len(steps) - 1, recorded=True,
                                    phase="final", final_resend=False,
                                    last_message=last_message, last_label=last_label)
            else:
                clear_resume()
        else:
            set_resume_position(nxt_row, nxt_step, recorded=False,
                                last_message=last_message, last_label=last_label)

    try:
        tg = await get_client()
        entity = await tg.get_entity(bot)

        async def on_reply(event: Any) -> None:
            text = (event.raw_text or "").strip()
            if not text:
                text = "(message/file without text)"
            entry = {
                "time": now_text(),
                "date": datetime.now().astimezone().strftime("%Y-%m-%d"),
                "row": run_context.get("row"),
                "step": run_context.get("step"),
                "type": "reply",
                "sent": "",
                "reply": text,
            }
            results.append(entry)
            save_results()
            run_state["last_reply"] = text
            run_state["last_reply_time"] = entry["time"]
            add_log(f"Bot reply: {text[:300]}")
            _msg = getattr(event, "message", None)
            record_approved(text, row=run_context.get("row"),
                            message_id=getattr(_msg, "id", None) or getattr(event, "id", None))
            if is_skip_row_reply(text):
                # Skip-row wins over any wait wording in the same reply.
                pending_skips.append((time.monotonic(), text, run_context.get("row")))
            else:
                wait_seconds = parse_wait_seconds(text)
                if wait_seconds is not None:
                    pending_waits.append((time.monotonic(), wait_seconds, text))

        handler = on_reply
        tg.add_event_handler(handler, events.NewMessage(from_users=entity))
        if resuming and start_phase == "final":
            add_log(f"Resumed: bot {bot}, final reply wait.")
        elif resuming:
            add_log(f"Resumed from row {start_row + 1}, step {start_step + 1} "
                    f"({STEP_LABELS[start_step] if start_step < len(STEP_LABELS) else 'step'}): "
                    f"bot {bot}, {len(rows)} rows.")
        else:
            add_log(f"Started: bot {bot}, {len(rows)} rows, {len(steps)} messages per row.")

        def consume_pending_wait() -> tuple[float, str] | None:
            if not pending_waits:
                return None
            _ts, seconds, text = pending_waits.popleft()
            pending_waits.clear()  # drop duplicates of the same instruction
            return seconds, text

        def consume_pending_skip(current_row: int | None = None) -> str | None:
            """Return a pending skip-row reply for current_row, if any.
            A reply that arrived during an earlier, already-finished row
            is stale and dropped. Skip-row wins: pending waits are dropped."""
            while pending_skips:
                _ts, text, row_at_arrival = pending_skips.popleft()
                if (current_row is not None and isinstance(row_at_arrival, int)
                        and row_at_arrival < current_row):
                    continue  # that row already finished; nothing to skip
                pending_skips.clear()  # drop duplicates
                pending_waits.clear()
                return text
            return None

        async def pause_countdown(seconds: float, message: str) -> None:
            """Send nothing during the wait; live panel shows the countdown."""
            total = max(1, int(seconds + 0.999))
            run_state.update(
                {"paused": True, "wait_total": total, "wait_remaining": total, "wait_message": message}
            )
            add_log(
                f"⏳ Bot asked to wait — paused for {total} seconds, "
                "then it resumes from where it stopped.",
                "warning",
            )
            end = time.monotonic() + max(0.0, seconds)
            while not stop_requested and not pending_skips:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                run_state["wait_remaining"] = max(0, int(remaining + 0.999))
                await asyncio.sleep(min(0.25, remaining))
            run_state.update({"paused": False, "wait_remaining": 0, "wait_total": 0, "wait_message": ""})
            if not stop_requested and not pending_skips:
                add_log("Wait over — resuming from where it stopped.")

        async def send_with_floodwait(message: str, row_index: int | None = None) -> str:
            """Send; on Telegram FloodWait, pause and resend the same message.
            Returns "sent" | "stopped" (not sent) | "skipped" | "skip_row"."""
            attempts = 0
            while not stop_requested:
                if consume_pending_skip(row_index) is not None:
                    return "skip_row"
                try:
                    await tg.send_message(entity, message)
                    return "sent"
                except FloodWaitError as exc:
                    attempts += 1
                    if attempts > WAIT_MAX_RETRIES:
                        add_log("Telegram asked to wait too many times — message skipped.", "warning")
                        return "skipped"
                    await pause_countdown(exc.seconds + 1, f"Telegram asked to wait: {exc.seconds} seconds")
            return "stopped"

        async def wait_window(seconds: float) -> bool:
            """Step wait; returns early if the bot says wait."""
            end = time.monotonic() + max(0.0, seconds)
            while not stop_requested:
                if pending_waits or pending_skips:
                    return True
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.25, remaining))
            return bool(pending_waits or pending_skips)

        async def attempt_step(row_index: int, step_index: int, step: dict[str, Any],
                               step_label: str, message: str, recorded: bool) -> str:
            """One step incl. bot-wait pause+resend loop.
            Returns "done" | "skipped" | "skip_row" | "stop_resend" | "stop_next".
            skip_row: bot said the login is already used — abandon the
            rest of this row. stop_resend: resume must re-send this step
            (not sent yet, or bot rejected it with a wait reply).
            stop_next: step is sent and accepted; resume continues with
            the next step."""
            nonlocal last_message, last_label
            attempts = 0
            while not stop_requested:
                if consume_pending_skip(row_index) is not None:
                    return "skip_row"
                pending = consume_pending_wait()
                if pending is not None:
                    seconds, text = pending
                    attempts += 1
                    if attempts > WAIT_MAX_RETRIES:
                        add_log(
                            f"Row {row_index}, {step_label}: bot asked to wait too many times — step skipped.",
                            "warning",
                        )
                        return "skipped"
                    await pause_countdown(seconds + 1, text)
                    if stop_requested:
                        set_resume_position(row_index - 1, step_index - 1, recorded=recorded,
                                            last_message=last_message, last_label=last_label)
                        return "stop_resend"
                    # after the pause the same step message is resent (below)
                outcome = await send_with_floodwait(message, row_index)
                if outcome == "skip_row":
                    return "skip_row"
                if outcome == "stopped":
                    set_resume_position(row_index - 1, step_index - 1, recorded=recorded,
                                        last_message=last_message, last_label=last_label)
                    return "stop_resend"
                if outcome == "skipped":
                    return "skipped"
                run_state["last_sent"] = message
                last_message = message
                last_label = step_label
                if not recorded:
                    recorded = True
                    run_state["sent"] += 1
                    results.append(
                        {
                            "time": now_text(),
                            "date": datetime.now().astimezone().strftime("%Y-%m-%d"),
                            "row": row_index,
                            "step": step_index,
                            "type": step["type"],
                            "sent": message,
                            "reply": "",
                        }
                    )
                    save_results()
                    add_log(f"Row {row_index}, step {step_index} sent: {message[:300]}")
                else:
                    add_log(f"Row {row_index}, {step_label} resent: {message[:300]}")
                # watch at least 2s to catch a bot wait reply
                window = max(float(step.get("wait", 0)), 2.0)
                window_end = time.monotonic() + window
                if await wait_window(window):
                    if consume_pending_skip(row_index) is not None:
                        # finish the normal per-message wait, then skip row
                        await interruptible_sleep(window_end - time.monotonic())
                        return "skip_row"
                    if stop_requested:
                        # bot rejected this step — resume re-sends it
                        set_resume_position(row_index - 1, step_index - 1, recorded=True,
                                            last_message=last_message, last_label=last_label)
                        return "stop_resend"
                    continue  # pause, then resend the same message
                if stop_requested:
                    return "stop_next"
                return "done"
            # Stop pressed before this step was (re)sent. A skip-row
            # reply still wins: resume must start at the next row.
            if consume_pending_skip(row_index) is not None:
                return "skip_row"
            set_resume_position(row_index - 1, step_index - 1, recorded=recorded,
                                last_message=last_message, last_label=last_label)
            return "stop_resend"

        if start_phase != "final":
            for row_idx in range(start_row, len(rows)):
                if stopped:
                    break
                row = rows[row_idx]
                row_index = row_idx + 1
                run_state["current_row"] = row_index
                if not (resuming and row_idx == start_row and start_step > 0):
                    add_log(f"— Row {row_index} started —")
                first_step = start_step if row_idx == start_row else 0
                for step_idx in range(first_step, len(steps)):
                    step = steps[step_idx]
                    step_index = step_idx + 1
                    if stop_requested:
                        set_resume_position(row_idx, step_idx,
                                            recorded=start_recorded if (row_idx == start_row and step_idx == start_step) else False,
                                            last_message=last_message, last_label=last_label)
                        stopped = True
                        break
                    run_context.update({"row": row_index, "step": step_index})
                    step_label = step_label_for(step_index, step)
                    run_state["current_step"] = step_index
                    run_state["current_step_label"] = step_label
                    if step["type"] == "button":
                        message = str(step.get("text", "")).strip()
                    else:
                        column = int(step.get("column", 0))
                        value = row[column] if column < len(row) else ""
                        message = str(step.get("template", "{value}")).replace("{value}", str(value))
                    recorded = start_recorded if (row_idx == start_row and step_idx == start_step) else False
                    # Persist current position before sending, so a crash
                    # or Stop here resumes at exactly this step.
                    set_resume_position(row_idx, step_idx, recorded=recorded,
                                        last_message=last_message, last_label=last_label)
                    if not message.strip():
                        add_log(f"Row {row_index}, step {step_index}: nothing to send, skipped.", "warning")
                        advance(row_idx, step_idx)
                        continue
                    outcome = await attempt_step(row_index, step_index, step,
                                                 step_label, message, recorded)
                    if outcome == "skip_row":
                        # Bot: login already used — abandon rest of row.
                        if row_idx + 1 < len(rows):
                            add_log(
                                f"Bot: login already used — skipping row {row_index}, "
                                "starting next row.",
                                "warning",
                            )
                            set_resume_position(row_idx + 1, 0, recorded=False,
                                                last_message=last_message, last_label=last_label)
                            if stop_requested:
                                stopped = True
                            break  # next row (or paused at its start)
                        add_log(
                            f"Bot: login already used — skipping row {row_index} "
                            "(last row), finishing.",
                            "warning",
                        )
                        clear_resume()
                        skip_final_wait = True
                        completed = True
                        break
                    elif outcome in ("done", "skipped"):
                        advance(row_idx, step_idx)
                    elif outcome == "stop_next":
                        advance(row_idx, step_idx)
                        stopped = True
                        break
                    else:  # stop_resend — position already persisted
                        stopped = True
                        break

        if not stopped and not skip_final_wait:
            # Final reply wait (also the entry point when resuming phase=final).
            need_resend = bool(resume and resume.get("final_resend") and last_message)
            final_retries = 0
            while reply_wait > 0 or need_resend:
                if consume_pending_skip() is not None:
                    add_log(
                        "Bot: login already used — skipping last row, finishing.",
                        "warning",
                    )
                    clear_resume()
                    completed = True
                    break
                if stop_requested:
                    if pending_waits or need_resend:
                        set_resume_position(len(rows) - 1, len(steps) - 1, recorded=True,
                                            phase="final", final_resend=True,
                                            last_message=last_message, last_label=last_label)
                    else:
                        clear_resume()
                        completed = True
                    stopped = not completed
                    break
                if need_resend:
                    outcome = await send_with_floodwait(last_message)
                    if outcome == "skip_row":
                        add_log(
                            "Bot: login already used — skipping last row, finishing.",
                            "warning",
                        )
                        clear_resume()
                        completed = True
                        break
                    if outcome == "stopped":
                        set_resume_position(len(rows) - 1, len(steps) - 1, recorded=True,
                                            phase="final", final_resend=True,
                                            last_message=last_message, last_label=last_label)
                        stopped = True
                        break
                    need_resend = False
                    if outcome == "sent":
                        run_state["last_sent"] = last_message
                        add_log(f"Last step ({last_label}) resent: {last_message[:300]}")
                    if reply_wait <= 0:
                        break
                add_log(f"Waiting {reply_wait:g} seconds for the last reply…")
                run_context.update({"row": len(rows), "step": len(steps)})
                if not await wait_window(reply_wait):
                    if stop_requested:
                        # Stopped during final wait, no wait instruction:
                        # everything was sent — run is complete.
                        clear_resume()
                        completed = True
                    break
                if consume_pending_skip() is not None:
                    add_log(
                        "Bot: login already used — skipping last row, finishing.",
                        "warning",
                    )
                    clear_resume()
                    completed = True
                    break
                pending = consume_pending_wait()
                if pending is None or not last_message:
                    if stop_requested:
                        set_resume_position(len(rows) - 1, len(steps) - 1, recorded=True,
                                            phase="final", final_resend=bool(last_message),
                                            last_message=last_message, last_label=last_label)
                        stopped = True
                    break
                final_retries += 1
                if final_retries > WAIT_MAX_RETRIES:
                    add_log("Bot asked to wait too many times — run finished.", "warning")
                    break
                seconds, text = pending
                await pause_countdown(seconds + 1, text)
                if stop_requested:
                    set_resume_position(len(rows) - 1, len(steps) - 1, recorded=True,
                                        phase="final", final_resend=True,
                                        last_message=last_message, last_label=last_label)
                    stopped = True
                    break
                need_resend = True
            if not stopped:
                completed = True
                clear_resume()

        if stopped and resume_state:
            add_log(
                f"⏸ Paused at row {run_state.get('resume_row')}, "
                f"{run_state.get('resume_step_label') or 'next step'} — "
                "press Resume to continue from here.",
                "warning",
            )
        elif completed:
            add_log("All rows finished.")
    except Exception as exc:
        run_state["error"] = str(exc)
        add_log(f"Run problem: {exc}", "error")
        # Position was persisted before the current step, so Resume
        # retries from there instead of restarting.
    finally:
        if handler is not None and client is not None:
            try:
                client.remove_event_handler(handler)
            except Exception:
                pass
        run_state.update(
            {
                "running": False,
                "finished_at": now_text() if completed or run_state["error"] else None,
                "current_row": None,
                "current_step": None,
                "current_step_label": "",
                "paused": False,
                "wait_remaining": 0,
                "wait_total": 0,
                "wait_message": "",
                "stop_requested": False,
            }
        )
        sync_resume_status()
        run_context.update({"row": None, "step": None})


async def start_run(payload: dict[str, Any]) -> dict[str, Any]:
    global run_task, stop_requested
    if run_state["running"]:
        raise ApiError(status_code=400, detail="A run is already active.")
    if delete_state["active"]:
        raise ApiError(status_code=400,
                       detail="Deleting contacts & chats is in progress — wait for it to finish, then start.")
    bot = payload_str(payload, "bot").strip()
    has_header = False
    reply_wait = payload.get("reply_wait", 5)
    if not isinstance(reply_wait, (int, float)) or isinstance(reply_wait, bool):
        reply_wait = 5
    steps = normalize_steps(payload.get("steps"))
    errors, _warnings = validate_workflow(bot, steps)
    if errors:
        raise ApiError(status_code=400, detail=" ".join(errors))
    if not data_rows_for(has_header):
        raise ApiError(status_code=400, detail="Upload an Excel/CSV file first.")
    if pending_login is not None:
        raise ApiError(status_code=400,
                       detail="Finish adding the account (or cancel) first.")
    if not await refresh_telegram_state():
        raise ApiError(status_code=400, detail="Not logged in to Telegram. Login first.")
    config.update({"bot": bot, "steps": steps, "has_header": has_header})
    save_config()
    # Resume exactly where Stop paused — unless the file changed since.
    resume = None
    if resume_state:
        rows = data_rows_for(has_header)
        valid = (
            resume_state.get("dataset_key") == dataset_key()
            and 0 <= int(resume_state.get("row", 0)) < len(rows)
            and 0 <= int(resume_state.get("step", 0)) < len(steps)
        )
        if valid:
            resume = dict(resume_state)
        else:
            clear_resume()
            add_log("Saved pause position no longer matches the file — starting from the beginning.", "warning")
    stop_requested = False
    run_task = asyncio.create_task(
        run_workflow(bot, steps, has_header, max(0.0, min(float(reply_wait), 300)), resume=resume)
    )
    if resume:
        message = (f"Resuming from row {int(resume.get('row', 0)) + 1}, "
                   f"{run_state.get('resume_step_label') or 'next step'}.")
    else:
        message = "Started."
    return {"ok": True, "message": message, "run": run_state}


def stop_run() -> dict[str, Any]:
    global stop_requested
    if not run_state["running"]:
        return {"ok": True, "message": "Nothing is running.", "run": run_state}
    stop_requested = True
    run_state["stop_requested"] = True
    add_log("Stop pressed — pausing here. Press Resume to continue from this exact spot.", "warning")
    return {"ok": True, "message": "Pausing… press Resume to continue from here.", "run": run_state}


def get_logs(since: int = 0) -> dict[str, Any]:
    return {
        "ok": True,
        "logs": [entry for entry in logs if entry["id"] > since],
        "run": run_state,
        "delete_all": dict(delete_state),
        "telegram_state": telegram_state,
        "results_count": len(results),
    }


def clear_results() -> dict[str, Any]:
    if run_state["running"]:
        raise ApiError(status_code=400, detail="A run is active — stop it first.")
    results.clear()
    save_results()
    # Clearing results also resets the pause position — next Start is fresh.
    clear_resume()
    run_state.update({"sent": 0, "finished_at": None, "error": "",
                      "last_sent": "", "last_reply": "", "last_reply_time": ""})
    return {"ok": True, "message": "Previous results cleared. Next Start begins from the beginning."}


def download_results(format: str = "txt") -> tuple[bytes, str, str]:
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    if format == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["date", "time", "row", "step", "type", "sent", "reply"])
        for entry in results:
            writer.writerow(
                [
                    entry.get("date", ""),
                    entry.get("time", ""),
                    entry.get("row", ""),
                    entry.get("step", ""),
                    entry.get("type", ""),
                    entry.get("sent", ""),
                    entry.get("reply", ""),
                ]
            )
        return (
            buffer.getvalue().encode("utf-8"),
            "text/csv; charset=utf-8",
            f"telegram-results-{stamp}.csv",
        )
    lines = []
    for entry in results:
        date = entry.get("date", "")
        if entry.get("type") == "reply":
            lines.append(f"{entry.get('reply', '')} | {date}")
        else:
            lines.append(f"{entry.get('sent', '')} | {date}")
    return (
        ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8"),
        "text/plain; charset=utf-8",
        f"telegram-results-{stamp}.txt",
    )



# --------------------------------------------------------------------------- #
# HTTP server (Python stdlib only — no extra Termux packages)
# Telethon async work runs in its own thread/event loop.
# --------------------------------------------------------------------------- #
telegram_loop: asyncio.AbstractEventLoop | None = None


def run_on_telegram_loop(coro: Any, timeout: float | None = None) -> Any:
    if telegram_loop is None:
        raise ApiError(500, "Telegram loop is not running.")
    future = asyncio.run_coroutine_threadsafe(coro, telegram_loop)
    return future.result(timeout=timeout)


def parse_upload_form(body: bytes, content_type: str) -> tuple[str, bytes, bool]:
    """Extract file and has_header from the upload form (stdlib)."""
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "")
    if not match:
        raise ApiError(400, "Invalid upload type.")
    boundary = (match.group(1) or match.group(2)).strip().encode()
    filename = ""
    raw_file: bytes | None = None
    has_header = False
    for part in body.split(b"--" + boundary):
        if part in (b"", b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"--"):
            part = part[:-2]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        disposition = ""
        for line in head.decode("utf-8", errors="ignore").split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                disposition = line
        name_match = re.search(r'name="([^"]*)"', disposition)
        if not name_match:
            continue
        field = name_match.group(1)
        if field == "file":
            file_match = re.search(r'filename="([^"]*)"', disposition)
            filename = file_match.group(1) if file_match else "upload"
            raw_file = data
        elif field == "has_header":
            has_header = data.decode("utf-8", errors="ignore").strip().lower() in (
                "true", "1", "yes", "on",
            )
    if raw_file is None:
        raise ApiError(400, "File not found.")
    return filename, raw_file, has_header


class Handler(BaseHTTPRequestHandler):
    server_version = "TelegramBotAutomation/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass  # own log is enough, keep terminal clean

    # -- CORS: let the GitHub Pages HTML call the Termux backend ---- #
    def cors_origin(self) -> str | None:
        origin = (self.headers.get("Origin") or "").strip()
        if origin == "https://ammonarul-islam.github.io":
            return origin
        if re.fullmatch(r"https?://(127\.0\.0\.1|localhost)(:\d+)?", origin):
            return origin
        return None

    def cors_headers(self) -> dict[str, str]:
        origin = self.cors_origin()
        if not origin:
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Allow-Private-Network": "true",
            "Access-Control-Expose-Headers": "Content-Disposition",
            "Vary": "Origin",
        }

    def do_OPTIONS(self) -> None:
        headers = self.cors_headers()
        self.send_response(204)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- response helper ---------------------------------------------------- #
    def send_bytes(self, status_code: int, body: bytes, content_type: str,
                   extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in self.cors_headers().items():
            self.send_header(key, value)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status_code: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_bytes(status_code, body, "application/json; charset=utf-8")

    def read_body(self, limit: int = 21 * 1024 * 1024) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ApiError(400, "File is larger than 20 MB.")
        return self.rfile.read(length) if length > 0 else b""

    def read_json(self) -> dict[str, Any]:
        raw = self.read_body(limit=2 * 1024 * 1024)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ApiError(400, "Invalid data sent.") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "Invalid data sent.")
        return data

    # -- routing ------------------------------------------------------------ #
    def do_GET(self) -> None:
        self.handle_request()

    def do_HEAD(self) -> None:
        self.handle_request()

    def do_POST(self) -> None:
        self.handle_request()

    def handle_request(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if self.command in ("GET", "HEAD") and path == "/":
                # pull fresh HTML from GitHub before serving, when no run is active
                pulled = maybe_auto_update() if self.command == "GET" else ""
                if not FRONTEND.exists():
                    raise ApiError(500, "frontend/index.html not found.")
                self.send_bytes(
                    200, FRONTEND.read_bytes(), "text/html; charset=utf-8",
                    {"Cache-Control": "no-cache"},
                )
                if pulled == "backend":
                    threading.Timer(1.0, _restart_for_update).start()
            elif self.command == "GET" and path == "/api/health":
                self.send_json(200, health())
            elif self.command == "GET" and path == "/api/status":
                # the Pages frontend polls this — use it to notice updates
                check_for_update_in_background()
                self.send_json(200, status())
            elif self.command == "GET" and path == "/api/telegram/avatar":
                photo = run_on_telegram_loop(get_avatar(query.get("account", [None])[0]), timeout=60)
                if not photo:
                    raise ApiError(404, "No profile photo.")
                self.send_bytes(
                    200, photo, "image/jpeg",
                    {"Cache-Control": "private, max-age=3600"},
                )
            elif self.command == "GET" and path == "/api/config":
                self.send_json(200, get_config())
            elif self.command == "GET" and path == "/api/dataset":
                self.send_json(200, get_dataset())
            elif self.command == "GET" and path == "/api/logs":
                since_raw = query.get("since", ["0"])[0]
                since = int(since_raw) if str(since_raw).lstrip("-").isdigit() else 0
                self.send_json(200, get_logs(since))
            elif self.command == "GET" and path == "/api/results/download":
                body, content_type, filename = download_results(query.get("format", ["txt"])[0])
                self.send_bytes(
                    200, body, content_type,
                    {"Content-Disposition": f'attachment; filename="{filename}"'},
                )
            elif self.command == "POST" and path == "/api/config":
                self.send_json(200, save_config_endpoint(self.read_json()))
            elif self.command == "POST" and path == "/api/validate":
                self.send_json(200, validate_endpoint(self.read_json()))
            elif self.command == "POST" and path == "/api/telegram/send-code":
                self.send_json(200, run_on_telegram_loop(send_code(self.read_json()), timeout=120))
            elif self.command == "POST" and path == "/api/telegram/verify":
                self.send_json(200, run_on_telegram_loop(verify(self.read_json()), timeout=120))
            elif self.command == "POST" and path == "/api/telegram/logout":
                self.send_json(200, run_on_telegram_loop(logout(self.read_json()), timeout=60))
            elif self.command == "POST" and path == "/api/accounts/add/start":
                payload = self.read_json(); payload["add_account"] = True
                self.send_json(200, run_on_telegram_loop(send_code(payload), timeout=120))
            elif self.command == "POST" and path == "/api/accounts/add/verify":
                self.send_json(200, run_on_telegram_loop(verify(self.read_json()), timeout=120))
            elif self.command == "POST" and path == "/api/accounts/add/cancel":
                self.send_json(200, run_on_telegram_loop(cancel_add_account(self.read_json()), timeout=60))
            elif self.command == "POST" and path == "/api/accounts/switch":
                self.send_json(200, run_on_telegram_loop(switch_account(self.read_json()), timeout=60))
            elif self.command == "POST" and path == "/api/accounts/logout":
                self.send_json(200, run_on_telegram_loop(logout(self.read_json()), timeout=60))
            elif self.command == "POST" and path == "/api/upload":
                body = self.read_body()
                filename, raw, has_header = parse_upload_form(
                    body, self.headers.get("Content-Type", "")
                )
                self.send_json(200, upload(filename, raw, has_header))
            elif self.command == "POST" and path == "/api/run":
                self.send_json(200, run_on_telegram_loop(start_run(self.read_json()), timeout=120))
            elif self.command == "POST" and path == "/api/run/stop":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, stop_run())
            elif self.command == "POST" and path == "/api/results/clear":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, clear_results())
            elif self.command == "GET" and path == "/api/approved/download.xlsx":
                body, content_type, filename = build_approved_xlsx()
                self.send_bytes(
                    200, body, content_type,
                    {"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                clear_approved()  # downloaded — no longer kept on the server
            elif self.command == "POST" and path == "/api/approved/clear":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, clear_approved_endpoint())
            elif self.command == "POST" and path == "/api/dataset/delete":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, delete_dataset())
            elif self.command == "POST" and path == "/api/delete-all/scan":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, run_on_telegram_loop(scan_delete_all(), timeout=300))
            elif self.command == "POST" and path == "/api/delete-all":
                payload = self.read_json()
                self.send_json(200, run_on_telegram_loop(start_delete_all(payload), timeout=120))
            elif self.command == "POST" and path == "/api/delete-all/stop":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, stop_delete_all())
            elif path in {
                "/", "/api/health", "/api/status", "/api/config", "/api/dataset",
                "/api/logs", "/api/results/download", "/api/validate",
                "/api/telegram/send-code", "/api/telegram/verify",
                "/api/telegram/logout", "/api/telegram/avatar",
                "/api/accounts/add/start", "/api/accounts/add/verify",
                "/api/accounts/add/cancel", "/api/accounts/switch",
                "/api/accounts/logout",
                "/api/upload", "/api/run",
                "/api/run/stop", "/api/results/clear", "/api/dataset/delete",
                "/api/approved/download.xlsx", "/api/approved/clear",
                "/api/delete-all/scan", "/api/delete-all",
                "/api/delete-all/stop",
            }:
                raise ApiError(405, "Method not allowed here.")
            else:
                raise ApiError(404, "Not found.")
        except ApiError as exc:
            self.send_json(exc.status_code, {"ok": False, "detail": exc.detail})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # unexpected problem — keep the server up
            add_log(f"Server problem: {exc}", "error")
            try:
                self.send_json(500, {"ok": False, "detail": f"Server problem: {exc}"})
            except Exception:
                pass


def start_telegram_loop() -> None:
    global telegram_loop
    telegram_loop = asyncio.new_event_loop()

    def runner() -> None:
        asyncio.set_event_loop(telegram_loop)
        if active_account():
            telegram_loop.create_task(refresh_telegram_state())
        telegram_loop.run_forever()

    threading.Thread(target=runner, name="telegram-loop", daemon=True).start()


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    # pull an update once at startup too (fail silently); if the backend
    # code itself changed, restart straight into the new code
    if maybe_auto_update(force=True, timeout=10.0) == "backend":
        _restart_for_update()
    start_telegram_loop()
    server = ThreadingHTTPServer((host, port), Handler)
    print("", flush=True)
    print("Website is running. Open this link:", flush=True)
    print(f"http://127.0.0.1:{port}", flush=True)
    print("", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping backend…", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
