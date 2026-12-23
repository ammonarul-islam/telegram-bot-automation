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
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend" / "index.html"
DETAILS_FRONTEND = ROOT / "details" / "index.html"

# Installable-app (PWA) static files, whitelisted for the
# backend-served fallback pages. On GitHub Pages the same files are
# served directly from frontend/ and details/.
PWA_FILES = {}
for _prefix, _folder in (("", "frontend"), ("/frontend", "frontend"),
                         ("/details", "details")):
    for _name, _type in (
        ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
        ("sw.js", "text/javascript; charset=utf-8"),
        ("icon.svg", "image/svg+xml"),
        ("icon-maskable.svg", "image/svg+xml"),
    ):
        PWA_FILES[f"{_prefix}/{_name}"] = (ROOT / _folder / _name, _type)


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
# Approved usernames and internal results are memory-only now (Muhammad,
# 2026-12-17: unnecessary work data must not stay saved on the server).
# These paths are only for deleting legacy files left by older versions.
LEGACY_RESULTS_FILE = DATA_DIR / "results.json"
LEGACY_APPROVED_FILE = DATA_DIR / "approved.json"
RESUME_FILE = DATA_DIR / "resume.json"
# Small flag: the last run finished all rows. Written on completion,
# deleted by the refresh-cleanup (and on new upload / new run). It lets
# a page refresh after work finishes delete the work data — even if the
# backend restarted in between. Nothing is deleted before that refresh.
WORK_FINISHED_FILE = DATA_DIR / "work_finished.json"
# Separate details-submit website (Muhammad, 2026-12-18): same backend
# and same Telegram logins, but its own dataset/settings/resume/log.
DETAILS_DATASET_FILE = DATA_DIR / "details_dataset.json"
DETAILS_RESUME_FILE = DATA_DIR / "details_resume.json"
DETAILS_WORK_FINISHED_FILE = DATA_DIR / "details_work_finished.json"
DETAILS_CONFIG_FILE = DATA_DIR / "details_config.json"
SESSION_PATH = DATA_DIR / "telegram"  # legacy single-account session (migrated)
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
SESSIONS_DIR = DATA_DIR / "sessions"
MAX_ACCOUNTS = 10


def _remove_legacy_work_files() -> None:
    """Delete legacy approved/results files. Dataset/resume/sessions/
    config/accounts are unfinished-work or login data — never touched."""
    for legacy in (LEGACY_APPROVED_FILE, LEGACY_RESULTS_FILE):
        try:
            legacy.unlink(missing_ok=True)
        except OSError:
            pass


_remove_legacy_work_files()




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
# After each send, watch at least this long for a bot wait/success
# reply before sending the next message.
REPLY_CHECK_MIN_SECONDS = 2.0
# Accounts working in rotation during a run (Muhammad, 2026-12-18):
# ALL logged-in accounts, in Switch-list order (storage cap is 10).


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
# The login value is kept (memory only) as an approved username.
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


# Bot reply meaning the row just submitted is SUCCESSFUL (Muhammad,
# corrected 2026-12-18): after column A details are pasted, the bot
# asks for the account password. The earlier "✍️ Enter the Twit(X)
# acc login..." prompt is the bot ASKING for the login — it is NOT
# success and must never save a row or trigger Cancel. The invalid
# reply is "❌ This login is already used. Please choose another."
# (SKIP_ROW_PHRASES above). Only replies arriving after A was
# submitted for the current row count — see record_successful_row.
SUCCESS_ROW_PHRASES = (
    "now enter the acc password",
    "enter the acc password",
)


def is_success_row_reply(text: str) -> bool:
    """True for "✍️ Now enter the acc password:" — case-insensitive;
    emoji/punctuation/spacing ignored. False for the login prompt."""
    if not text:
        return False
    normalized = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    normalized = re.sub(r"\s+", " ", normalized)
    return any(phrase in normalized for phrase in SUCCESS_ROW_PHRASES)


