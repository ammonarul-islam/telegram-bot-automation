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
import hmac
import io
import json
import os
import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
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

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()

app = FastAPI(title="Telegram Bot Automation")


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
    tmp = path.with_suffix(path.suffix + ".tmp")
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


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
config: dict[str, Any] = read_json(CONFIG_FILE, {})
dataset: dict[str, Any] = read_json(DATASET_FILE, {})
results: list[dict[str, Any]] = read_json(RESULTS_FILE, [])

telegram_state = "not_configured" if not config.get("api_id") else "disconnected"
telegram_error = ""
client: TelegramClient | None = None
client_lock = asyncio.Lock()
phone_code_hash: str | None = None

logs: deque[dict[str, Any]] = deque(maxlen=1000)
log_counter = 0

run_state: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "current_row": None,
    "total_rows": 0,
    "sent": 0,
    "error": "",
}
run_task: asyncio.Task | None = None
stop_requested = False
run_context: dict[str, Any] = {"row": None, "step": None}


def add_log(message: str, level: str = "info") -> dict[str, Any]:
    global log_counter
    log_counter += 1
    entry = {"id": log_counter, "time": now_text(), "level": level, "message": message}
    logs.append(entry)
    print(f"[{entry['time']}] {message}", flush=True)
    return entry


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
# Website password
# --------------------------------------------------------------------------- #
def require_admin(request: Request) -> None:
    if not ADMIN_PASSWORD:
        return
    supplied = request.headers.get("x-admin-password", "")
    if not hmac.compare_digest(supplied, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="ওয়েবসাইটের পাসওয়ার্ড ঠিক নয় বা দেওয়া হয়নি।")


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
class Step(BaseModel):
    type: str
    text: str = ""
    column: int = 0
    template: str = "{value}"
    wait: float = 2


class Workflow(BaseModel):
    bot: str = ""
    steps: list[Step] = Field(default_factory=list)
    has_header: bool = True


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


def steps_as_dicts(steps: list[Step]) -> list[dict[str, Any]]:
    return [s.model_dump() for s in steps]


# --------------------------------------------------------------------------- #
# Telegram client
# --------------------------------------------------------------------------- #
async def get_client() -> TelegramClient:
    global client, telegram_state
    api_id = config.get("api_id")
    api_hash = config.get("api_hash")
    if not api_id or not api_hash:
        raise HTTPException(status_code=400, detail="আগে API ID আর API hash দিয়ে লগইন শুরু করো।")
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


@app.on_event("startup")
async def on_startup() -> None:
    if not ADMIN_PASSWORD:
        add_log("সতর্কতা: ADMIN_PASSWORD set করা নেই। ওয়েবসাইটে পাসওয়ার্ড ছাড়াই ঢোকা যাবে — বাইরে থেকে access থাকলে অবশ্যই set করো।", "warning")
    if config.get("api_id"):
        asyncio.create_task(refresh_telegram_state())


# --------------------------------------------------------------------------- #
# API — status / config
# --------------------------------------------------------------------------- #
@app.get("/")
async def index() -> FileResponse:
    if not FRONTEND.exists():
        raise HTTPException(status_code=500, detail="frontend/index.html পাওয়া যায়নি।")
    return FileResponse(FRONTEND, media_type="text/html; charset=utf-8")


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "time": now_text()}


