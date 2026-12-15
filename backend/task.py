"""
Telegram বট অটোমেশন — backend

একটা Telegram অ্যাকাউন্ট একবার লগইন করলে session backend-এ সেভ থাকে।
ওয়েবসাইট থেকে set করা ধাপ অনুযায়ী বাটনের নাম আর Excel-এর details
বটে মেসেজ হিসেবে paste করে পাঠানো হয় (বাটনে ক্লিক করা হয় না)।

গোপন তথ্য (API hash, session) data/ ফোল্ডারে থাকে এবং .gitignore-এ আছে।
কোনো API response-এ API hash পুরোটা ফেরত দেওয়া হয় না।
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import subprocess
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


def load_dotenv() -> None:
    """সহজ .env loader — আলাদা dependency লাগবে না। আসল env-ই আগে থাকবে।"""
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
SESSION_PATH = DATA_DIR / "telegram"  # Telethon বানাবে telegram.session




# --------------------------------------------------------------------------- #
# ছোট helper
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
    """HTTP error — status code আর বাংলায় detail।"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


WAIT_DEFAULT_SECONDS = 10.0
WAIT_MAX_SECONDS = 3600.0
WAIT_MAX_RETRIES = 20


def parse_wait_seconds(text: str) -> float | None:
    """বটের rate-limit রিপ্লাই থেকে অপেক্ষার সেকেন্ড বের করে।

    যেমন: "⏳ You are making requests too often. Please wait 12 sec." -> 12
    সাধারণ রিপ্লাইয়ে শুধু "wait" থাকলেই হবে না — সময় (সংখ্যা+একক) লাগবে।
    "too often / too many requests / rate limit" থাকলে কিন্তু সময় না থাকলে
    default ১০ সেকেন্ড ধরা হয়।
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
    # mm:ss আকারে সময়, যেমন "wait 1:30"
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
            # একক ছাড়া শুধু সংখ্যা, যেমন "try again in 30"
            match = re.search(r"\b(?:in|after)\s+(\d+(?:\.\d+)?)\b", lower)
            if match:
                seconds = float(match.group(1))

    if seconds is None:
        return WAIT_DEFAULT_SECONDS if strong else None
    if seconds <= 0:
        return None
    return min(seconds, WAIT_MAX_SECONDS)


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
config: dict[str, Any] = read_json(CONFIG_FILE, {})
dataset: dict[str, Any] = read_json(DATASET_FILE, {})
results: list[dict[str, Any]] = read_json(RESULTS_FILE, [])

telegram_state = "not_configured" if not config.get("api_id") else "disconnected"
telegram_error = ""
client: TelegramClient | None = None
client_lock: asyncio.Lock | None = None
state_lock = threading.RLock()
phone_code_hash: str | None = None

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
}
run_task: asyncio.Task | None = None
stop_requested = False
run_context: dict[str, Any] = {"row": None, "step": None}


def add_log(message: str, level: str = "info") -> dict[str, Any]:
    global log_counter
    with state_lock:
        log_counter += 1
        entry = {"id": log_counter, "time": now_text(), "level": level, "message": message}
        logs.append(entry)
    print(f"[{entry['time']}] {message}", flush=True)
    return entry


# --------------------------------------------------------------------------- #
# Auto-update — HTML বদলালে page refresh-এই নতুনটা আসবে, Termux-এ বারবার
# git pull করতে হবে না। Page খোলার সময় (কাজ না চললে) backend নিজে
# GitHub থেকে `git pull --ff-only` করে frontend/index.html টাটকা পড়ে দেয়।
# backend/task.py নিজে বদলালে চলতি process পুরোনো code-এই চলবে —
# সেটার জন্য একবার restart লাগবে (session/run হারানোর ঝুঁকিতে auto-restart নয়)।
# বন্ধ করতে চাইলে .env-তে AUTO_UPDATE=0 দাও।
# --------------------------------------------------------------------------- #
_auto_update_lock = threading.Lock()
_auto_update_last_check = 0.0
_auto_update_last_fail_log = 0.0


def _auto_update_enabled() -> bool:
    return os.environ.get("AUTO_UPDATE", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def maybe_auto_update(force: bool = False, timeout: float = 15.0) -> bool:
    """সুযোগ থাকলে git pull করে। যেকোনো ব্যর্থতা চুপচাপ উপেক্ষা করা হয় —
    offline থাকলেও, git না থাকলেও, local বদল থাকলেও page আগেরটাই খুলবে।
    একসঙ্গে অনেক request এলে একটাই pull চলবে, বাকিরা অপেক্ষা না করে
    চলতি ফাইলটাই পেয়ে যাবে। নতুন update টানা হলে True ফেরত দেয়।"""
    global _auto_update_last_check, _auto_update_last_fail_log
    if not _auto_update_enabled():
        return False
    if run_state["running"]:
        return False
    try:
        interval = float(os.environ.get("AUTO_UPDATE_INTERVAL", "30"))
    except ValueError:
        interval = 30.0
    now = time.monotonic()
    if not force and now - _auto_update_last_check < interval:
        return False
    if not _auto_update_lock.acquire(blocking=False):
        return False
    try:
        now = time.monotonic()
        if not force and now - _auto_update_last_check < interval:
            return False
        _auto_update_last_check = now
        if not (ROOT / ".git").exists():
            return False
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
        except Exception as exc:  # git নেই / timeout / offline — page তবু খুলবে
            if now - _auto_update_last_fail_log > 600:
                _auto_update_last_fail_log = now
                add_log(f"Auto-update চেক হয়নি ({exc}) — আগের পেজটাই দেখানো হচ্ছে।", "warning")
            return False
        output = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            if now - _auto_update_last_fail_log > 600:
                _auto_update_last_fail_log = now
                add_log("Auto-update হয়নি (offline বা local বদল থাকতে পারে) — আগের পেজটাই দেখানো হচ্ছে।", "warning")
            return False
        if "Already up to date" in output:
            return False
        add_log("নতুন update টানা হয়েছে GitHub থেকে — পেজ refresh করলেই নতুনটা দেখবে।")
        if "backend/task.py" in output:
            add_log(
                "এই update-এ backend-এর code-ও বদলেছে — HTML এখনই নতুনটা চলবে, "
                "কিন্তু backend-এর বদল পেতে Termux-এ একবার Ctrl+C দিয়ে আবার চালাতে হবে।",
                "warning",
            )
        return True
    finally:
        _auto_update_lock.release()


def save_config() -> None:
    write_json(CONFIG_FILE, config, private=True)


def save_results() -> None:
    write_json(RESULTS_FILE, results, private=True)


def public_config() -> dict[str, Any]:
    """API hash কখনোই ফেরত দেওয়া হয় না — শুধু set আছে কিনা।"""
    return {
        "api_id": config.get("api_id"),
        "api_hash_set": bool(config.get("api_hash")),
        "phone": config.get("phone", ""),
        "phone_masked": mask_phone(config.get("phone", "")),
        "bot": config.get("bot", ""),
        "steps": config.get("steps", []),
        "has_header": config.get("has_header", True),
    }


def dataset_summary() -> dict[str, Any]:
    rows = dataset.get("rows", [])
    has_header = dataset.get("has_header", True)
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


def data_rows_for(has_header: bool) -> list[list[Any]]:
    rows = dataset.get("rows", [])
    return rows[1:] if has_header and rows else rows


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def normalize_steps(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError(400, "ধাপের তালিকা ঠিক নয়।")
    steps: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ApiError(400, "ধাপের তথ্য ঠিক নয়।")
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
        errors.append("বটের username দেওয়া হয়নি।")
    elif not re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", bot):
        errors.append("বটের username ঠিক মনে হচ্ছে না, যেমন @botname লেখো।")
    if not steps:
        errors.append("কমপক্ষে একটা ধাপ যোগ করো।")
    if len(steps) > 100:
        errors.append("ধাপ ১০০-এর বেশি রাখা যাবে না।")
    for i, step in enumerate(steps, start=1):
        kind = step.get("type")
        if kind not in ("button", "excel"):
            errors.append(f"{i} নম্বর ধাপের ধরন ঠিক নয়।")
            continue
        if kind == "button" and not str(step.get("text", "")).strip():
            errors.append(f"{i} নম্বর ধাপে বাটনের নাম ফাঁকা আছে।")
        if kind == "excel":
            column = step.get("column", 0)
            if not isinstance(column, int) or not (0 <= column <= 100):
                errors.append(f"{i} নম্বর ধাপে Excel কলাম ঠিক নয়।")
            if "{value}" not in str(step.get("template", "{value}")):
                errors.append(f"{i} নম্বর ধাপে {{value}} নেই, তাই Excel-এর মান বসবে না।")
        wait = step.get("wait", 0)
        if not isinstance(wait, (int, float)) or not (0 <= wait <= 3600):
            errors.append(f"{i} নম্বর ধাপে অপেক্ষার সময় ০ থেকে ৩৬০০ সেকেন্ডের মধ্যে রাখো।")
        if len(str(step.get("text", ""))) > 4096 or len(str(step.get("template", ""))) > 4096:
            errors.append(f"{i} নম্বর ধাপের লেখা অনেক বড়।")
    if steps and not any(s.get("type") == "excel" for s in steps):
        warnings.append("Excel-এর কোনো ধাপ নেই — শুধু বাটনের নামগুলোই যাবে।")
    return errors, warnings




# --------------------------------------------------------------------------- #
# Telegram client
# --------------------------------------------------------------------------- #
async def get_client_lock() -> asyncio.Lock:
    global client_lock
    if client_lock is None:
        client_lock = asyncio.Lock()
    return client_lock


async def get_client() -> TelegramClient:
    global client, telegram_state
    api_id = config.get("api_id")
    api_hash = config.get("api_hash")
    if not api_id or not api_hash:
        raise ApiError(status_code=400, detail="আগে API ID আর API hash দিয়ে লগইন শুরু করো।")
    if client is None:
        client = TelegramClient(str(SESSION_PATH), int(api_id), str(api_hash))
    if not client.is_connected():
        await client.connect()
    return client


async def refresh_telegram_state() -> bool:
    """Session এখনো authorized কিনা দেখে। True হলে লগইন করা আছে।"""
    global telegram_state, telegram_error
    if not config.get("api_id") or not config.get("api_hash"):
        telegram_state = "not_configured"
        return False
    try:
        tg = await get_client()
        authorized = await tg.is_user_authorized()
        if authorized:
            telegram_state = "authorized"
            telegram_error = ""
        elif telegram_state not in ("awaiting_code", "awaiting_2fa"):
            telegram_state = "disconnected"
        return authorized
    except Exception as exc:  # network / session সমস্যা
        telegram_state = "error"
        telegram_error = str(exc)
        return False


# --------------------------------------------------------------------------- #
# API — status / config
# --------------------------------------------------------------------------- #
def health() -> dict[str, Any]:
    return {"ok": True, "time": now_text()}


def status() -> dict[str, Any]:
    return {
        "ok": True,
        "time": now_text(),
        "telegram": {
            "state": telegram_state,
            "error": telegram_error,
            "configured": bool(config.get("api_id")),
            "api_hash_set": bool(config.get("api_hash")),
            "phone_masked": mask_phone(config.get("phone", "")),
        },
        "bot": config.get("bot", ""),
        "dataset": dataset_summary(),
        "run": run_state,
        "results_count": len(results),
    }


def get_config() -> dict[str, Any]:
    return public_config()


def save_config_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    api_id = payload.get("api_id")
    if api_id is not None:
        if not isinstance(api_id, int) or isinstance(api_id, bool) or api_id <= 0:
            raise ApiError(status_code=400, detail="API ID ঠিক নয়।")
        config["api_id"] = api_id
    api_hash = payload_str(payload, "api_hash").strip()
    if api_hash:
        if len(api_hash) < 16:
            raise ApiError(status_code=400, detail="API hash অনেক ছোট মনে হচ্ছে।")
        config["api_hash"] = api_hash
    phone = payload_str(payload, "phone").strip()
    if phone:
        config["phone"] = phone
    config["bot"] = payload_str(payload, "bot").strip()
    config["steps"] = normalize_steps(payload.get("steps"))
    config["has_header"] = payload_bool(payload, "has_header", True)
    save_config()
    errors, warnings = validate_workflow(config["bot"], config["steps"])
    return {"ok": True, "config": public_config(), "errors": errors, "warnings": warnings}


def validate_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    steps = normalize_steps(payload.get("steps"))
    errors, warnings = validate_workflow(payload_str(payload, "bot"), steps)
    rows = data_rows_for(payload_bool(payload, "has_header", True))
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
# API — Telegram login
# --------------------------------------------------------------------------- #
async def send_code(payload: dict[str, Any]) -> dict[str, Any]:
    global phone_code_hash, telegram_state, telegram_error, client
    api_id = payload.get("api_id")
    if not isinstance(api_id, int) or isinstance(api_id, bool) or api_id <= 0:
        raise ApiError(status_code=400, detail="API ID ঠিক নয়।")
    phone = payload_str(payload, "phone").strip()
    if not re.fullmatch(r"\+?[0-9\s\-()]{7,20}", phone):
        raise ApiError(status_code=400, detail="ফোন নম্বর দেশের কোডসহ লেখো, যেমন +8801... বা +33...")
    api_hash = payload_str(payload, "api_hash").strip() or config.get("api_hash", "")
    if len(api_hash) < 16:
        raise ApiError(status_code=400, detail="API hash দাও।")
    # API ID/hash বদলালে পুরোনো client বন্ধ করে নতুন করে বানাতে হবে
    if client is not None and (config.get("api_id") != api_id or config.get("api_hash") != api_hash):
        try:
            await client.disconnect()
        except Exception:
            pass
        client = None
    config.update({"api_id": api_id, "api_hash": api_hash, "phone": phone})
    save_config()
    async with await get_client_lock():
        try:
            tg = await get_client()
            if await tg.is_user_authorized():
                telegram_state = "authorized"
                return {"ok": True, "state": telegram_state, "message": "আগেই লগইন করা আছে, আবার OTP লাগবে না।"}
            sent = await tg.send_code_request(phone)
            phone_code_hash = sent.phone_code_hash
            telegram_state = "awaiting_code"
            telegram_error = ""
            add_log(f"Telegram OTP পাঠানো হয়েছে {mask_phone(phone)} নম্বরে।")
            return {"ok": True, "state": telegram_state, "message": "OTP পাঠানো হয়েছে। Telegram অ্যাপে আসা কোডটা বসাও।"}
        except ApiError:
            raise
        except Exception as exc:
            telegram_state = "error"
            telegram_error = str(exc)
            raise ApiError(status_code=400, detail=f"OTP পাঠানো যায়নি: {exc}") from exc


async def verify(payload: dict[str, Any]) -> dict[str, Any]:
    global telegram_state, telegram_error
    phone = config.get("phone", "")
    if not phone:
        raise ApiError(status_code=400, detail="আগে ফোন নম্বর দিয়ে OTP পাঠাও।")
    async with await get_client_lock():
        tg = await get_client()
        try:
            if telegram_state == "awaiting_2fa":
                if not payload_str(payload, "password"):
                    raise ApiError(status_code=400, detail="2FA পাসওয়ার্ড দাও।")
                await tg.sign_in(password=payload_str(payload, "password"))
            else:
                code = payload_str(payload, "code").strip().replace(" ", "")
                if not code:
                    raise ApiError(status_code=400, detail="OTP কোড দাও।")
                try:
                    await tg.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
                except SessionPasswordNeededError:
                    if payload_str(payload, "password"):
                        await tg.sign_in(password=payload_str(payload, "password"))
                    else:
                        telegram_state = "awaiting_2fa"
                        return {
                            "ok": False,
                            "state": telegram_state,
                            "message": "এই অ্যাকাউন্টে 2FA আছে। 2FA পাসওয়ার্ড বসিয়ে আবার চাপো।",
                        }
            telegram_state = "authorized"
            telegram_error = ""
            me = await tg.get_me()
            name = " ".join(x for x in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if x)
            add_log(f"Telegram লগইন হয়ে গেছে: {name or mask_phone(phone)}। Session সেভ থাকবে।")
            return {"ok": True, "state": telegram_state, "message": "লগইন হয়ে গেছে। পরে আর লগইন লাগবে না।", "name": name}
        except ApiError:
            raise
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as exc:
            raise ApiError(status_code=400, detail="OTP কোড ভুল বা মেয়াদ শেষ। আবার OTP পাঠাও।") from exc
        except Exception as exc:
            telegram_state = "error"
            telegram_error = str(exc)
            raise ApiError(status_code=400, detail=f"লগইন হয়নি: {exc}") from exc


async def logout(payload: dict[str, Any]) -> dict[str, Any]:
    global client, telegram_state, phone_code_hash
    if run_state["running"]:
        raise ApiError(status_code=400, detail="কাজ চলছে — আগে Stop করো, তারপর লগআউট করো।")
    async with await get_client_lock():
        if client is not None:
            try:
                if client.is_connected():
                    await client.log_out()
            except Exception:
                pass
            client = None
        for suffix in (".session", ".session-journal"):
            try:
                Path(str(SESSION_PATH) + suffix).unlink(missing_ok=True)
            except OSError:
                pass
        phone_code_hash = None
        telegram_state = "disconnected"
        if payload_bool(payload, "clear_credentials", False):
            for key in ("api_id", "api_hash", "phone"):
                config.pop(key, None)
            telegram_state = "not_configured"
        save_config()
    add_log("Telegram লগআউট করা হয়েছে। অন্য অ্যাকাউন্ট লগইন করা যাবে।")
    return {"ok": True, "state": telegram_state, "message": "লগআউট হয়ে গেছে।"}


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


def upload(name: str, raw: bytes, has_header: bool) -> dict[str, Any]:
    global dataset
    name = name or "upload"
    lower = name.lower()
    if len(raw) > 20 * 1024 * 1024:
        raise ApiError(status_code=400, detail="ফাইল ২০ MB-এর বেশি বড়।")
    try:
        if lower.endswith(".csv"):
            rows = parse_csv(raw)
        elif lower.endswith(".xlsx"):
            rows = parse_xlsx(raw)
        elif lower.endswith(".xls"):
            raise ApiError(status_code=400, detail="পুরোনো .xls ফাইল চলবে না — Excel থেকে .xlsx বা .csv করে আপলোড করো।")
        else:
            raise ApiError(status_code=400, detail="শুধু .xlsx বা .csv ফাইল আপলোড করো।")
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(status_code=400, detail=f"ফাইল পড়া যায়নি: {exc}") from exc
    if not rows:
        raise ApiError(status_code=400, detail="ফাইলে কোনো ডেটা পাওয়া যায়নি।")
    dataset = {
        "filename": name,
        "uploaded_at": now_text(),
        "has_header": has_header,
        "rows": rows,
    }
    write_json(DATASET_FILE, dataset, private=True)
    config["has_header"] = has_header
    save_config()
    summary = dataset_summary()
    add_log(f"ফাইল আপলোড হয়েছে: {name} — ডেটার {summary['total_rows']}টি সারি।")
    return {"ok": True, "dataset": summary}


def get_dataset() -> dict[str, Any]:
    return {"ok": True, "dataset": dataset_summary()}


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
async def interruptible_sleep(seconds: float) -> None:
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if stop_requested:
            return
        await asyncio.sleep(min(0.5, end - time.monotonic()))


async def run_workflow(bot: str, steps: list[dict[str, Any]], has_header: bool, reply_wait: float) -> None:
    global stop_requested
    rows = data_rows_for(has_header)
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
            "sent": 0,
            "last_sent": "",
            "last_reply": "",
            "last_reply_time": "",
            "paused": False,
            "wait_remaining": 0,
            "wait_total": 0,
            "wait_message": "",
            "error": "",
        }
    )
    handler = None
    # বটের wait নির্দেশগুলো এখানে জমা হয়: (সময়, সেকেন্ড, রিপ্লাইয়ের লেখা)
    pending_waits: deque[tuple[float, float, str]] = deque()
    last_message = ""
    last_label = ""
    try:
        tg = await get_client()
        entity = await tg.get_entity(bot)
        bot_id = getattr(entity, "id", None)

        async def on_reply(event: Any) -> None:
            text = (event.raw_text or "").strip()
            if not text:
                text = "(লেখা ছাড়া মেসেজ/ফাইল)"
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
            add_log(f"বটের রিপ্লাই: {text[:300]}")
            wait_seconds = parse_wait_seconds(text)
            if wait_seconds is not None:
                pending_waits.append((time.monotonic(), wait_seconds, text))

        handler = on_reply
        tg.add_event_handler(handler, events.NewMessage(from_users=entity))
        add_log(f"কাজ শুরু: বট {bot}, মোট {len(rows)}টি সারি, প্রতি সারিতে {len(steps)}টি মেসেজ।")

        def consume_pending_wait() -> tuple[float, str] | None:
            if not pending_waits:
                return None
            _ts, seconds, text = pending_waits.popleft()
            pending_waits.clear()  # একই নির্দেশের duplicate গুলো বাদ
            return seconds, text

        async def pause_countdown(seconds: float, message: str) -> None:
            """wait সময়টুকু কিছুই পাঠাবে না; লাইভ panel-এ countdown দেখাবে।"""
            total = max(1, int(seconds + 0.999))
            run_state.update(
                {"paused": True, "wait_total": total, "wait_remaining": total, "wait_message": message}
            )
            add_log(
                f"⏳ বট অপেক্ষা করতে বলেছে — {total} সেকেন্ড বন্ধ থাকবে, "
                "তারপর যেখান থেকে থেমেছিল সেখান থেকেই আবার শুরু হবে।",
                "warning",
            )
            end = time.monotonic() + max(0.0, seconds)
            while not stop_requested:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                run_state["wait_remaining"] = max(0, int(remaining + 0.999))
                await asyncio.sleep(min(0.25, remaining))
            run_state.update({"paused": False, "wait_remaining": 0, "wait_total": 0, "wait_message": ""})
            if not stop_requested:
                add_log("অপেক্ষা শেষ — যেখান থেকে থেমেছিল সেখান থেকেই আবার শুরু হচ্ছে।")

        async def send_with_floodwait(message: str) -> bool:
            """পাঠায়; Telegram FloodWait দিলে pause করে একই মেসেজ আবার পাঠায়।"""
            attempts = 0
            while not stop_requested:
                try:
                    await tg.send_message(entity, message)
                    return True
                except FloodWaitError as exc:
                    attempts += 1
                    if attempts > WAIT_MAX_RETRIES:
                        add_log("Telegram অনেকবার অপেক্ষা করতে বলেছে — এই মেসেজ বাদ দেওয়া হলো।", "warning")
                        return False
                    await pause_countdown(exc.seconds + 1, f"Telegram অপেক্ষা করতে বলেছে: {exc.seconds} সেকেন্ড")
            return False

        async def wait_window(seconds: float) -> bool:
            """ধাপের অপেক্ষা; এর মধ্যে বট wait বললে আগেই ফিরে আসে।"""
            end = time.monotonic() + max(0.0, seconds)
            while not stop_requested:
                if pending_waits:
                    return True
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.25, remaining))
            return bool(pending_waits)

        for row_index, row in enumerate(rows, start=1):
            if stop_requested:
                break
            run_state["current_row"] = row_index
            add_log(f"— {row_index} নম্বর সারি শুরু —")
            for step_index, step in enumerate(steps, start=1):
                if stop_requested:
                    break
                run_context.update({"row": row_index, "step": step_index})
                if step["type"] == "button":
                    step_label = f"{step_index} নম্বর বাটন"
                else:
                    step_label = f"{col_letter(int(step.get('column', 0)))} কলাম"
                run_state["current_step"] = step_index
                run_state["current_step_label"] = step_label
                if step["type"] == "button":
                    message = str(step.get("text", "")).strip()
                else:
                    column = int(step.get("column", 0))
                    value = row[column] if column < len(row) else ""
                    message = str(step.get("template", "{value}")).replace("{value}", str(value))
                if not message.strip():
                    add_log(f"{row_index} সারি, {step_index} ধাপ: পাঠানোর মতো কিছু নেই, বাদ দেওয়া হলো।", "warning")
                    continue
                attempts = 0
                recorded = False
                while not stop_requested:
                    pending = consume_pending_wait()
                    if pending is not None:
                        seconds, text = pending
                        attempts += 1
                        if attempts > WAIT_MAX_RETRIES:
                            add_log(
                                f"{row_index} সারি, {step_label}: বট অনেকবার অপেক্ষা করতে বলেছে — এই ধাপ বাদ দিয়ে পরের ধাপে যাওয়া হলো।",
                                "warning",
                            )
                            break
                        await pause_countdown(seconds + 1, text)
                        if stop_requested:
                            break
                        # pause শেষে একই ধাপের মেসেজই আবার পাঠানো হবে (নিচে)
                    if not await send_with_floodwait(message):
                        break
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
                        add_log(f"{row_index} সারি, {step_index} ধাপ পাঠানো হয়েছে: {message[:300]}")
                    else:
                        add_log(f"{row_index} সারি, {step_label} আবার পাঠানো হয়েছে: {message[:300]}")
                    # বট wait বলল কি না ধরার জন্য কমপক্ষে ২ সেকেন্ড দেখা হবে
                    window = max(float(step.get("wait", 0)), 2.0)
                    if await wait_window(window):
                        continue  # pause করে একই মেসেজ আবার পাঠাবে
                    break
        final_retries = 0
        while not stop_requested and reply_wait > 0:
            add_log(f"শেষ রিপ্লাইয়ের জন্য {reply_wait:g} সেকেন্ড অপেক্ষা করা হচ্ছে…")
            if not await wait_window(reply_wait):
                break
            pending = consume_pending_wait()
            if pending is None or not last_message:
                break
            final_retries += 1
            if final_retries > WAIT_MAX_RETRIES:
                add_log("বট অনেকবার অপেক্ষা করতে বলেছে — কাজ শেষ করা হলো।", "warning")
                break
            seconds, text = pending
            await pause_countdown(seconds + 1, text)
            if stop_requested:
                break
            if await send_with_floodwait(last_message):
                run_state["last_sent"] = last_message
                add_log(f"শেষ ধাপ ({last_label}) আবার পাঠানো হয়েছে: {last_message[:300]}")
        add_log("কাজ থামানো হয়েছে।" if stop_requested else "সব সারির কাজ শেষ।")
    except Exception as exc:
        run_state["error"] = str(exc)
        add_log(f"কাজে সমস্যা হয়েছে: {exc}", "error")
    finally:
        if handler is not None and client is not None:
            try:
                client.remove_event_handler(handler)
            except Exception:
                pass
        run_state.update(
            {
                "running": False,
                "finished_at": now_text(),
                "current_row": None,
                "current_step": None,
                "current_step_label": "",
                "paused": False,
                "wait_remaining": 0,
                "wait_total": 0,
                "wait_message": "",
            }
        )
        run_context.update({"row": None, "step": None})


async def start_run(payload: dict[str, Any]) -> dict[str, Any]:
    global run_task, stop_requested
    if run_state["running"]:
        raise ApiError(status_code=400, detail="কাজ আগেই চলছে।")
    bot = payload_str(payload, "bot").strip()
    has_header = payload_bool(payload, "has_header", True)
    reply_wait = payload.get("reply_wait", 5)
    if not isinstance(reply_wait, (int, float)) or isinstance(reply_wait, bool):
        reply_wait = 5
    steps = normalize_steps(payload.get("steps"))
    errors, _warnings = validate_workflow(bot, steps)
    if errors:
        raise ApiError(status_code=400, detail=" ".join(errors))
    if not data_rows_for(has_header):
        raise ApiError(status_code=400, detail="আগে Excel/CSV ফাইল আপলোড করো।")
    if not await refresh_telegram_state():
        raise ApiError(status_code=400, detail="Telegram লগইন করা নেই। আগে লগইন করো।")
    config.update({"bot": bot, "steps": steps, "has_header": has_header})
    save_config()
    stop_requested = False
    run_task = asyncio.create_task(
        run_workflow(bot, steps, has_header, max(0.0, min(float(reply_wait), 300)))
    )
    return {"ok": True, "message": "কাজ শুরু হয়েছে।", "run": run_state}


def stop_run() -> dict[str, Any]:
    global stop_requested
    stop_requested = True
    add_log("Stop চাপা হয়েছে — চলতি অপেক্ষা শেষ হলেই থামবে।", "warning")
    return {"ok": True, "message": "থামানোর নির্দেশ দেওয়া হয়েছে।", "run": run_state}


def get_logs(since: int = 0) -> dict[str, Any]:
    return {
        "ok": True,
        "logs": [entry for entry in logs if entry["id"] > since],
        "run": run_state,
        "telegram_state": telegram_state,
        "results_count": len(results),
    }


def clear_results() -> dict[str, Any]:
    if run_state["running"]:
        raise ApiError(status_code=400, detail="কাজ চলছে — আগে Stop করো।")
    results.clear()
    save_results()
    return {"ok": True, "message": "আগের রেজাল্ট মুছে ফেলা হয়েছে।"}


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
# HTTP server (শুধু Python stdlib — Termux-এ বাড়তি package লাগবে না)
# Telethon-এর async কাজ আলাদা thread-এ নিজের event loop-এ চলে।
# --------------------------------------------------------------------------- #
telegram_loop: asyncio.AbstractEventLoop | None = None


def run_on_telegram_loop(coro: Any, timeout: float | None = None) -> Any:
    if telegram_loop is None:
        raise ApiError(500, "Telegram loop চালু হয়নি।")
    future = asyncio.run_coroutine_threadsafe(coro, telegram_loop)
    return future.result(timeout=timeout)


def parse_upload_form(body: bytes, content_type: str) -> tuple[str, bytes, bool]:
    """upload form থেকে file আর has_header বের করে (stdlib দিয়েই)।"""
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "")
    if not match:
        raise ApiError(400, "আপলোডের ধরন ঠিক নয়।")
    boundary = (match.group(1) or match.group(2)).strip().encode()
    filename = ""
    raw_file: bytes | None = None
    has_header = True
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
        raise ApiError(400, "ফাইল পাওয়া যায়নি।")
    return filename, raw_file, has_header


class Handler(BaseHTTPRequestHandler):
    server_version = "TelegramBotAutomation/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass  # নিজের log-ই যথেষ্ট, terminal ভরবে না

    # -- CORS: GitHub Pages-এর HTML যেন Termux backend-এ API করতে পারে ---- #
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
            raise ApiError(400, "ফাইল ২০ MB-এর বেশি বড়।")
        return self.rfile.read(length) if length > 0 else b""

    def read_json(self) -> dict[str, Any]:
        raw = self.read_body(limit=2 * 1024 * 1024)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ApiError(400, "পাঠানো তথ্য ঠিক নয়।") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "পাঠানো তথ্য ঠিক নয়।")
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
                # কাজ না চললে page খোলার আগেই GitHub থেকে নতুন HTML টেনে নাও
                if self.command == "GET":
                    maybe_auto_update()
                if not FRONTEND.exists():
                    raise ApiError(500, "frontend/index.html পাওয়া যায়নি।")
                self.send_bytes(
                    200, FRONTEND.read_bytes(), "text/html; charset=utf-8",
                    {"Cache-Control": "no-cache"},
                )
            elif self.command == "GET" and path == "/api/health":
                self.send_json(200, health())
            elif self.command == "GET" and path == "/api/status":
                self.send_json(200, status())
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
            elif path in {
                "/", "/api/health", "/api/status", "/api/config", "/api/dataset",
                "/api/logs", "/api/results/download", "/api/validate",
                "/api/telegram/send-code", "/api/telegram/verify",
                "/api/telegram/logout", "/api/upload", "/api/run",
                "/api/run/stop", "/api/results/clear",
            }:
                raise ApiError(405, "এই ঠিকানায় এই পদ্ধতি চলবে না।")
            else:
                raise ApiError(404, "পাওয়া যায়নি।")
        except ApiError as exc:
            self.send_json(exc.status_code, {"ok": False, "detail": exc.detail})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # অপ্রত্যাশিত সমস্যা — server যেন না পড়ে
            add_log(f"Server-এ সমস্যা: {exc}", "error")
            try:
                self.send_json(500, {"ok": False, "detail": f"Server-এ সমস্যা হয়েছে: {exc}"})
            except Exception:
                pass


def start_telegram_loop() -> None:
    global telegram_loop
    telegram_loop = asyncio.new_event_loop()

    def runner() -> None:
        asyncio.set_event_loop(telegram_loop)
        if config.get("api_id"):
            telegram_loop.create_task(refresh_telegram_state())
        telegram_loop.run_forever()

    threading.Thread(target=runner, name="telegram-loop", daemon=True).start()


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    # চালু হওয়ার সময়ও একবার update টেনে নাও (ব্যর্থ হলে চুপচাপ এগিয়ে যাবে)
    maybe_auto_update(force=True, timeout=10.0)
    start_telegram_loop()
    server = ThreadingHTTPServer((host, port), Handler)
    print("", flush=True)
    print("ওয়েবসাইট চালু হয়েছে। এই লিংকে ক্লিক করো:", flush=True)
    print(f"http://127.0.0.1:{port}", flush=True)
    print("", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Backend বন্ধ করা হচ্ছে…", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