def normalize_reply(text: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()
    return re.sub(r"\s+", " ", normalized)


# Smart recovery (Muhammad, 2026-12-18): the bot does not always
# reply with the same text. When a reply is abnormal / out of the
# serial flow, the site sends "/start" and restarts that row fresh
# from Button 1 (max 2 recoveries per row, then the row is skipped).
RECOVERY_TEXT = "/start"
RECOVERY_MAX_ATTEMPTS = 2

# Details/file-submit website only (Muhammad, 2026-12-22): approvals
# from the bot can take a long time after the last submit — there is
# NO fixed duration. After a clean finish the site keeps listening
# and showing approved usernames until the LAST username in the file
# (last non-empty column A) is approved — then all approvals have
# come and the wait ends by itself. Stop ends it early; if that last
# username never approves, the wait runs until he stops it.

# The bot asking for the login — expected before column A is pasted,
# abnormal if it comes again after A was already pasted.
LOGIN_PROMPT_PHRASES = (
    "enter the twit x acc login",
    "enter the twit acc login",
    "enter twit x acc login",
    "enter the acc login",
    "enter acc login",
    "enter the login",
    "enter login",
    "send the login",
    "send login",
)


def is_login_prompt_reply(text: str) -> bool:
    normalized = normalize_reply(text)
    return bool(normalized) and any(
        phrase in normalized for phrase in LOGIN_PROMPT_PHRASES)


# Clearly erroneous replies. During Button 1/2/3 only these count as
# abnormal; ordinary menu/prompt replies proceed as before.
ERROR_REPLY_PHRASES = (
    "error", "invalid", "wrong", "not found", "failed", "failure",
    "try again", "something went wrong", "not recognized",
    "not recognised", "unknown command", "does not exist",
    "doesnt exist", "no such", "cannot process", "could not process",
    "unable to process", "session expired", "timed out", "timeout",
)


def is_error_reply(text: str) -> bool:
    normalized = normalize_reply(text)
    return bool(normalized) and any(
        phrase in normalized for phrase in ERROR_REPLY_PHRASES)


def is_known_reply(text: str) -> bool:
    """Replies that are part of the normal serial flow and must never
    trigger /start recovery."""
    return bool(
        is_success_row_reply(text)
        or is_skip_row_reply(text)
        or is_login_prompt_reply(text)
        or parse_approved_reply(text)
        or parse_wait_seconds(text) is not None
    )


def abnormal_reply_reason(text: str, after_a: bool) -> str | None:
    """Why this reply is abnormal for the current phase, else None.

    After column A was pasted, the only normal outcomes are success
    (password prompt), invalid (already used), wait, or report
    approved — anything else (including the login prompt coming
    again) is abnormal. During Button 1/2/3 only clearly erroneous
    replies are abnormal; menus/prompts proceed as before."""
    if not text or not text.strip():
        return None
    if is_success_row_reply(text) or is_skip_row_reply(text) \
            or parse_approved_reply(text) \
            or parse_wait_seconds(text) is not None:
        return None
    if after_a:
        if is_login_prompt_reply(text):
            return "bot asked for the login again after column A was pasted"
        return "unexpected reply after column A was pasted"
    if is_login_prompt_reply(text):
        return None
    if is_error_reply(text):
        return "error reply during the button steps"
    return None


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
config: dict[str, Any] = read_json(CONFIG_FILE, {})
details_config: dict[str, Any] = read_json(DETAILS_CONFIG_FILE, {})


def _fresh_run_state() -> dict[str, Any]:
    return {
        "running": False, "started_at": None, "finished_at": None,
        "current_row": None, "total_rows": 0, "current_step": None,
        "current_step_label": "", "total_messages": 0, "sent": 0,
        "last_sent": "", "last_reply": "", "last_reply_time": "",
        "paused": False, "wait_remaining": 0, "wait_total": 0,
        "wait_message": "", "error": "", "user_paused": False,
        "stop_requested": False, "can_resume": False,
        "resume_row": None, "resume_step": None, "resume_step_label": "",
        "accounts": [], "account_ids": [], "rotation_note": "",
        "approval_wait": False, "approval_wait_elapsed": 0,
        "approval_wait_target": "",
    }


class ModeState:
    """One website's isolated work state. The A-column site and the
    details site share Telegram logins/accounts only; dataset,
    settings, resume, log, approved list and cleanup are separate,
    so uploading/running/cleaning on one never wipes the other."""

    def __init__(self, name: str, label: str, dataset_file: Path,
                 resume_file: Path, finished_file: Path,
                 step_labels: list[str]) -> None:
        self.name = name
        self.label = label
        self.dataset_file = dataset_file
        self.resume_file = resume_file
        self.finished_file = finished_file
        self.step_labels = step_labels
        self.dataset: dict[str, Any] = read_json(dataset_file, {}) or {}
        self.results: list[dict[str, Any]] = []      # memory only
        self.approved: list[dict[str, Any]] = []     # memory only
        # Details site only: rejected rows (already-used during the
        # run; not-approved finalised when the approval wait ends).
        self.rejected: list[dict[str, Any]] = []     # memory only
        self.rejected_final = False
        self.successful_rows: list[dict[str, Any]] = []   # A site only
        self.pending_cancel_rows: list[dict[str, Any]] = []  # A site only
        self.invalid_cancel_keys: set[str] = set()          # A site only
        self.logs: deque[dict[str, Any]] = deque(maxlen=1000)
        self.log_counter = 0
        self.run_state = _fresh_run_state()
        self.resume_state: dict[str, Any] = read_json(resume_file, {}) or {}
        self.run_context: dict[str, Any] = {
            "row": None, "step": None, "a_submitted_row": None}
        self.run_contexts: dict[str, dict[str, Any]] = {}
        self.stop_requested = False
        self.run_task: asyncio.Task | None = None

    @property
    def settings(self) -> dict[str, Any]:
        """Bot/button/wait settings: A site keeps them in config.json
        (as before); details site has its own details_config.json."""
        return config if self.name == "a" else details_config

    def save_settings(self) -> None:
        if self.name == "a":
            save_config()
        else:
            write_json(DETAILS_CONFIG_FILE, details_config, private=True)


A_STATE = ModeState(
    "a", "Column A website", DATASET_FILE, RESUME_FILE,
    WORK_FINISHED_FILE, ["Button 1", "Button 2", "Button 3", "Column A"])
DETAILS_STATE = ModeState(
    "details", "Details website", DETAILS_DATASET_FILE,
    DETAILS_RESUME_FILE, DETAILS_WORK_FINISHED_FILE,
    ["Button 1", "Button 2", "Button 3",
     "A column", "B column", "C column", "D column"])
MODES = {"a": A_STATE, "details": DETAILS_STATE}


def other_state(state: ModeState) -> ModeState:
    return DETAILS_STATE if state is A_STATE else A_STATE


def any_run_active() -> bool:
    return any(m.run_state["running"] for m in MODES.values())


# Legacy module-level names = A-column site state (unchanged behaviour).
dataset = A_STATE.dataset
results = A_STATE.results
approved = A_STATE.approved
successful_rows = A_STATE.successful_rows
pending_cancel_rows = A_STATE.pending_cancel_rows
invalid_cancel_keys = A_STATE.invalid_cancel_keys
logs = A_STATE.logs
log_counter = 0
run_state = A_STATE.run_state
run_task: asyncio.Task | None = None
stop_requested = False
run_context = A_STATE.run_context
run_contexts = A_STATE.run_contexts
resume_state = A_STATE.resume_state
STEP_LABELS = A_STATE.step_labels

telegram_state = "not_configured" if not config.get("api_id") else "disconnected"
telegram_error = ""
account_name = ""
account_username = ""
account_phone_masked = ""
avatar_bytes: bytes | None = None
avatar_missing = False
client: TelegramClient | None = None
client_account_id: str | None = None
clients: dict[str, TelegramClient] = {}
client_lock: asyncio.Lock | None = None
accounts_store: dict[str, Any] = {"active_id": None, "accounts": []}
pending_login: dict[str, Any] | None = None
state_lock = threading.RLock()


def dataset_key(state: ModeState = A_STATE) -> str:
    return "|".join([
        str(state.dataset.get("filename") or ""),
        str(state.dataset.get("uploaded_at") or ""),
        str(len(state.dataset.get("rows", []))),
    ])


def sync_resume_status(state: ModeState = A_STATE) -> None:
    """Mirror the mode's resume_state into its run_state for the API."""
    resume_state, run_state = state.resume_state, state.run_state
    labels = state.step_labels
    if resume_state:
        run_state["can_resume"] = True
        run_state["user_paused"] = not run_state["running"]
        workers = resume_state.get("workers") or {}
        first = next(iter(workers.values()), None)
        if first is not None:
            row = int(first.get("row", 0)); step = int(first.get("step", 0))
            run_state["resume_row"] = row + 1
            run_state["resume_step"] = step + 1
            run_state["resume_step_label"] = (
                "Final reply wait" if first.get("phase") == "final"
                else (labels[step] if step < len(labels) else f"Step {step + 1}"))
        elif resume_state.get("version") == 2:
            run_state["resume_row"] = int(resume_state.get("next_row", 0)) + 1
            run_state["resume_step"] = 1
            run_state["resume_step_label"] = labels[0]
        else:  # legacy single-account record (A site only)
            row = int(resume_state.get("row", 0)); step = int(resume_state.get("step", 0))
            run_state["resume_row"] = row + 1
            run_state["resume_step"] = step + 1
            run_state["resume_step_label"] = (
                "Final reply wait" if resume_state.get("phase") == "final"
                else (labels[step] if step < len(labels) else f"Step {step + 1}"))
    else:
        run_state["can_resume"] = False
        run_state["user_paused"] = False
        run_state["resume_row"] = None
        run_state["resume_step"] = None
        run_state["resume_step_label"] = ""


def save_resume(state: ModeState = A_STATE) -> None:
    if state.resume_state:
        write_json(state.resume_file, state.resume_state, private=True)
    else:
        try:
            state.resume_file.unlink(missing_ok=True)
        except OSError:
            pass
    sync_resume_status(state)


def clear_resume(state: ModeState = A_STATE) -> None:
    state.resume_state.clear()
    save_resume(state)


# Restore paused/finished positions from before a backend restart,
# separately for each website.
for _mode in MODES.values():
    if _mode.resume_state:
        _mode.run_state["total_rows"] = len(_mode.dataset.get("rows", []))
        _mode.run_state["sent"] = int(_mode.resume_state.get("sent", 0) or 0)
        sync_resume_status(_mode)
    elif _mode.finished_file.exists():
        _flag = read_json(_mode.finished_file, {}) or {}
        _mode.run_state["finished_at"] = _flag.get("finished_at") or "finished"
        _mode.run_state["total_rows"] = len(_mode.dataset.get("rows", []))


def add_log(message: str, level: str = "info",
            state: ModeState = A_STATE) -> dict[str, Any]:
    with state_lock:
        state.log_counter += 1
        entry = {"id": state.log_counter, "time": now_text(),
                 "level": level, "message": message}
        state.logs.append(entry)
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
    if any_run_active():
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
    if any_run_active():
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
    if not _auto_update_enabled() or any_run_active():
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


def clear_approved(state: ModeState = A_STATE) -> int:
    """Remove this website's approved usernames (memory only)."""
    count = len(state.approved)
    state.approved.clear()
    _remove_legacy_work_files()
    return count


def normalize_username(value: Any) -> str:
    """Compare usernames ignoring a leading @ and case."""
    return str(value or "").strip().lstrip("@").strip().lower()


def approval_wait_target(rows: list[list[Any]]) -> str:
    """Last submitted username: column A of the last row that has
    one. Its approval means every approval has arrived."""
    for row in reversed(rows):
        if row and str(row[0]).strip():
            return str(row[0]).strip()
    return ""


def record_rejected(username: Any, row: Any = None,
                    reason: str = "already used",
                    state: ModeState = DETAILS_STATE) -> dict[str, Any] | None:
    """Keep a known rejected row's column A text (details site,
    memory only, once per username). Approved usernames never count
    as rejected."""
    if state.name != "details":
        return None
    text = str(username or "").strip()
    norm = normalize_username(text)
    if not norm:
        return None
    if any(normalize_username(e.get("username")) == norm
           for e in state.approved):
        return None
    if any(normalize_username(e.get("username")) == norm
           for e in state.rejected):
        return None
    entry = {"username": text, "row": row, "reason": reason}
    state.rejected.append(entry)
    add_log(f"❌ Rejected: {text} ({reason}) — "
            f"{len(state.rejected)} rejected so far.", state=state)
    return entry


def finalize_rejected(rows: list[list[Any]],
                      state: ModeState = DETAILS_STATE) -> int:
    """Final rejected list when the approval wait ends (details
    site): every submitted column A username that never got
    approved — already-used rows included — in file order, deduped,
    approved usernames excluded. Returns the rejected count."""
    if state.name != "details":
        return 0
    approved_norms = {normalize_username(e.get("username"))
                      for e in state.approved}
    known = {normalize_username(e.get("username")): e
             for e in state.rejected}
    final: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if not row or not str(row[0]).strip():
            continue
        text = str(row[0]).strip()
        norm = normalize_username(text)
        if norm in seen or norm in approved_norms:
            continue
        seen.add(norm)
        entry = known.get(norm) or {
            "username": text, "row": index + 1,
            "reason": "not approved"}
        entry = dict(entry)
        entry["username"] = text
        entry["row"] = index + 1
        final.append(entry)
    state.rejected[:] = final
    state.rejected_final = True
    add_log(f"❌ Rejected: {len(final)} row(s) did not get approval "
            "— download the rejected list before refreshing the page.",
            state=state)
    return len(final)


def clear_rejected(state: ModeState = DETAILS_STATE) -> int:
    count = len(state.rejected)
    state.rejected.clear()
    state.rejected_final = False
    return count


def build_rejected_xlsx(state: ModeState = DETAILS_STATE) -> tuple[bytes, str, str]:
    """Excel file with only the rejected column A usernames."""
    if state.name != "details" or not state.rejected:
        raise ApiError(400, "No rejected usernames yet.")
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Rejected"
    sheet.append(["Username"])
    for entry in state.rejected:
        sheet.append([entry.get("username", "")])
    sheet.column_dimensions["A"].width = 28
    buffer = io.BytesIO()
    workbook.save(buffer)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d")
    return (
        buffer.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        f"rejected-{stamp}.xlsx",
    )


def record_approved(text: str, row: Any = None,
                    message_id: Any = None,
                    state: ModeState = A_STATE,
                    account_id: Any = None) -> dict[str, Any] | None:
    """Keep the username from a report-approved reply (once, memory only).
    Message ids are per-account chats, so the dedupe key carries the
    account too — the same numeric id on another ID is a new approval."""
    parsed = parse_approved_reply(text)
    if not parsed:
        return None
    if message_id is not None:
        key = f"msg:{account_id or ''}:{message_id}"
    else:
        key = f"{parsed['username']}|{row}|{parsed['amount']}"
    if any(entry.get("_key") == key for entry in state.approved):
        return None  # same approval already kept — do not double-count
    entry = {
        "username": parsed["username"],
        "amount": parsed["amount"],
        "date": datetime.now().astimezone().strftime("%Y-%m-%d"),
        "time": now_text(),
        "row": row,
        "_key": key,
    }
    state.approved.append(entry)
    if state.name == "details" and state.rejected:
        norm = normalize_username(parsed["username"])
        state.rejected[:] = [
            e for e in state.rejected
            if normalize_username(e.get("username")) != norm]
    add_log(f"✅ Approved: {parsed['username']}"
            + (f" ({parsed['amount']})" if parsed["amount"] else ""),
            state=state)
    return entry


def build_approved_xlsx(state: ModeState = A_STATE) -> tuple[bytes, str, str]:
    """Excel file with only the approved usernames. Raises if none."""
    if not state.approved:
        raise ApiError(400, "No approved usernames yet.")
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Approved"
    sheet.append(["Username", "Amount", "Date"])
    for entry in state.approved:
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


def download_approved_xlsx(state: ModeState = A_STATE) -> tuple[bytes, str, str]:
    """Build the Excel file, then clear this website's list."""
    body, content_type, filename = build_approved_xlsx(state)
    clear_approved(state)
    return body, content_type, filename


def clear_approved_endpoint(state: ModeState = A_STATE) -> dict[str, Any]:
    # Kept for compatibility; the pages now use work cleanup.
    if state.run_state["running"]:
        raise ApiError(400, "A run is active — approved usernames kept.")
    count = clear_approved(state)
    return {"ok": True, "cleared": count,
            "message": "Approved usernames cleared."}


def clear_successful_rows() -> int:
    """Remove all successful rows (memory only — nothing on disk)."""
    count = len(A_STATE.successful_rows)
    A_STATE.successful_rows.clear()
    return count


def record_successful_row(text: str, account_id: str | None = None) -> dict[str, Any] | None:
    """Keep the FULL original row when the bot confirms success.

    Counts only if column A was already submitted for the current row
    (a_submitted_row set by the run when the A message is sent; it
    must equal the current row), so the same prompt arriving before
    A is sent never marks a row successful. One entry per row."""
    if not is_success_row_reply(text):
        return None
    context = A_STATE.run_contexts.get(account_id or "", A_STATE.run_context)
    row_number = context.get("row")
    if not isinstance(row_number, int) or row_number < 1:
        return None
    if context.get("a_submitted_row") != row_number:
        return None
    rows = A_STATE.dataset.get("rows", [])
    if row_number > len(rows):
        return None
    key = f"{dataset_key()}|row:{row_number}"
    if any(entry.get("_key") == key for entry in A_STATE.successful_rows):
        return None  # same row already kept — do not double-count
    full_row = list(rows[row_number - 1])
    entry = {
        "row": row_number,
        "values": full_row,
        "a_value": str(full_row[0]) if full_row else "",
        "account_id": account_id,
        "date": datetime.now().astimezone().strftime("%Y-%m-%d"),
        "time": now_text(),
        "_key": key,
    }
    A_STATE.successful_rows.append(entry)
    if not any(c.get("row") == row_number for c in A_STATE.pending_cancel_rows):
        # Cancel must go from the same account that submitted A.
        A_STATE.pending_cancel_rows.append(
            {"row": row_number, "sent": False, "account_id": account_id})
    add_log(f"✅ Successful row {row_number} saved: {entry['a_value']}")
    return entry


def queue_invalid_cancel(text: str, account_id: str | None = None) -> bool:
    """Queue exactly one "❌ Cancel" for an invalid row (Muhammad,
    2026-12-18): "❌ This login is already used..." after column A was
    pasted means the row is invalid — NOT saved/counted — but Cancel
    is still sent once, then the next row starts from Button 1.
    Duplicate invalid replies never queue a second Cancel."""
    if not is_skip_row_reply(text):
        return False
    context = A_STATE.run_contexts.get(account_id or "", A_STATE.run_context)
    row_number = context.get("row")
    if not isinstance(row_number, int) or row_number < 1:
        return False
    if context.get("a_submitted_row") != row_number:
        return False  # invalid before A pasted: plain skip, no Cancel
    if any(entry.get("row") == row_number for entry in A_STATE.successful_rows):
        return False  # already successful; its Cancel is handled there
    key = f"{dataset_key()}|row:{row_number}"
    if key in A_STATE.invalid_cancel_keys:
        return False
    A_STATE.invalid_cancel_keys.add(key)
    if not any(c.get("row") == row_number for c in A_STATE.pending_cancel_rows):
        pending_cancel_rows.append(
            {"row": row_number, "sent": False,
             "account_id": account_id, "reason": "invalid"})
    add_log(f"❌ Row {row_number} invalid (login already used) — "
            "not saved; Cancel will be sent.")
    return True


def build_successful_xlsx() -> tuple[bytes, str, str]:
    """Excel file with ONLY the successful rows, all original columns
    (A, B, C, D, E, ... however many the uploaded file has).
    Raises if none."""
    if not A_STATE.successful_rows:
        raise ApiError(400, "No successful rows yet.")
    from openpyxl import Workbook

    width = max(
        [len(entry.get("values", [])) for entry in A_STATE.successful_rows]
        + [max((len(r) for r in A_STATE.dataset.get("rows", [])), default=0)]
    )
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Successful rows"
    sheet.append([col_letter(i) for i in range(width)])
    for entry in A_STATE.successful_rows:
        values = list(entry.get("values", []))
        values += [""] * (width - len(values))
        sheet.append(values)
        # Keep text that starts with "=" as text, never a formula.
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"
    for i in range(width):
        sheet.column_dimensions[col_letter(i)].width = 24
    buffer = io.BytesIO()
    workbook.save(buffer)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d")
    return (
        buffer.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        f"successful-rows-{stamp}.xlsx",
    )


def download_successful_xlsx() -> tuple[bytes, str, str]:
    """Build the Excel file, then clear the list from the server."""
    body, content_type, filename = build_successful_xlsx()
    clear_successful_rows()
    return body, content_type, filename


def public_config(state: ModeState = A_STATE) -> dict[str, Any]:
    """API hash is never returned — only whether it is set."""
    active = active_account()
    return {
        "api_id": (active or {}).get("api_id", config.get("api_id")),
        "api_hash_set": bool((active or {}).get("api_hash") or config.get("api_hash")),
        "phone": (active or {}).get("phone", config.get("phone", "")),
        "phone_masked": mask_phone((active or {}).get("phone", config.get("phone", ""))),
        "bot": state.settings.get("bot", ""),
        "steps": state.settings.get("steps", []),
        "mode": state.name,
        "has_header": False,
    }


def dataset_summary(state: ModeState = A_STATE) -> dict[str, Any]:
    rows = state.dataset.get("rows", [])
    has_header = False
    header = rows[0] if has_header and rows else []
    data_rows = rows[1:] if has_header else rows
    width = max((len(r) for r in rows), default=0)
    return {
        "filename": state.dataset.get("filename"),
        "uploaded_at": state.dataset.get("uploaded_at"),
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


def data_rows_for(has_header: bool = False,
                  state: ModeState = A_STATE) -> list[list[Any]]:
    # Data always starts from the first row (no header row).
    return state.dataset.get("rows", [])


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


def fixed_workflow_steps(steps: list[dict[str, Any]],
                         state: ModeState = A_STATE) -> list[dict[str, Any]]:
    """Fixed workflows (Muhammad, 2026-12-18).

    A-column website: button names, then ONLY column A — B/C/D are
    never submitted there. Details website: button names, then
    columns A, B, C, D one by one. Drops any other Excel step an
    old cached page might still send."""
    allowed = {0} if state.name == "a" else {0, 1, 2, 3}
    kept: list[dict[str, Any]] = []
    seen_columns: set[int] = set()
    for step in steps:
        if step.get("type") == "button":
            kept.append(step)
        elif step.get("type") == "excel" \
                and step.get("column") in allowed \
                and step.get("column") not in seen_columns:
            kept.append(step)
            seen_columns.add(step["column"])
    return kept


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


def public_account(account: dict[str, Any],
                   state: ModeState | None = None) -> dict[str, Any]:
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
        "selected": (account.get("id") in selected_account_ids(state)
                     if state is not None else None),
    }


def public_accounts(state: ModeState | None = None) -> list[dict[str, Any]]:
    return [public_account(a, state) for a in account_list()]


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
    """Disconnect the current (active/pending) client only; other
    accounts' cached clients stay connected for the rotation."""
    global client, client_account_id
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass
        if client_account_id and clients.get(client_account_id) is client:
            clients.pop(client_account_id, None)
    client = None
    client_account_id = None


async def connect_client(account_id: str, session_path: Path,
                         api_id: Any, api_hash: str) -> TelegramClient:
    """Connect (or reuse) the Telethon client for one account.
    Clients are cached per account so every logged-in account can stay
    connected at once during a run, and no session file is ever
    opened by two clients at the same time."""
    global client, client_account_id
    tg = clients.get(account_id)
    if tg is None:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        tg = TelegramClient(str(session_path), int(api_id), str(api_hash))
        clients[account_id] = tg
    if not tg.is_connected():
        await tg.connect()
    client = tg
    client_account_id = account_id
    return tg


async def get_client_for_account(account: dict[str, Any]) -> TelegramClient:
    """Client for a specific logged-in account (run rotation)."""
    return await connect_client(account["id"], session_path_for(account),
                                account["api_id"], account["api_hash"])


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


def rotation_accounts() -> list[dict[str, Any]]:
    """ALL logged-in accounts, in Switch-list order (storage cap 10)."""
    return [a for a in account_list()
            if a.get("api_id") and a.get("api_hash")
            and not a.get("needs_login")]


# --------------------------------------------------------------------------- #
# Per-website ID selection (Muhammad, 2026-12-22): same server and same
# logins, but each website ticks which IDs work there. Stored in that
# site's settings file, so it survives refresh/restart/cleanup.
# Defaults keep the old behaviour until he changes anything:
#   A-column site: ALL accounts (dynamic — a newly added ID joins).
#   Details site: only the currently active account (dynamic until he
#   ticks/unticks something, then his fixed selection).
# "Select all" on the A site restores the dynamic all-IDs default;
# on the details site it ticks every current ID (fixed selection).
# --------------------------------------------------------------------------- #
def selection_mode(state: ModeState) -> str:
    mode = state.settings.get("selection_mode")
    return mode if mode in ("all", "custom") else "default"


def selected_account_ids(state: ModeState) -> list[str]:
    """IDs ticked on this website, in Switch-list order."""
    existing = [a["id"] for a in account_list() if a.get("id")]
    mode = selection_mode(state)
    if mode == "all" or (mode == "default" and state.name == "a"):
        return existing
    if mode == "default":  # details: active account only, as before
        active = accounts_store.get("active_id")
        return [active] if active in existing else []
    wanted = state.settings.get("selected_account_ids") or []
    return [i for i in existing if i in wanted]


def selected_accounts(state: ModeState) -> list[dict[str, Any]]:
    ids = set(selected_account_ids(state))
    return [a for a in account_list() if a.get("id") in ids]


def selection_info(state: ModeState) -> dict[str, Any]:
    ids = selected_account_ids(state)
    return {"mode": selection_mode(state), "selected_ids": ids,
            "count": len(ids)}


def account_label(account: dict[str, Any]) -> str:
    return (account.get("name")
            or (("@" + account["username"]) if account.get("username") else "")
            or account.get("phone_masked") or account.get("id") or "account")


def save_selection(payload: dict[str, Any],
                   state: ModeState = A_STATE) -> dict[str, Any]:
    """Tick/untick IDs for THIS website. Blocked while this site is
    running; while paused it applies on Resume (rows of deselected
    IDs are handed to the remaining selected IDs)."""
    if state.run_state["running"]:
        raise ApiError(status_code=400,
                       detail="A run is active on this website — stop it "
                              "first, then change the ID selection.")
    if payload_bool(payload, "select_all", False):
        if state.name == "a":
            state.settings["selection_mode"] = "all"
            state.settings.pop("selected_account_ids", None)
        else:
            state.settings["selection_mode"] = "custom"
            state.settings["selected_account_ids"] = [
                a["id"] for a in account_list() if a.get("id")]
    else:
        raw = payload.get("account_ids")
        if not isinstance(raw, list):
            raise ApiError(400, "Invalid ID selection.")
        wanted = {str(i) for i in raw}
        state.settings["selection_mode"] = "custom"
        state.settings["selected_account_ids"] = [
            a["id"] for a in account_list() if a.get("id") in wanted]
    state.save_settings()
    info = selection_info(state)
    add_log(f"ID selection saved for this website: "
            f"{info['count']} ID(s) selected.", state=state)
    return {"ok": True, "selection": info,
            "message": f"{info['count']} ID(s) selected for this website."}


def busy_account_ids(state: ModeState) -> list[str]:
    """IDs another website is using (running) or will use on Resume
    (paused) — those cannot also work here at the same time."""
    other = other_state(state)
    if other.run_state["running"]:
        ids = other.run_state.get("account_ids") or \
            [a.get("id") for a in other.run_state.get("accounts", [])]
        return [i for i in ids if i]
    if other.resume_state:
        return selected_account_ids(other)
    return []


def status(state: ModeState = A_STATE) -> dict[str, Any]:
    active = active_account()
    other = other_state(state)
    return {
        "ok": True,
        "time": now_text(),
        "mode": state.name,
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
            "accounts": public_accounts(state),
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
        "bot": state.settings.get("bot", ""),
        "dataset": dataset_summary(state),
        "run": state.run_state,
        "work_finished": work_finished(state),
        "approved_count": len(state.approved),
        "approved_last": state.approved[-1].get("username", "") if state.approved else "",
        # Details site shows the approved usernames list (usernames
        # only) under the live log, including late approvals.
        "approved_usernames": (
            [e.get("username", "") for e in state.approved]
            if state.name == "details" else []),
        # Details site rejected list: column A usernames only.
        "rejected_count": len(state.rejected) if state.name == "details" else 0,
        "rejected_usernames": (
            [e.get("username", "") for e in state.rejected]
            if state.name == "details" else []),
        "rejected_final": bool(state.rejected_final)
            if state.name == "details" else False,
        "successful_count": len(state.successful_rows) if state.name == "a" else 0,
        "successful_last": (state.successful_rows[-1].get("a_value", "")
                            if state.name == "a" and state.successful_rows else ""),
        "selection": selection_info(state),
        # Both websites may run at once only with different IDs.
        "other_run": {
            "mode": other.name, "label": other.label,
            "running": other.run_state["running"],
            "can_resume": bool(other.resume_state),
            "account_ids": busy_account_ids(state),
            "selected_ids": selected_account_ids(other),
        },
    }


def get_config(state: ModeState = A_STATE) -> dict[str, Any]:
    return public_config(state)


def save_config_endpoint(payload: dict[str, Any],
                         state: ModeState = A_STATE) -> dict[str, Any]:
    # API credentials are shared (same Telegram logins on both sites);
    # bot/button settings are saved per website.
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
    if api_id is not None or api_hash or phone:
        save_config()
    state.settings["bot"] = payload_str(payload, "bot").strip()
    state.settings["steps"] = fixed_workflow_steps(
        normalize_steps(payload.get("steps")), state)
    state.settings["has_header"] = False
    state.save_settings()
    errors, warnings = validate_workflow(
        state.settings["bot"], state.settings["steps"])
    return {"ok": True, "config": public_config(state),
            "errors": errors, "warnings": warnings}


def validate_endpoint(payload: dict[str, Any],
                      state: ModeState = A_STATE) -> dict[str, Any]:
    steps = fixed_workflow_steps(normalize_steps(payload.get("steps")), state)
    errors, warnings = validate_workflow(payload_str(payload, "bot"), steps)
    rows = data_rows_for(False, state)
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
    if any_run_active():
        raise ApiError(status_code=400,
                       detail="A run is active — stop it first, then switch accounts.")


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


def upload(name: str, raw: bytes, has_header: bool = False,
           state: ModeState = A_STATE) -> dict[str, Any]:
    has_header = False  # data always starts from the first row
    if state.run_state["running"]:
        raise ApiError(status_code=400,
                       detail="A run is active — stop it first, then upload a file.")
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
    # In-place update keeps the legacy module alias for the A site.
    state.dataset.clear()
    state.dataset.update({
        "filename": name, "uploaded_at": now_text(),
        "has_header": has_header, "rows": rows,
    })
    write_json(state.dataset_file, state.dataset, private=True)
    if state.name == "a":
        clear_successful_rows()  # new file = new work
        state.pending_cancel_rows.clear()
        state.invalid_cancel_keys.clear()
    if state.name == "details":
        clear_rejected(state)  # new file = new work
    clear_work_finished_flag(state)  # new file = new work; refresh keeps it
    state.settings["has_header"] = has_header
    state.save_settings()
    clear_resume(state)  # a new file resets this site's pause position
    if not state.run_state["running"]:
        state.run_state.update({"sent": 0, "finished_at": None, "error": "",
                                "total_rows": len(rows)})
    summary = dataset_summary(state)
    add_log(f"File uploaded: {name} — {summary['total_rows']} data rows.",
            state=state)
    return {"ok": True, "dataset": summary}


def get_dataset(state: ModeState = A_STATE) -> dict[str, Any]:
    return {"ok": True, "dataset": dataset_summary(state)}


def delete_dataset(state: ModeState = A_STATE) -> dict[str, Any]:
    """Remove this website's saved Excel/CSV dataset from the backend
    so storage does not fill up. The other website's file stays."""
    if state.run_state["running"]:
        raise ApiError(status_code=400,
                       detail="A run is active — stop it first, then delete the file.")
    state.dataset.clear()
    try:
        state.dataset_file.unlink(missing_ok=True)
    except OSError:
        write_json(state.dataset_file, {}, private=True)
    if state.name == "a":
        clear_successful_rows()
        state.pending_cancel_rows.clear()
        state.invalid_cancel_keys.clear()
    clear_resume(state)
    if state.name == "details":
        clear_rejected(state)
    state.run_state.update({"sent": 0, "total_rows": 0, "total_messages": 0,
                            "current_row": None, "current_step": None,
                            "current_step_label": "", "finished_at": None,
                            "error": ""})
    add_log("Excel file deleted from backend.", state=state)
    return {"ok": True, "message": "Excel file deleted from backend.",
            "dataset": dataset_summary(state)}


# --------------------------------------------------------------------------- #
# Work-data cleanup on refresh after work finishes (Muhammad, 2026-12-17)
# --------------------------------------------------------------------------- #
# When a run finishes all rows, NOTHING is deleted yet — the Excel file,
# approved usernames and log stay visible/downloadable. Only when he
# refreshes the page after work has finished does everything work-related
# get deleted: Excel dataset, approved list, internal results, resume
# position and the live log/run state. Telegram logins (all accounts)
# and his entered texts (button names, bot username, wait — config) stay.
# Refresh during a run or while stopped/paused mid-work deletes nothing.
def work_finished(state: ModeState = A_STATE) -> bool:
    return state.finished_file.exists()


def mark_work_finished(state: ModeState = A_STATE) -> None:
    write_json(state.finished_file, {"finished_at": now_text()}, private=True)


def clear_work_finished_flag(state: ModeState = A_STATE) -> None:
    try:
        state.finished_file.unlink(missing_ok=True)
    except OSError:
        pass


def cleanup_work_data(state: ModeState = A_STATE) -> dict[str, Any]:
    """Refresh-after-finish cleanup for THIS website only. Backend-
    enforced: only its own finished run arms it; active/stopped work
    (here or on the other website) is never touched."""
    if state.run_state["running"]:
        raise ApiError(status_code=400,
                       detail="A run is active — work data kept.")
    if state.resume_state:
        raise ApiError(status_code=400,
                       detail="Work is paused — work data kept so Resume still works.")
    if not work_finished(state):
        return {"ok": True, "cleaned": False,
                "message": "Nothing to clean — work has not finished."}
    state.dataset.clear()
    try:
        state.dataset_file.unlink(missing_ok=True)
    except OSError:
        pass
    clear_resume(state)
    state.approved.clear()
    clear_rejected(state)
    state.successful_rows.clear()
    state.pending_cancel_rows.clear()
    state.invalid_cancel_keys.clear()
    state.results.clear()
    _remove_legacy_work_files()
    clear_work_finished_flag(state)
    state.logs.clear()
    state.run_state.update({
        "running": False, "started_at": None, "finished_at": None,
        "current_row": None, "total_rows": 0, "current_step": None,
        "current_step_label": "", "total_messages": 0, "sent": 0,
        "last_sent": "", "last_reply": "", "last_reply_time": "",
        "paused": False, "wait_remaining": 0, "wait_total": 0,
        "wait_message": "", "error": "", "user_paused": False,
        "stop_requested": False, "approval_wait": False,
        "approval_wait_elapsed": 0, "approval_wait_target": "",
        "accounts": [], "account_ids": [], "rotation_note": "",
    })
    sync_resume_status(state)
    add_log("Work data deleted after refresh. Login and button texts kept.",
            state=state)
    return {"ok": True, "cleaned": True,
            "message": "Work data deleted. Login and button texts kept.",
            "dataset": dataset_summary(state)}


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
async def interruptible_sleep(seconds: float,
                              state: ModeState = A_STATE) -> None:
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if state.stop_requested:
            return
        await asyncio.sleep(min(0.5, end - time.monotonic()))


async def run_workflow(bot: str, steps: list[dict[str, Any]], has_header: bool,
                       reply_wait: float, resume: dict[str, Any] | None = None,
                       account_ids: list[str] | None = None,
                       state: ModeState = A_STATE) -> None:
    """All-account rotation run (Muhammad, 2026-12-18).

    Every logged-in account works at the same time, each on its
    own row: Button 1, Button 2, Button 3, column A only. When the
    bot tells one account to wait, that account pauses with its own
    countdown and resends the same step afterwards, while the other
    accounts keep working — nobody's wait blocks the others. Rows are
    handed out dynamically to whichever account is free, so no row is
    processed twice or lost. Stop pauses every account at its exact
    row/step (persisted); Resume continues each one from there.
    Success ("Now enter the acc password" after A) saves the full
    row once and sends "❌ Cancel" once, from the same account.
    Invalid ("This login is already used" after A) saves nothing but
    still sends "❌ Cancel" once, then the next row starts."""
    # Per-website state aliases: the A site behaves exactly as before;
    # the details site runs the same engine on its own isolated state
    # with its selected IDs and A/B/C/D steps, no Cancel/success/
    # smart-recovery outcome logic.
    run_state = state.run_state
    resume_state = state.resume_state
    pending_cancel_rows = state.pending_cancel_rows
    successful_rows = state.successful_rows
    invalid_cancel_keys = state.invalid_cancel_keys
    run_contexts = state.run_contexts
    results = state.results
    is_details = state.name == "details"

    def log(message: str, level: str = "info") -> None:
        add_log(message, level, state=state)

    rows = data_rows_for(has_header, state)
    resuming = bool(resume)

    # --- which accounts work -------------------------------------------------
    if account_ids is not None:
        wanted_ids = account_ids
    elif resume and resume.get("account_ids"):
        wanted_ids = resume["account_ids"]
    else:
        wanted_ids = selected_account_ids(state)
    accounts = [a for a in (find_account(i) for i in wanted_ids)
                if a and a.get("api_id") and a.get("api_hash")
                and not a.get("needs_login")]
    if not accounts:
        run_state.update({"running": False, "error": "Not logged in to Telegram. Login first."})
        log("Run problem: no logged-in Telegram account.", "error")
        return

    # --- shared assignment / resume state ------------------------------------
    shared: dict[str, Any] = {
        "next_row": 0,
        "reassign_rows": [],
        "account_ids": [a["id"] for a in accounts],
        # Smart-recovery budget per row (row index -> /start count),
        # persisted so Stop/Resume never resets it.
        "recovery_attempts": {},
    }
    worker_positions: dict[str, dict[str, Any] | None] = {a["id"]: None for a in accounts}
    sent_start = 0
    if resume:
        sent_start = int(resume.get("sent", 0) or 0)
        if resume.get("version") == 2:
            shared["next_row"] = int(resume.get("next_row", 0) or 0)
            shared["reassign_rows"] = [int(r) for r in resume.get("reassign_rows", [])
                                       if isinstance(r, int) and 0 <= r < len(rows)]
            for key, value in (resume.get("recovery_attempts") or {}).items():
                try:
                    row_idx = int(key)
                    attempts = int(value)
                except (TypeError, ValueError):
                    continue
                if 0 <= row_idx < len(rows) and attempts > 0:
                    shared["recovery_attempts"][row_idx] = attempts
            for aid, pos in (resume.get("workers") or {}).items():
                if not isinstance(pos, dict):
                    continue
                row_idx = int(pos.get("row", -1))
                if not (0 <= row_idx < len(rows)):
                    continue
                if aid in worker_positions:
                    worker_positions[aid] = dict(pos)
                elif is_details and len(accounts) == 1 \
                        and worker_positions[accounts[0]["id"]] is None:
                    # Active account was switched while paused: the
                    # single details worker takes over the exact spot.
                    worker_positions[accounts[0]["id"]] = dict(pos)
                elif row_idx not in shared["reassign_rows"]:
                    # That account is gone — hand its row to another.
                    shared["reassign_rows"].append(row_idx)
            for entry in resume.get("pending_cancels", []):
                if isinstance(entry, dict) and not any(
                        c.get("row") == entry.get("row") for c in pending_cancel_rows):
                    pending_cancel_rows.append({
                        "row": entry.get("row"), "sent": bool(entry.get("sent")),
                        "account_id": entry.get("account_id"),
                        "reason": entry.get("reason", "successful"),
                    })
                    if entry.get("reason") == "invalid":
                        invalid_cancel_keys.add(
                            f"{dataset_key(state)}|row:{entry.get('row')}")
        else:
            # Legacy single-account pause position -> first account.
            row_idx = int(resume.get("row", 0) or 0)
            step_idx = int(resume.get("step", 0) or 0)
            if resume.get("phase") == "final" and rows:
                worker_positions[accounts[0]["id"]] = {
                    "row": len(rows) - 1, "step": len(steps) - 1,
                    "phase": "final", "recorded": True,
                    "last_message": resume.get("last_message", ""),
                    "last_label": resume.get("last_label", ""),
                    "final_resend": bool(resume.get("final_resend")),
                }
                shared["next_row"] = len(rows)
            elif 0 <= row_idx < len(rows) and step_idx < len(steps):
                worker_positions[accounts[0]["id"]] = {
                    "row": row_idx, "step": step_idx, "phase": "steps",
                    "recorded": bool(resume.get("recorded")),
                    "last_message": resume.get("last_message", ""),
                    "last_label": resume.get("last_label", ""),
                    "final_resend": False,
                }
                shared["next_row"] = row_idx + 1
            elif 0 <= row_idx < len(rows):
                # Old 7-step position past column A: row already done.
                shared["next_row"] = row_idx + 1
            else:
                shared["next_row"] = len(rows)

    rotation_note = ""
    if len(accounts) == 1:
        rotation_note = (
            f"1 ID selected on this website: {account_label(accounts[0])}. "
            "Tick more IDs above to run them in rotation."
        )

    views: dict[str, dict[str, Any]] = {}
    for account in accounts:
        views[account["id"]] = {
            "id": account["id"],
            "name": account.get("name", ""),
            "username": account.get("username", ""),
            "phone_masked": account.get("phone_masked") or mask_phone(account.get("phone", "")),
            "row": None, "step_label": "", "state": "starting",
            "wait_remaining": 0, "last_sent": "", "last_reply": "",
        }
    run_state.update({
        "running": True,
        "started_at": now_text(),
        "finished_at": None,
        "current_row": None,
        "total_rows": len(rows),
        "current_step": None,
        "current_step_label": "",
        "total_messages": len(rows) * len(steps),
        "sent": sent_start,
        "paused": False,
        "wait_remaining": 0,
        "wait_total": 0,
        "wait_message": "",
        "error": "",
        "user_paused": False,
        "state.stop_requested": False,
        "accounts": list(views.values()),
        "account_ids": [a["id"] for a in accounts],
        "rotation_note": rotation_note,
    })
    if not resuming:
        run_state["last_sent"] = ""
        run_state["last_reply"] = ""
        run_state["last_reply_time"] = ""
    sync_resume_status(state)
    if rotation_note:
        log(rotation_note, "warning")
    log(
        f"{'Resumed' if resuming else 'Started'}: bot {bot}, {len(rows)} rows, "
        f"{len(steps)} messages per row, {len(accounts)} account(s) in rotation."
    )

    def persist() -> None:
        """Save the exact per-account positions (crash/Stop safe)."""
        resume_state.clear()
        resume_state.update({
            "version": 2,
            "dataset_key": dataset_key(state),
            "sent": run_state.get("sent", 0),
            "next_row": shared["next_row"],
            "reassign_rows": list(shared["reassign_rows"]),
            "recovery_attempts": {
                str(k): v for k, v in shared["recovery_attempts"].items()},
            "account_ids": list(shared["account_ids"]),
            "workers": {aid: pos for aid, pos in worker_positions.items() if pos},
            "pending_cancels": [
                {"row": c.get("row"), "sent": bool(c.get("sent")),
                 "account_id": c.get("account_id"),
                 "reason": c.get("reason", "successful")}
                for c in pending_cancel_rows
            ],
        })
        save_resume(state)

    def sync_global_view() -> None:
        waiting = [v for v in views.values() if v["state"] == "waiting"]
        run_state["paused"] = bool(views) and len(waiting) == len(views)
        run_state["wait_remaining"] = (
            min(v["wait_remaining"] for v in waiting) if waiting else 0)
        run_state["accounts"] = list(views.values())
        run_state["account_ids"] = [a["id"] for a in accounts]

    def step_label_for(step_index: int, step: dict[str, Any]) -> str:
        if step["type"] == "button":
            return f"Button {step_index}"
        return f"{col_letter(int(step.get('column', 0)))} column"

    class Worker:
        def __init__(self, account: dict[str, Any]) -> None:
            self.account = account
            self.id = account["id"]
            self.label = account.get("name") or account.get("username") or \
                account.get("phone_masked") or self.id
            self.tg: Any = None
            self.entity: Any = None
            self.handler: Any = None
            self.context: dict[str, Any] = {
                "row": None, "step": None, "a_submitted_row": None}
            run_contexts[self.id] = self.context
            self.pending_waits: deque[tuple[float, float, str]] = deque()
            self.pending_skips: deque[tuple[float, str, Any]] = deque()
            # Abnormal replies awaiting smart recovery:
            # (timestamp, text, row number, reason)
            self.pending_abnormal: deque[tuple[float, str, Any, str]] = deque()
            # Known non-outcome replies (report approved) after A.
            self.pending_known: deque[tuple[float, str, Any]] = deque()
            self.last_abnormal_reason = ""
            # After a /start recovery, late "already used" replies
            # from the aborted attempt must not skip the restarted
            # row before A is pasted again.
            self.ignore_skip_row: int | None = None
            self.view = views[self.id]
            pos = worker_positions.get(self.id)
            if pos and pos.get("phase") == "final":
                # Last row's A was already submitted before the pause.
                self.context["a_submitted_row"] = int(pos["row"]) + 1
                self.context["row"] = int(pos["row"]) + 1

        # -- reply handling --------------------------------------------------
        async def on_reply(self, event: Any) -> None:
            text = (event.raw_text or "").strip() or "(message/file without text)"
            entry = {
                "time": now_text(),
                "date": datetime.now().astimezone().strftime("%Y-%m-%d"),
                "row": self.context.get("row"),
                "step": self.context.get("step"),
                "type": "reply", "sent": "", "reply": text,
                "account_id": self.id,
            }
            results.append(entry)
            self.view["last_reply"] = text
            run_state["last_reply"] = text
            run_state["last_reply_time"] = entry["time"]
            log(f"[{self.label}] Bot reply: {text[:300]}")
            _msg = getattr(event, "message", None)
            record_approved(
                text, row=self.context.get("row"),
                message_id=getattr(_msg, "id", None) or getattr(event, "id", None),
                state=state, account_id=self.id)
            if not is_details:
                if record_successful_row(text, account_id=self.id):
                    persist()  # Cancel owed survives a crash/restart
                if queue_invalid_cancel(text, account_id=self.id):
                    persist()  # invalid-row Cancel owed survives restart
            row_number = self.context.get("row")
            after_a = isinstance(row_number, int) and \
                self.context.get("a_submitted_row") == row_number
            if is_skip_row_reply(text):
                # Late invalid from an aborted attempt (after /start
                # recovery, before A is pasted again) must not skip
                # the restarted row.
                if not (self.ignore_skip_row == row_number and not after_a):
                    self.pending_skips.append(
                        (time.monotonic(), text, row_number))
            else:
                wait_seconds = parse_wait_seconds(text)
                if wait_seconds is not None:
                    self.pending_waits.append((time.monotonic(), wait_seconds, text))
            if parse_approved_reply(text):
                self.pending_known.append((time.monotonic(), text, row_number))
            # Smart recovery: queue abnormal replies for this row.
            # A row already decided (successful / invalid Cancel owed)
            # never recovers — its Cancel flow owns it now.
            reason = None if is_details else abnormal_reply_reason(text, after_a)
            if reason and isinstance(row_number, int) \
                    and not self.success_recorded(row_number) \
                    and not any(c.get("row") == row_number
                                for c in pending_cancel_rows):
                if not any(item[2] == row_number and item[1] == text
                           for item in self.pending_abnormal):
                    self.pending_abnormal.append(
                        (time.monotonic(), text, row_number, reason))

        def consume_pending_wait(self) -> tuple[float, str] | None:
            if not self.pending_waits:
                return None
            _ts, seconds, text = self.pending_waits.popleft()
            self.pending_waits.clear()
            return seconds, text

        def consume_pending_skip(self, current_row: int | None = None) -> str | None:
            while self.pending_skips:
                _ts, text, row_at_arrival = self.pending_skips.popleft()
                if (current_row is not None and isinstance(row_at_arrival, int)
                        and row_at_arrival < current_row):
                    continue
                self.pending_skips.clear()
                self.pending_waits.clear()
                return text
            return None

        def consume_pending_abnormal(self, row_index: int) -> tuple[str, str] | None:
            """First abnormal reply for this row; duplicates/stale
            entries for the row are dropped so one abnormal episode
            triggers exactly one recovery."""
            found: tuple[str, str] | None = None
            keep: deque[tuple[float, str, Any, str]] = deque()
            for item in self.pending_abnormal:
                if item[2] == row_index:
                    if found is None:
                        found = (item[1], item[3])
                    continue
                if isinstance(item[2], int) and item[2] < row_index:
                    continue  # stale, from a finished row
                keep.append(item)
            self.pending_abnormal = keep
            return found

        def clear_row_queues(self, row_index: int) -> None:
            self.pending_waits.clear()
            self.pending_skips = deque(
                item for item in self.pending_skips if item[2] != row_index)
            self.pending_abnormal = deque(
                item for item in self.pending_abnormal if item[2] != row_index)
            self.pending_known = deque(
                item for item in self.pending_known if item[2] != row_index)

        async def pause_countdown(self, seconds: float, message: str) -> None:
            """This account waits; the others keep working."""
            total = max(1, int(seconds + 0.999))
            self.view.update({"state": "waiting", "wait_remaining": total})
            run_state["wait_total"] = total
            run_state["wait_message"] = message
            sync_global_view()
            log(
                f"[{self.label}] ⏳ Bot asked to wait — paused for {total} "
                "seconds, then it resumes from where it stopped. "
                "Other accounts keep working.", "warning")
            end = time.monotonic() + max(0.0, seconds)
            while not state.stop_requested and not self.pending_skips:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                self.view["wait_remaining"] = max(0, int(remaining + 0.999))
                sync_global_view()
                await asyncio.sleep(min(0.25, remaining))
            self.view.update({"state": "working", "wait_remaining": 0})
            sync_global_view()
            if not state.stop_requested and not self.pending_skips:
                log(f"[{self.label}] Wait over — resuming from where it stopped.")

        async def send_with_floodwait(self, message: str,
                                      row_index: int | None = None,
                                      ignore_skip: bool = False) -> str:
            attempts = 0
            while not state.stop_requested:
                if not ignore_skip and \
                        self.consume_pending_skip(row_index) is not None:
                    return "skip_row"
                try:
                    await self.tg.send_message(self.entity, message)
                    return "sent"
                except FloodWaitError as exc:
                    attempts += 1
                    if attempts > WAIT_MAX_RETRIES:
                        log(f"[{self.label}] Telegram asked to wait too "
                                "many times — message skipped.", "warning")
                        return "skipped"
                    await self.pause_countdown(
                        exc.seconds + 1,
                        f"Telegram asked to wait: {exc.seconds} seconds")
            return "stopped"

        def success_recorded(self, row_index: int) -> bool:
            return any(e.get("row") == row_index for e in successful_rows)

        async def wait_window(self, seconds: float,
                              success_row: int | None = None) -> bool:
            end = time.monotonic() + max(0.0, seconds)
            while not state.stop_requested:
                if self.pending_waits or self.pending_skips \
                        or self.pending_abnormal:
                    return True
                if success_row is not None and self.success_recorded(success_row):
                    return True
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.1, remaining))
            return bool(self.pending_waits or self.pending_skips
                        or self.pending_abnormal
                        or (success_row is not None
                            and self.success_recorded(success_row)))

        def set_position(self, row_idx: int, step_idx: int, recorded: bool,
                         phase: str = "steps", final_resend: bool = False,
                         last_message: str = "", last_label: str = "",
                         recovery_pending: bool = False,
                         recovery_reason: str = "",
                         recovery_start_sent: bool = False) -> None:
            worker_positions[self.id] = {
                "row": row_idx, "step": step_idx, "phase": phase,
                "recorded": recorded, "last_message": last_message,
                "last_label": last_label, "final_resend": final_resend,
                "recovery_pending": recovery_pending,
                "recovery_reason": recovery_reason,
                "recovery_start_sent": recovery_start_sent,
            }
            persist()

        async def send_pending_cancels(self, up_to_row: int | None = None,
                                       wait_seconds: float = 2.0) -> bool:
            """Send "❌ Cancel" once per successful row of THIS account.
            Wait/FloodWait pause+resend like any step; Stop keeps it
            pending so Resume sends it — never twice."""
            while True:
                entry = next(
                    (c for c in pending_cancel_rows
                     if c.get("account_id") in (self.id, None)
                     and (up_to_row is None or int(c.get("row", 0)) <= up_to_row)),
                    None)
                if entry is None:
                    return True
                entry["account_id"] = self.id
                cancel_row = int(entry.get("row", 0))
                attempts = 0
                while True:
                    if state.stop_requested:
                        persist()
                        return False
                    pending = self.consume_pending_wait()
                    if pending is not None and entry.get("sent"):
                        seconds, text = pending
                        attempts += 1
                        if attempts > WAIT_MAX_RETRIES:
                            log(f"[{self.label}] Bot asked to wait too "
                                    "many times — Cancel skipped.", "warning")
                            pending_cancel_rows.remove(entry)
                            persist()
                            break
                        await self.pause_countdown(seconds + 1, text)
                        if state.stop_requested:
                            persist()
                            return False
                        entry["sent"] = False
                    # A duplicate/late "already used" must not abort
                    # the Cancel owed for this row.
                    while self.pending_skips and isinstance(
                            self.pending_skips[0][2], int) and \
                            self.pending_skips[0][2] <= cancel_row:
                        self.pending_skips.popleft()
                    outcome = await self.send_with_floodwait(
                        "❌ Cancel", cancel_row, ignore_skip=True)
                    if outcome in ("skip_row", "skipped"):
                        pending_cancel_rows.remove(entry)
                        persist()
                        break
                    if outcome == "stopped":
                        persist()
                        return False
                    entry["sent"] = True
                    persist()
                    self.view["last_sent"] = "❌ Cancel"
                    run_state["last_sent"] = "❌ Cancel"
                    reason = entry.get("reason", "successful")
                    log(f"[{self.label}] Row {cancel_row} {reason} — sent: ❌ Cancel")
                    window = max(float(wait_seconds), REPLY_CHECK_MIN_SECONDS)
                    if await self.wait_window(window):
                        while self.pending_skips and isinstance(self.pending_skips[0][2], int) \
                                and self.pending_skips[0][2] <= cancel_row:
                            self.pending_skips.popleft()
                        if self.pending_waits:
                            if state.stop_requested:
                                persist()
                                return False
                            continue
                    pending_cancel_rows.remove(entry)
                    persist()
                    break

        async def attempt_step(self, row_index: int, step_index: int,
                               step: dict[str, Any], step_label: str,
                               message: str, recorded: bool,
                               last_message: str, last_label: str) -> tuple[str, str, str]:
            """One step incl. bot-wait pause+resend for this account.
            Returns (outcome, last_message, last_label)."""
            attempts = 0
            is_column_a = step["type"] == "excel" and int(step.get("column", 0)) == 0
            # Password-prompt success / no-reply recovery after column
            # A belong to the A-column website only. On the details
            # website bot prompts between A/B/C/D are normal.
            a_outcome = is_column_a and not is_details
            while not state.stop_requested:
                if self.consume_pending_skip(row_index) is not None:
                    return "skip_row", last_message, last_label
                abnormal = self.consume_pending_abnormal(row_index)
                if abnormal is not None:
                    self.last_abnormal_reason = \
                        f"{abnormal[1]}: {abnormal[0][:200]}"
                    return "abnormal", last_message, last_label
                pending = self.consume_pending_wait()
                if pending is not None:
                    seconds, text = pending
                    attempts += 1
                    if attempts > WAIT_MAX_RETRIES:
                        log(f"[{self.label}] Row {row_index}, {step_label}: "
                                "bot asked to wait too many times — step skipped.",
                                "warning")
                        return "skipped", last_message, last_label
                    await self.pause_countdown(seconds + 1, text)
                    if state.stop_requested:
                        self.set_position(row_index - 1, step_index - 1, recorded,
                                          last_message=last_message,
                                          last_label=last_label)
                        return "stop_resend", last_message, last_label
                outcome = await self.send_with_floodwait(message, row_index)
                if outcome == "skip_row":
                    return "skip_row", last_message, last_label
                if outcome == "stopped":
                    self.set_position(row_index - 1, step_index - 1, recorded,
                                      last_message=last_message,
                                      last_label=last_label)
                    return "stop_resend", last_message, last_label
                if outcome == "skipped":
                    return "skipped", last_message, last_label
                self.view["last_sent"] = message
                run_state["last_sent"] = message
                last_message, last_label = message, step_label
                if is_column_a:
                    self.context["a_submitted_row"] = row_index
                    if self.ignore_skip_row == row_index:
                        self.ignore_skip_row = None
                if not recorded:
                    recorded = True
                    run_state["sent"] += 1
                    results.append({
                        "time": now_text(),
                        "date": datetime.now().astimezone().strftime("%Y-%m-%d"),
                        "row": row_index, "step": step_index,
                        "type": step["type"], "sent": message, "reply": "",
                        "account_id": self.id,
                    })
                    log(f"[{self.label}] Row {row_index}, step {step_index} "
                            f"sent: {message[:300]}")
                else:
                    log(f"[{self.label}] Row {row_index}, {step_label} "
                            f"resent: {message[:300]}")
                persist()
                window = max(float(step.get("wait", 0)), REPLY_CHECK_MIN_SECONDS)
                if a_outcome:
                    # Give the success prompt time to arrive before
                    # this account moves on (others keep working).
                    window = max(window, float(reply_wait))
                window_end = time.monotonic() + window
                if await self.wait_window(
                        window, success_row=row_index if a_outcome else None):
                    if a_outcome and self.success_recorded(row_index) \
                            and not self.pending_waits and not self.pending_skips:
                        self.consume_pending_abnormal(row_index)
                        return "done", last_message, last_label
                    if self.consume_pending_skip(row_index) is not None:
                        self.consume_pending_abnormal(row_index)
                        if not a_outcome:
                            await interruptible_sleep(
                                window_end - time.monotonic(), state)
                        # After A: invalid -> Cancel goes out right
                        # away (process_row), then the next row.
                        return "skip_row", last_message, last_label
                    abnormal = self.consume_pending_abnormal(row_index)
                    if abnormal is not None:
                        self.last_abnormal_reason = \
                            f"{abnormal[1]}: {abnormal[0][:200]}"
                        return "abnormal", last_message, last_label
                    if state.stop_requested:
                        self.set_position(row_index - 1, step_index - 1, True,
                                          last_message=last_message,
                                          last_label=last_label)
                        return "stop_resend", last_message, last_label
                    if self.pending_waits:
                        continue  # pause, then resend the same message
                    return "done", last_message, last_label
                if state.stop_requested:
                    return "stop_next", last_message, last_label
                if a_outcome and not self.success_recorded(row_index) \
                        and not any(item[2] == row_index
                                    for item in self.pending_known):
                    # No outcome reply after A within the reply-wait
                    # window: the flow is stuck/abnormal.
                    self.last_abnormal_reason = \
                        "no reply after column A was pasted"
                    return "abnormal", last_message, last_label
                return "done", last_message, last_label
            if self.consume_pending_skip(row_index) is not None:
                return "skip_row", last_message, last_label
            self.set_position(row_index - 1, step_index - 1, recorded,
                              last_message=last_message, last_label=last_label)
            return "stop_resend", last_message, last_label

        async def send_recovery_start(self, row_idx: int, reason: str,
                                      start_sent: bool = False) -> str:
            """Smart recovery: send "/start" once, let the bot reset,
            then the row restarts fresh from Button 1. Wait replies
            pause this account and /start is resent afterwards.
            Returns "done" | "stopped". Position is persisted at
            every stage so Stop/Resume never double-sends /start."""
            row_index = row_idx + 1
            self.context.update({"row": row_index, "step": 0})
            self.view.update({"row": row_index, "state": "working",
                              "step_label": "Smart recovery (/start)"})
            while True:
                self.set_position(
                    row_idx, 0, False, recovery_pending=True,
                    recovery_reason=reason, recovery_start_sent=start_sent)
                if state.stop_requested:
                    return "stopped"
                if not start_sent:
                    outcome = await self.send_with_floodwait(
                        RECOVERY_TEXT, row_index, ignore_skip=True)
                    if outcome == "stopped":
                        self.set_position(
                            row_idx, 0, False, recovery_pending=True,
                            recovery_reason=reason,
                            recovery_start_sent=False)
                        return "stopped"
                    start_sent = True
                    self.view["last_sent"] = RECOVERY_TEXT
                    run_state["last_sent"] = RECOVERY_TEXT
                    self.set_position(
                        row_idx, 0, False, recovery_pending=True,
                        recovery_reason=reason, recovery_start_sent=True)
                # Brief reset wait; menu/prompt replies are expected.
                await self.wait_window(REPLY_CHECK_MIN_SECONDS)
                if state.stop_requested:
                    # /start already sent — Resume restarts the row
                    # from Button 1 without sending /start again.
                    self.set_position(row_idx, 0, False)
                    return "stopped"
                pending = self.consume_pending_wait()
                if pending is not None:
                    seconds, text = pending
                    await self.pause_countdown(seconds + 1, text)
                    if state.stop_requested:
                        self.set_position(
                            row_idx, 0, False, recovery_pending=True,
                            recovery_reason=reason,
                            recovery_start_sent=False)
                        return "stopped"
                    start_sent = False  # bot rejected it; resend /start
                    continue
                break
            self.clear_row_queues(row_index)
            if self.context.get("a_submitted_row") == row_index:
                self.context["a_submitted_row"] = None
            self.ignore_skip_row = row_index
            self.set_position(row_idx, 0, False)
            return "done"

        async def handle_abnormal(self, row_idx: int, reason: str) -> str:
            """Decide recovery for an abnormal row. Returns
            "restart" | "skip_row" | "stopped". Max 2 recoveries
            per row; after that the row is skipped, never saved."""
            row_index = row_idx + 1
            attempts = int(shared["recovery_attempts"].get(row_idx, 0))
            if attempts >= RECOVERY_MAX_ATTEMPTS:
                log(
                    f"[{self.label}] Row {row_index}: still abnormal "
                    f"after {RECOVERY_MAX_ATTEMPTS} recoveries "
                    f"({reason}) — row skipped, not saved.", "warning")
                self.clear_row_queues(row_index)
                worker_positions[self.id] = None
                persist()
                return "skip_row"
            attempts += 1
            shared["recovery_attempts"][row_idx] = attempts
            log(
                f"[{self.label}] Row {row_index}: unexpected reply "
                f"({reason}) — sent {RECOVERY_TEXT} and restarting "
                f"row (attempt {attempts}/{RECOVERY_MAX_ATTEMPTS}).",
                "warning")
            persist()
            outcome = await self.send_recovery_start(row_idx, reason)
            return "restart" if outcome == "done" else "stopped"

        async def process_row(self, row_idx: int, start_step: int,
                              start_recorded: bool,
                              last_message: str, last_label: str,
                              recovery_pending: bool = False,
                              recovery_reason: str = "",
                              recovery_start_sent: bool = False) -> str:
            """Returns "done" | "skip_row" | "stopped"."""
            row = rows[row_idx]
            row_index = row_idx + 1
            self.view.update({"row": row_index, "state": "working"})
            run_state["current_row"] = row_index
            if recovery_pending:
                # Resume mid-recovery: finish the /start reset (or
                # skip it if already sent), then restart the row.
                if await self.send_recovery_start(
                        row_idx, recovery_reason,
                        start_sent=recovery_start_sent) == "stopped":
                    return "stopped"
                start_step = 0
                start_recorded = False
                last_message, last_label = "", ""
            if start_step == 0:
                log(f"[{self.label}] — Row {row_index} started —")
            for step_idx in range(start_step, len(steps)):
                step = steps[step_idx]
                step_index = step_idx + 1
                recorded = start_recorded if step_idx == start_step else False
                if state.stop_requested:
                    self.set_position(row_idx, step_idx, recorded,
                                      last_message=last_message,
                                      last_label=last_label)
                    return "stopped"
                self.context.update({"row": row_index, "step": step_index})
                step_label = step_label_for(step_index, step)
                self.view["step_label"] = step_label
                run_state["current_step"] = step_index
                run_state["current_step_label"] = step_label
                if step["type"] == "button":
                    message = str(step.get("text", "")).strip()
                else:
                    column = int(step.get("column", 0))
                    value = row[column] if column < len(row) else ""
                    message = str(step.get("template", "{value}")).replace(
                        "{value}", str(value))
                self.set_position(row_idx, step_idx, recorded,
                                  last_message=last_message, last_label=last_label)
                if not message.strip():
                    log(f"[{self.label}] Row {row_index}, step {step_index}: "
                            "nothing to send, skipped.", "warning")
                    continue
                outcome, last_message, last_label = await self.attempt_step(
                    row_index, step_index, step, step_label, message,
                    recorded, last_message, last_label)
                if outcome in ("done", "skipped", "skip_row", "stop_next"):
                    if not await self.send_pending_cancels(
                            up_to_row=row_index,
                            wait_seconds=float(step.get("wait", 0))):
                        if outcome == "stop_next" or state.stop_requested:
                            # Row itself is finished; Cancel stays
                            # pending for Resume.
                            if step_idx + 1 < len(steps):
                                self.set_position(row_idx, step_idx + 1, False,
                                                  last_message=last_message,
                                                  last_label=last_label)
                            else:
                                worker_positions[self.id] = None
                                persist()
                            return "stopped"
                if outcome == "abnormal":
                    decision = await self.handle_abnormal(
                        row_idx, self.last_abnormal_reason or "unexpected reply")
                    if decision == "restart":
                        return await self.process_row(
                            row_idx, 0, False, "", "")
                    return decision  # "skip_row" | "stopped"
                if outcome == "skip_row":
                    log(f"[{self.label}] Bot: login already used — "
                            f"skipping row {row_index}.", "warning")
                    if is_details:
                        record_rejected(
                            row[0] if row else "", row=row_index,
                            reason="already used", state=state)
                    worker_positions[self.id] = None
                    persist()
                    return "skip_row"
                if outcome == "stop_next":
                    if step_idx + 1 < len(steps):
                        self.set_position(row_idx, step_idx + 1, False,
                                          last_message=last_message,
                                          last_label=last_label)
                    else:
                        worker_positions[self.id] = None
                        persist()
                    return "stopped"
                if outcome == "stop_resend":
                    return "stopped"  # position already persisted
            worker_positions[self.id] = None
            persist()
            return "done"

        async def final_wait(self, pos: dict[str, Any]) -> str:
            """Resume entry: last row already submitted, wait for its
            reply (success / wait-resend), then Cancel if successful."""
            row_idx = int(pos["row"])
            row_index = row_idx + 1
            self.context.update({"row": row_index, "step": len(steps),
                                 "a_submitted_row": row_index})
            self.view.update({"row": row_index, "state": "working",
                              "step_label": "Final reply wait"})
            last_message = str(pos.get("last_message", ""))
            need_resend = bool(pos.get("final_resend") and last_message)
            retries = 0
            abnormal_reason = ""
            while reply_wait > 0 or need_resend:
                if state.stop_requested:
                    self.set_position(row_idx, len(steps) - 1, True,
                                      phase="final", final_resend=need_resend,
                                      last_message=last_message,
                                      last_label=str(pos.get("last_label", "")))
                    return "stopped"
                if need_resend:
                    outcome = await self.send_with_floodwait(last_message, row_index)
                    if outcome == "stopped":
                        self.set_position(row_idx, len(steps) - 1, True,
                                          phase="final", final_resend=True,
                                          last_message=last_message,
                                          last_label=str(pos.get("last_label", "")))
                        return "stopped"
                    need_resend = False
                    if outcome == "sent":
                        self.view["last_sent"] = last_message
                        log(f"[{self.label}] Last step resent: {last_message[:300]}")
                    if reply_wait <= 0:
                        break
                if not await self.wait_window(reply_wait, success_row=row_index):
                    if not self.success_recorded(row_index) and not any(
                            item[2] == row_index
                            for item in self.pending_known):
                        abnormal_reason = \
                            "no reply after column A was pasted"
                    break
                if self.success_recorded(row_index) and not self.pending_waits:
                    self.consume_pending_abnormal(row_index)
                    break
                if self.consume_pending_skip(row_index) is not None:
                    self.consume_pending_abnormal(row_index)
                    break
                abnormal = self.consume_pending_abnormal(row_index)
                if abnormal is not None:
                    abnormal_reason = f"{abnormal[1]}: {abnormal[0][:200]}"
                    break
                pending = self.consume_pending_wait()
                if pending is None or not last_message:
                    break
                retries += 1
                if retries > WAIT_MAX_RETRIES:
                    break
                seconds, text = pending
                await self.pause_countdown(seconds + 1, text)
                if state.stop_requested:
                    self.set_position(row_idx, len(steps) - 1, True,
                                      phase="final", final_resend=True,
                                      last_message=last_message,
                                      last_label=str(pos.get("last_label", "")))
                    return "stopped"
                need_resend = True
            if abnormal_reason and not state.stop_requested:
                decision = await self.handle_abnormal(row_idx, abnormal_reason)
                if decision == "restart":
                    return await self.process_row(row_idx, 0, False, "", "")
                return decision  # "skip_row" | "stopped"
            worker_positions[self.id] = None
            persist()
            if not await self.send_pending_cancels(up_to_row=row_index):
                self.set_position(row_idx, len(steps) - 1, True,
                                  phase="final", final_resend=False,
                                  last_message=last_message,
                                  last_label=str(pos.get("last_label", "")))
                return "stopped"
            return "done"

        async def run(self) -> None:
            self.tg = await get_client_for_account(self.account)
            self.entity = await self.tg.get_entity(bot)
            self.handler = self.on_reply
            self.tg.add_event_handler(self.handler, events.NewMessage(from_users=self.entity))
            self.view["state"] = "working"
            sync_global_view()
            try:
                while not state.stop_requested:
                    pos = worker_positions.get(self.id)
                    if pos and pos.get("phase") == "final" and is_details:
                        worker_positions[self.id] = None
                        persist()
                        continue
                    if pos and pos.get("phase") == "final":
                        if await self.final_wait(pos) == "stopped":
                            break
                        continue
                    if pos:
                        row_idx = int(pos["row"])
                        start_step = int(pos.get("step", 0))
                        if start_step >= len(steps):
                            worker_positions[self.id] = None
                            persist()
                            continue
                        outcome = await self.process_row(
                            row_idx, start_step, bool(pos.get("recorded")),
                            str(pos.get("last_message", "")),
                            str(pos.get("last_label", "")),
                            recovery_pending=bool(pos.get("recovery_pending")),
                            recovery_reason=str(pos.get("recovery_reason", "")),
                            recovery_start_sent=bool(
                                pos.get("recovery_start_sent")))
                        if outcome == "stopped":
                            break
                        continue
                    # Free account: Cancel owed first, then next row.
                    if not await self.send_pending_cancels():
                        break
                    if state.stop_requested:
                        break
                    if shared["reassign_rows"]:
                        row_idx = shared["reassign_rows"].pop(0)
                    elif shared["next_row"] < len(rows):
                        row_idx = shared["next_row"]
                        shared["next_row"] += 1
                    else:
                        break
                    worker_positions[self.id] = {
                        "row": row_idx, "step": 0, "phase": "steps",
                        "recorded": False, "last_message": "",
                        "last_label": "", "final_resend": False,
                    }
                    persist()
                    outcome = await self.process_row(row_idx, 0, False, "", "")
                    if outcome == "stopped":
                        break
                # Own Cancels still owed (e.g. success in final wait).
                if not state.stop_requested:
                    await self.send_pending_cancels()
            finally:
                self.view.update({
                    "state": "paused" if state.stop_requested else "done",
                    "wait_remaining": 0,
                })
                if worker_positions.get(self.id):
                    pos = worker_positions[self.id]
                    self.view["row"] = int(pos["row"]) + 1
                sync_global_view()
                if self.handler is not None and self.tg is not None:
                    try:
                        self.tg.remove_event_handler(self.handler)
                    except Exception:
                        pass

    workers = [Worker(account) for account in accounts]
    persist()
    completed = False
    try:
        results_gather = await asyncio.gather(
            *(w.run() for w in workers), return_exceptions=True)
        for worker, result in zip(workers, results_gather):
            if isinstance(result, Exception):
                run_state["error"] = str(result)
                log(f"[{worker.label}] Run problem: {result}", "error")
                # Its row stays persisted for Resume.
        all_done = (
            shared["next_row"] >= len(rows)
            and not shared["reassign_rows"]
            and not any(worker_positions.values())
            and not pending_cancel_rows
        )
        if all_done and not run_state["error"]:
            completed = True
            clear_resume(state)
            if is_details and not state.stop_requested:
                # Approval wait (Muhammad, 2026-12-22): bot approvals
                # can take a long time after the last submit, with no
                # fixed duration: keep listening on the working IDs
                # until the last username is approved. run_state stays
                # "running", so Start/Switch/selection/cleanup and
                # backend auto-update stay blocked, refresh deletes
                # nothing, and the finished flag (refresh-cleanup)
                # is only set when the wait ends. Stop ends it early.
                target = approval_wait_target(rows)
                target_norm = normalize_username(target)
                already = bool(target_norm) and any(
                    normalize_username(e.get("username")) == target_norm
                    for e in state.approved)
                if already:
                    finalize_rejected(rows, state)
                    log(f"All rows finished and the last username "
                        f"({target}) is already approved — all "
                        f"{len(state.approved)} approved username(s) "
                        "are in. Download them before refreshing "
                        "the page.")
                else:
                    run_state.update({
                        "approval_wait": True,
                        "approval_wait_elapsed": 0,
                        "approval_wait_target": target,
                        "current_step_label": "Waiting for approvals",
                        "current_row": None, "current_step": None,
                        "paused": False, "wait_remaining": 0,
                        "wait_message": "",
                    })
                    for worker in workers:
                        worker.context.update(
                            {"row": None, "step": None,
                             "a_submitted_row": None})
                        worker.view.update({
                            "state": "waiting_approvals",
                            "step_label": "Waiting for approvals",
                            "wait_remaining": 0,
                        })
                        if worker.tg is not None and worker.entity is not None:
                            try:
                                worker.tg.add_event_handler(
                                    worker.handler,
                                    events.NewMessage(from_users=worker.entity))
                            except Exception as exc:
                                log(f"[{worker.label}] Could not keep "
                                    f"listening for approvals: {exc}",
                                    "warning")
                    sync_global_view()
                    if target:
                        log("All rows finished. Waiting for approvals "
                            f"until the last username ({target}) is "
                            "approved — approved usernames will appear "
                            "below the live log. Press Stop to end "
                            "the wait early.")
                    else:
                        log("All rows finished. Waiting for approvals "
                            "— approved usernames will appear below "
                            "the live log. Press Stop to end the wait.")
                    started = time.monotonic()
                    ended_early = False
                    target_arrived = False
                    try:
                        while True:
                            if state.stop_requested:
                                ended_early = True
                                break
                            if target_norm and any(
                                    normalize_username(e.get("username"))
                                    == target_norm
                                    for e in state.approved):
                                target_arrived = True
                                break
                            elapsed = int(time.monotonic() - started)
                            run_state["approval_wait_elapsed"] = elapsed
                            for worker in workers:
                                worker.view["wait_remaining"] = elapsed
                            sync_global_view()
                            await asyncio.sleep(0.25)
                    finally:
                        for worker in workers:
                            if worker.handler is not None \
                                    and worker.tg is not None:
                                try:
                                    worker.tg.remove_event_handler(
                                        worker.handler)
                                except Exception:
                                    pass
                            worker.view.update({
                                "state": "done", "wait_remaining": 0,
                                "step_label": "",
                            })
                        run_state.update({
                            "approval_wait": False,
                            "current_step_label": "",
                        })
                        sync_global_view()
                    finalize_rejected(rows, state)
                    if target_arrived:
                        log(f"Last username ({target}) approved — all "
                            f"approvals have come. "
                            f"{len(state.approved)} approved "
                            "username(s) in total — download them "
                            "before refreshing the page.")
                    elif ended_early:
                        log("Approval wait ended early. "
                            f"{len(state.approved)} approved "
                            "username(s) so far — download them "
                            "before refreshing the page.")
            if is_details and not state.rejected_final:
                # Clean finish without a wait (e.g. Stop pressed just
                # as the last row finished): finalise with the
                # approvals received so far.
                finalize_rejected(rows, state)
            mark_work_finished(state)
            log("All rows finished. Refresh the page to delete the "
                    "work data — login and button texts will stay.")
        else:
            persist()
            if state.stop_requested:
                log("⏸ Paused — press Resume to continue every "
                        "account from its exact spot.", "warning")
    except Exception as exc:
        run_state["error"] = str(exc)
        log(f"Run problem: {exc}", "error")
        persist()
    finally:
        run_state.update({
            "running": False,
            "finished_at": now_text() if completed or run_state["error"] else None,
            "current_row": None,
            "current_step": None,
            "current_step_label": "",
            "paused": False,
            "wait_remaining": 0,
            "wait_total": 0,
            "wait_message": "",
            "state.stop_requested": False,
            "stop_requested": False,
            "approval_wait": False,
            "approval_wait_elapsed": 0,
        })
        sync_global_view()
        sync_resume_status(state)
        state.run_context.update({"row": None, "step": None, "a_submitted_row": None})
        run_contexts.clear()