@app.get("/api/status")
async def status(request: Request) -> dict[str, Any]:
    # পাসওয়ার্ড লাগবে কিনা frontend-কে জানতে হবে, তাই এই endpoint খোলা।
    # কিন্তু বিস্তারিত তথ্য শুধু পাসওয়ার্ড ঠিক থাকলেই দেওয়া হয়।
    password_ok = (not ADMIN_PASSWORD) or hmac.compare_digest(
        request.headers.get("x-admin-password", ""), ADMIN_PASSWORD
    )
    base: dict[str, Any] = {
        "ok": True,
        "time": now_text(),
        "password_required": bool(ADMIN_PASSWORD),
        "password_ok": password_ok,
        "admin_warning": "" if ADMIN_PASSWORD else "ADMIN_PASSWORD set করা নেই — ওয়েবসাইট পাসওয়ার্ড ছাড়া খোলা আছে।",
    }
    if not password_ok:
        return base
    base.update(
        {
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
    )
    return base


@app.get("/api/config")
async def get_config(request: Request) -> dict[str, Any]:
    require_admin(request)
    return public_config()


class ConfigIn(BaseModel):
    api_id: int | None = None
    api_hash: str = ""  # ফাঁকা থাকলে আগেরটাই থাকবে
    phone: str = ""
    bot: str = ""
    steps: list[Step] = Field(default_factory=list)
    has_header: bool = True


@app.post("/api/config")
async def save_config_endpoint(payload: ConfigIn, request: Request) -> dict[str, Any]:
    require_admin(request)
    if payload.api_id is not None:
        if payload.api_id <= 0:
            raise HTTPException(status_code=400, detail="API ID ঠিক নয়।")
        config["api_id"] = payload.api_id
    if payload.api_hash.strip():
        if len(payload.api_hash.strip()) < 16:
            raise HTTPException(status_code=400, detail="API hash অনেক ছোট মনে হচ্ছে।")
        config["api_hash"] = payload.api_hash.strip()
    if payload.phone.strip():
        config["phone"] = payload.phone.strip()
    config["bot"] = payload.bot.strip()
    config["steps"] = steps_as_dicts(payload.steps)
    config["has_header"] = payload.has_header
    save_config()
    errors, warnings = validate_workflow(config["bot"], config["steps"])
    return {"ok": True, "config": public_config(), "errors": errors, "warnings": warnings}


@app.post("/api/validate")
async def validate_endpoint(payload: Workflow, request: Request) -> dict[str, Any]:
    require_admin(request)
    steps = steps_as_dicts(payload.steps)
    errors, warnings = validate_workflow(payload.bot, steps)
    rows = data_rows_for(payload.has_header)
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
class SendCodeIn(BaseModel):
    api_id: int
    api_hash: str = ""  # আগে সেভ থাকলে ফাঁকা রাখা যাবে
    phone: str


@app.post("/api/telegram/send-code")
async def send_code(payload: SendCodeIn, request: Request) -> dict[str, Any]:
    global phone_code_hash, telegram_state, telegram_error, client
    require_admin(request)
    if payload.api_id <= 0:
        raise HTTPException(status_code=400, detail="API ID ঠিক নয়।")
    phone = payload.phone.strip()
    if not re.fullmatch(r"\+?[0-9\s\-()]{7,20}", phone):
        raise HTTPException(status_code=400, detail="ফোন নম্বর দেশের কোডসহ লেখো, যেমন +8801... বা +33...")
    api_hash = payload.api_hash.strip() or config.get("api_hash", "")
    if len(api_hash) < 16:
        raise HTTPException(status_code=400, detail="API hash দাও।")
    # API ID/hash বদলালে পুরোনো client বন্ধ করে নতুন করে বানাতে হবে
    if client is not None and (config.get("api_id") != payload.api_id or config.get("api_hash") != api_hash):
        try:
            await client.disconnect()
        except Exception:
            pass
        client = None
    config.update({"api_id": payload.api_id, "api_hash": api_hash, "phone": phone})
    save_config()
    async with client_lock:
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
        except HTTPException:
            raise
        except Exception as exc:
            telegram_state = "error"
            telegram_error = str(exc)
            raise HTTPException(status_code=400, detail=f"OTP পাঠানো যায়নি: {exc}") from exc


class VerifyIn(BaseModel):
    code: str = ""
    password: str = ""  # 2FA পাসওয়ার্ড, থাকলে


@app.post("/api/telegram/verify")
async def verify(payload: VerifyIn, request: Request) -> dict[str, Any]:
    global telegram_state, telegram_error
    require_admin(request)
    phone = config.get("phone", "")
    if not phone:
        raise HTTPException(status_code=400, detail="আগে ফোন নম্বর দিয়ে OTP পাঠাও।")
    async with client_lock:
        tg = await get_client()
        try:
            if telegram_state == "awaiting_2fa":
                if not payload.password:
                    raise HTTPException(status_code=400, detail="2FA পাসওয়ার্ড দাও।")
                await tg.sign_in(password=payload.password)
            else:
                code = payload.code.strip().replace(" ", "")
                if not code:
                    raise HTTPException(status_code=400, detail="OTP কোড দাও।")
                try:
                    await tg.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
                except SessionPasswordNeededError:
                    if payload.password:
                        await tg.sign_in(password=payload.password)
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
        except HTTPException:
            raise
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as exc:
            raise HTTPException(status_code=400, detail="OTP কোড ভুল বা মেয়াদ শেষ। আবার OTP পাঠাও।") from exc
        except Exception as exc:
            telegram_state = "error"
            telegram_error = str(exc)
            raise HTTPException(status_code=400, detail=f"লগইন হয়নি: {exc}") from exc


class LogoutIn(BaseModel):
    clear_credentials: bool = False


@app.post("/api/telegram/logout")
async def logout(payload: LogoutIn, request: Request) -> dict[str, Any]:
    global client, telegram_state, phone_code_hash
    require_admin(request)
    if run_state["running"]:
        raise HTTPException(status_code=400, detail="কাজ চলছে — আগে Stop করো, তারপর লগআউট করো।")
    async with client_lock:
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
        if payload.clear_credentials:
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


@app.post("/api/upload")
async def upload(
    request: Request,
    file: UploadFile = File(...),
    has_header: bool = Form(True),
) -> dict[str, Any]:
    global dataset
    require_admin(request)
    name = file.filename or "upload"
    lower = name.lower()
    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="ফাইল ২০ MB-এর বেশি বড়।")
    try:
        if lower.endswith(".csv"):
            rows = parse_csv(raw)
        elif lower.endswith(".xlsx"):
            rows = parse_xlsx(raw)
        elif lower.endswith(".xls"):
            raise HTTPException(status_code=400, detail="পুরোনো .xls ফাইল চলবে না — Excel থেকে .xlsx বা .csv করে আপলোড করো।")
        else:
            raise HTTPException(status_code=400, detail="শুধু .xlsx বা .csv ফাইল আপলোড করো।")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"ফাইল পড়া যায়নি: {exc}") from exc
    if not rows:
        raise HTTPException(status_code=400, detail="ফাইলে কোনো ডেটা পাওয়া যায়নি।")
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