_start_lock: asyncio.Lock | None = None


async def start_run(payload: dict[str, Any],
                    state: ModeState = A_STATE) -> dict[str, Any]:
    global run_task, stop_requested, telegram_state, _start_lock
    # Serialize starts so two websites cannot both pass the ID-overlap
    # check at the same moment.
    if _start_lock is None:
        _start_lock = asyncio.Lock()
    async with _start_lock:
        return await _start_run_locked(payload, state)


async def _start_run_locked(payload: dict[str, Any],
                            state: ModeState) -> dict[str, Any]:
    global run_task, stop_requested, telegram_state
    if state.run_state["running"]:
        if state.run_state.get("approval_wait"):
            raise ApiError(
                status_code=400,
                detail="Still waiting for late approvals — press Stop "
                       "to end the wait first, then Start.")
        raise ApiError(status_code=400, detail="A run is already active.")
    bot = payload_str(payload, "bot").strip()
    has_header = False
    reply_wait = payload.get("reply_wait", 5)
    if not isinstance(reply_wait, (int, float)) or isinstance(reply_wait, bool):
        reply_wait = 5
    steps = fixed_workflow_steps(normalize_steps(payload.get("steps")), state)
    errors, _warnings = validate_workflow(bot, steps)
    if errors:
        raise ApiError(status_code=400, detail=" ".join(errors))
    rows = data_rows_for(has_header, state)
    if not rows:
        raise ApiError(status_code=400, detail="Upload an Excel/CSV file first.")
    if pending_login is not None:
        raise ApiError(status_code=400,
                       detail="Finish adding the account (or cancel) first.")
    # Resume exactly where Stop paused — unless the file changed since.
    resume = None
    if state.resume_state:
        if state.resume_state.get("dataset_key") == dataset_key(state):
            resume = dict(state.resume_state)
        else:
            clear_resume(state)
            state.pending_cancel_rows.clear()
            add_log("Saved pause position no longer matches the file — "
                    "starting from the beginning.", "warning", state=state)
    # Workers = exactly the IDs ticked on THIS website.
    candidates = selected_accounts(state)
    if not candidates:
        raise ApiError(
            status_code=400,
            detail="No ID selected on this website — tick at least one "
                   "ID above, then press Start.")
    # Both websites may run at once only with different IDs.
    other = other_state(state)
    busy = set(busy_account_ids(state))
    overlap = [a for a in candidates if a["id"] in busy]
    if overlap:
        names = ", ".join(account_label(a) for a in overlap)
        doing = "is running" if other.run_state["running"] else "is paused mid-work"
        raise ApiError(
            status_code=400,
            detail=f"Cannot start: {names} — this ID is already used by "
                   f"the {other.label}, which {doing}. Untick it here or "
                   f"finish that work first. Both websites can run at "
                   f"the same time only with different IDs.")
    # Verify each selected account is really authorized; drop any that
    # are not (their saved row is handed to another selected account).
    authorized_accounts: list[dict[str, Any]] = []
    for account in candidates:
        if not account.get("api_id") or not account.get("api_hash"):
            add_log(f"Account {account_label(account)} has no login saved "
                    "— left out of the rotation.", "warning", state=state)
            continue
        try:
            tg = await get_client_for_account(account)
            if await tg.is_user_authorized():
                authorized_accounts.append(account)
                if account.get("needs_login"):
                    account["needs_login"] = False
                    save_accounts()
            else:
                account["needs_login"] = True
                save_accounts()
                add_log(f"Account {account_label(account)} "
                        "needs login again — left out of the rotation.",
                        "warning", state=state)
        except Exception as exc:
            add_log(f"Account {account_label(account)} "
                    f"could not connect ({exc}) — left out of the rotation.",
                    "warning", state=state)
    if not authorized_accounts:
        raise ApiError(
            status_code=400,
            detail="None of the selected IDs is logged in — login or "
                   "tick a logged-in ID first.")
    telegram_state = "authorized"
    state.settings.update({"bot": bot, "steps": steps, "has_header": has_header})
    state.save_settings()
    state.stop_requested = False
    if state is A_STATE:
        stop_requested = False
    clear_work_finished_flag(state)  # new work — refresh must keep it
    if state.name == "details" and not resume:
        clear_rejected(state)
    state.run_state["account_ids"] = [a["id"] for a in authorized_accounts]
    state.run_task = asyncio.create_task(
        run_workflow(bot, steps, has_header,
                     max(0.0, min(float(reply_wait), 300)),
                     resume=resume,
                     account_ids=[a["id"] for a in authorized_accounts],
                     state=state)
    )
    if state is A_STATE:
        run_task = state.run_task
    n = len(authorized_accounts)
    if resume:
        message = (f"Resuming with {n} selected ID(s) — continuing "
                   "from the exact spot.")
    elif n == 1:
        message = (f"Started — 1 ID selected: "
                   f"{account_label(authorized_accounts[0])}.")
    else:
        message = f"Started — {n} selected IDs working in rotation."
    return {"ok": True, "message": message, "run": state.run_state}