@app.get("/api/dataset")
async def get_dataset(request: Request) -> dict[str, Any]:
    require_admin(request)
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
            "sent": 0,
            "error": "",
        }
    )
    handler = None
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
            add_log(f"বটের রিপ্লাই: {text[:300]}")

        handler = on_reply
        tg.add_event_handler(handler, events.NewMessage(from_users=entity))
        add_log(f"কাজ শুরু: বট {bot}, মোট {len(rows)}টি সারি, প্রতি সারিতে {len(steps)}টি মেসেজ।")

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
                    message = str(step.get("text", "")).strip()
                else:
                    column = int(step.get("column", 0))
                    value = row[column] if column < len(row) else ""
                    message = str(step.get("template", "{value}")).replace("{value}", str(value))
                if not message.strip():
                    add_log(f"{row_index} সারি, {step_index} ধাপ: পাঠানোর মতো কিছু নেই, বাদ দেওয়া হলো।", "warning")
                    continue
                while True:
                    try:
                        await tg.send_message(entity, message)
                        break
                    except FloodWaitError as exc:
                        add_log(f"Telegram অপেক্ষা করতে বলেছে: {exc.seconds} সেকেন্ড।", "warning")
                        await interruptible_sleep(exc.seconds)
                        if stop_requested:
                            break
                if stop_requested:
                    break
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
                await interruptible_sleep(float(step.get("wait", 0)))
        if not stop_requested and reply_wait > 0:
            add_log(f"শেষ রিপ্লাইয়ের জন্য {reply_wait:g} সেকেন্ড অপেক্ষা করা হচ্ছে…")
            await interruptible_sleep(reply_wait)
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
        run_state.update({"running": False, "finished_at": now_text(), "current_row": None})
        run_context.update({"row": None, "step": None})


class RunIn(Workflow):
    reply_wait: float = 5


@app.post("/api/run")
async def start_run(payload: RunIn, request: Request) -> dict[str, Any]:
    global run_task, stop_requested
    require_admin(request)
    if run_state["running"]:
        raise HTTPException(status_code=400, detail="কাজ আগেই চলছে।")
    steps = steps_as_dicts(payload.steps)
    errors, _warnings = validate_workflow(payload.bot, steps)
    if errors:
        raise HTTPException(status_code=400, detail=" ".join(errors))
    if not data_rows_for(payload.has_header):
        raise HTTPException(status_code=400, detail="আগে Excel/CSV ফাইল আপলোড করো।")
    if not await refresh_telegram_state():
        raise HTTPException(status_code=400, detail="Telegram লগইন করা নেই। আগে লগইন করো।")
    config.update({"bot": payload.bot.strip(), "steps": steps, "has_header": payload.has_header})
    save_config()
    stop_requested = False
    run_task = asyncio.create_task(
        run_workflow(payload.bot.strip(), steps, payload.has_header, max(0.0, min(payload.reply_wait, 300)))
    )
    return {"ok": True, "message": "কাজ শুরু হয়েছে।", "run": run_state}


@app.post("/api/run/stop")
async def stop_run(request: Request) -> dict[str, Any]:
    global stop_requested
    require_admin(request)
    stop_requested = True
    add_log("Stop চাপা হয়েছে — চলতি অপেক্ষা শেষ হলেই থামবে।", "warning")
    return {"ok": True, "message": "থামানোর নির্দেশ দেওয়া হয়েছে।", "run": run_state}


@app.get("/api/logs")
async def get_logs(request: Request, since: int = 0) -> dict[str, Any]:
    require_admin(request)
    return {
        "ok": True,
        "logs": [entry for entry in logs if entry["id"] > since],
        "run": run_state,
        "telegram_state": telegram_state,
        "results_count": len(results),
    }


@app.post("/api/results/clear")
async def clear_results(request: Request) -> dict[str, Any]:
    require_admin(request)
    if run_state["running"]:
        raise HTTPException(status_code=400, detail="কাজ চলছে — আগে Stop করো।")
    results.clear()
    save_results()
    return {"ok": True, "message": "আগের রেজাল্ট মুছে ফেলা হয়েছে।"}


@app.get("/api/results/download")
async def download_results(request: Request, format: str = "txt") -> PlainTextResponse:
    require_admin(request)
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
        return PlainTextResponse(
            buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="telegram-results-{stamp}.csv"'},
        )
    lines = []
    for entry in results:
        date = entry.get("date", "")
        if entry.get("type") == "reply":
            lines.append(f"{entry.get('reply', '')} | {date}")
        else:
            lines.append(f"{entry.get('sent', '')} | {date}")
    return PlainTextResponse(
        "\n".join(lines) + ("\n" if lines else ""),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="telegram-results-{stamp}.txt"'},
    )


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"ok": False, "detail": exc.detail})