def stop_run(state: ModeState = A_STATE) -> dict[str, Any]:
    global stop_requested
    if not state.run_state["running"]:
        other = other_state(state)
        if other.run_state["running"]:
            return {"ok": True,
                    "message": f"Nothing is running here — the "
                               f"{other.label} is running.",
                    "run": state.run_state}
        return {"ok": True, "message": "Nothing is running.",
                "run": state.run_state}
    state.stop_requested = True
    if state is A_STATE:
        stop_requested = True
    state.run_state["stop_requested"] = True
    if state.run_state.get("approval_wait"):
        add_log("Stop pressed — ending the approval wait.",
                "warning", state=state)
        return {"ok": True,
                "message": "Ending the approval wait… download the "
                           "approved usernames before refreshing.",
                "run": state.run_state}
    add_log("Stop pressed — pausing here. Press Resume to continue from this exact spot.",
            "warning", state=state)
    return {"ok": True, "message": "Pausing… press Resume to continue from here.",
            "run": state.run_state}


def get_logs(since: int = 0, state: ModeState = A_STATE) -> dict[str, Any]:
    return {
        "ok": True,
        "logs": [entry for entry in state.logs if entry["id"] > since],
        "run": state.run_state,
        "telegram_state": telegram_state,
    }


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
        # Details website API lives under /api/details/... and uses
        # its own isolated state; shared Telegram/account endpoints
        # stay under /api/... for both pages.
        state = A_STATE
        if path == "/api/details" or path.startswith("/api/details/"):
            state = DETAILS_STATE
            path = "/api" + path[len("/api/details"):]
        try:
            if self.command in ("GET", "HEAD") and path in ("/", "/frontend"):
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
            elif self.command in ("GET", "HEAD") and path == "/details":
                pulled = maybe_auto_update() if self.command == "GET" else ""
                if not DETAILS_FRONTEND.exists():
                    raise ApiError(500, "details/index.html not found.")
                self.send_bytes(
                    200, DETAILS_FRONTEND.read_bytes(),
                    "text/html; charset=utf-8",
                    {"Cache-Control": "no-cache"},
                )
                if pulled == "backend":
                    threading.Timer(1.0, _restart_for_update).start()
            elif self.command in ("GET", "HEAD") and path in PWA_FILES:
                # Installable-app files (manifest/icons/service worker)
                # for the backend-served fallback pages.
                file_path, content_type = PWA_FILES[path]
                if not file_path.exists():
                    raise ApiError(404, "Not found.")
                self.send_bytes(
                    200, file_path.read_bytes(), content_type,
                    {"Cache-Control": "no-cache"},
                )
            elif self.command == "GET" and path == "/api/health":
                self.send_json(200, health())
            elif self.command == "GET" and path == "/api/status":
                # the Pages frontend polls this — use it to notice updates
                check_for_update_in_background()
                self.send_json(200, status(state))
            elif self.command == "GET" and path == "/api/telegram/avatar":
                photo = run_on_telegram_loop(get_avatar(query.get("account", [None])[0]), timeout=60)
                if not photo:
                    raise ApiError(404, "No profile photo.")
                self.send_bytes(
                    200, photo, "image/jpeg",
                    {"Cache-Control": "private, max-age=3600"},
                )
            elif self.command == "GET" and path == "/api/config":
                self.send_json(200, get_config(state))
            elif self.command == "GET" and path == "/api/dataset":
                self.send_json(200, get_dataset(state))
            elif self.command == "GET" and path == "/api/logs":
                since_raw = query.get("since", ["0"])[0]
                since = int(since_raw) if str(since_raw).lstrip("-").isdigit() else 0
                self.send_json(200, get_logs(since, state))
            elif self.command == "POST" and path == "/api/config":
                self.send_json(200, save_config_endpoint(self.read_json(), state))
            elif self.command == "POST" and path == "/api/validate":
                self.send_json(200, validate_endpoint(self.read_json(), state))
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
            elif self.command == "POST" and path == "/api/accounts/selection":
                self.send_json(200, save_selection(self.read_json(), state))
            elif self.command == "POST" and path == "/api/accounts/logout":
                self.send_json(200, run_on_telegram_loop(logout(self.read_json()), timeout=60))
            elif self.command == "POST" and path == "/api/upload":
                body = self.read_body()
                filename, raw, has_header = parse_upload_form(
                    body, self.headers.get("Content-Type", "")
                )
                self.send_json(200, upload(filename, raw, has_header, state))
            elif self.command == "POST" and path == "/api/run":
                self.send_json(200, run_on_telegram_loop(start_run(self.read_json(), state), timeout=120))
            elif self.command == "POST" and path == "/api/run/stop":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, stop_run(state))
            elif self.command == "GET" and path == "/api/approved/download.xlsx":
                body, content_type, filename = build_approved_xlsx(state)
                self.send_bytes(
                    200, body, content_type,
                    {"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                # During the details approval wait, keep the list so
                # late approvals join it and a final download has all.
                if not state.run_state.get("approval_wait"):
                    clear_approved(state)
            elif self.command == "GET" and path == "/api/rejected/download.xlsx" \
                    and state is DETAILS_STATE:
                body, content_type, filename = build_rejected_xlsx(state)
                self.send_bytes(
                    200, body, content_type,
                    {"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                # While running/waiting keep the list — the final
                # rejected list is rebuilt when the wait ends.
                if not state.run_state["running"]:
                    clear_rejected(state)
            elif self.command == "GET" and path == "/api/successful/download.xlsx" \
                    and state is A_STATE:
                body, content_type, filename = build_successful_xlsx()
                self.send_bytes(
                    200, body, content_type,
                    {"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                clear_successful_rows()  # downloaded — no longer kept on the server
            elif self.command == "POST" and path == "/api/approved/clear":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, clear_approved_endpoint(state))
            elif self.command == "POST" and path == "/api/dataset/delete":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, delete_dataset(state))
            elif self.command == "POST" and path == "/api/work/cleanup":
                self.read_body(limit=1024 * 1024)
                self.send_json(200, cleanup_work_data(state))
            elif path in {
                "/", "/details", "/api/health", "/api/status", "/api/config", "/api/dataset",
                "/api/logs", "/api/validate",
                "/api/telegram/send-code", "/api/telegram/verify",
                "/api/telegram/logout", "/api/telegram/avatar",
                "/api/accounts/add/start", "/api/accounts/add/verify",
                "/api/accounts/add/cancel", "/api/accounts/switch",
                "/api/accounts/logout", "/api/accounts/selection",
                "/api/upload", "/api/run",
                "/api/run/stop", "/api/dataset/delete",
                "/api/approved/download.xlsx", "/api/approved/clear",
                "/api/successful/download.xlsx", "/api/rejected/download.xlsx",
                "/api/work/cleanup",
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
