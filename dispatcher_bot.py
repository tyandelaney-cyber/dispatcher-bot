import os
import io
import re
import json
import logging
import mimetypes
import html
import asyncio
import time
import random
import httpx
from google import genai
from google.genai import types
from telegram import Update, LinkPreviewOptions
from urllib.parse import quote_plus
from telegram.ext import Application, CommandHandler, MessageHandler, ConversationHandler, filters

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_KEY = os.environ.get("GEMINI_KEY")
GOOGLE_MAPS_KEY = os.environ.get("GOOGLE_MAPS_KEY")
BOT_PASSWORD = os.environ.get("BOT_PASSWORD")  # Fly.io Secrets
AUTH_FILE = os.environ.get("AUTH_FILE", "authorized_users.json")

WAITING_LOCATION = 1

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

GEMINI_TIMEOUT = 45  # seconds per request
TOTAL_DEADLINE = 100  # max seconds for one user request across all models
client = genai.Client(
    api_key=GEMINI_KEY,
    http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT * 1000),
)
MODEL_NAME = os.environ.get("MODEL_NAME", "gemini-3.1-flash-lite")
model = MODEL_NAME
chat_model = MODEL_NAME

FALLBACK_MODELS = [
    m.strip() for m in os.environ.get(
        "FALLBACK_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite"
    ).split(",") if m.strip()
]
MAX_RETRIES = 2  # per model
BASE_DELAY = 3  # seconds

# --- Authentication -------------------------------------------------------
def _load_authorized():
    try:
        with open(AUTH_FILE, "r") as f:
            return set(json.load(f))
    except Exception:
        return set()


def _save_authorized():
    try:
        with open(AUTH_FILE, "w") as f:
            json.dump(sorted(AUTHORIZED_USERS), f)
    except Exception:
        logger.warning("Could not save authorized users file")


AUTHORIZED_USERS = _load_authorized()
for _uid in os.environ.get("AUTHORIZED_IDS", "").split(","):
    if _uid.strip().isdigit():
        AUTHORIZED_USERS.add(int(_uid.strip()))


def is_authorized(user_id):
    return user_id in AUTHORIZED_USERS


async def request_password(update):
    await update.message.reply_text("🔒 This bot is protected.\nPlease enter the password:")


async def handle_password_attempt(update, context):
    if not update.message:
        return
    text = (update.message.text or "").strip()
    if not text:
        await request_password(update)
        return
    if BOT_PASSWORD and text == BOT_PASSWORD:
        AUTHORIZED_USERS.add(update.effective_user.id)
        _save_authorized()
        # delete the message so the password does not stay in chat
        try:
            await update.message.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="✅ Password correct! You can now use the bot.\n\nSend /start.",
        )
    else:
        await update.message.reply_text("❌ Wrong password. Try again:")


def require_auth(handler_func):
    async def wrapped(update, context, *args, **kwargs):
        user = update.effective_user
        if user is None or not is_authorized(user.id):
            await handle_password_attempt(update, context)
            return ConversationHandler.END
        return await handler_func(update, context, *args, **kwargs)
    return wrapped

# ---------------------------------------------------------------------------


def _is_rate_limit_error(exc):
    msg = str(exc)
    return (
        "429" in msg
        or "503" in msg
        or "UNAVAILABLE" in msg
        or "quota" in msg.lower()
        or ("rate" in msg.lower() and "limit" in msg.lower())
    )


def _extract_retry_delay(exc):
    match = re.search(r"retry_delay\s*\{\s*seconds:\s*(\d+)", str(exc))
    if match:
        return int(match.group(1))
    match = re.search(r"retry in ([\d.]+)s", str(exc), re.IGNORECASE)
    if match:
        return float(match.group(1))
    return None


async def generate_with_retry(model_name, contents):
    """Tries the primary model, then fallback models if it is overloaded/unavailable."""
    candidates = [model_name] + [m for m in FALLBACK_MODELS if m != model_name]
    last_exc = None
    deadline = time.monotonic() + TOTAL_DEADLINE
    for current in candidates:
        if time.monotonic() > deadline:
            break
        for attempt in range(MAX_RETRIES):
            if time.monotonic() > deadline:
                break
            t0 = time.monotonic()
            logger.info("Gemini call start (model=%s, attempt %s/%s)", current, attempt + 1, MAX_RETRIES)
            try:
                resp = await asyncio.wait_for(
                    asyncio.to_thread(
                        client.models.generate_content, model=current, contents=contents
                    ),
                    timeout=GEMINI_TIMEOUT + 10,
                )
                logger.info("Gemini call done in %.1fs (model=%s)", time.monotonic() - t0, current)
                return resp
            except asyncio.TimeoutError as e:
                last_exc = e
                logger.warning("Gemini timeout after %.0fs (model=%s)", time.monotonic() - t0, current)
                break  # next model
            except Exception as e:
                last_exc = e
                msg = str(e)
                logger.warning("Gemini error (model=%s) after %.1fs: %s", current, time.monotonic() - t0, msg[:300])
                if "404" in msg or "NOT_FOUND" in msg:
                    break  # wrong model name -> next model
                if not _is_rate_limit_error(e):
                    raise
                if attempt < MAX_RETRIES - 1:
                    suggested = _extract_retry_delay(e)
                    delay = min(suggested if suggested is not None else BASE_DELAY, 8) + random.uniform(0, 1)
                    await asyncio.sleep(delay)
        logger.warning("Switching away from model %s", current)
    raise RuntimeError("Gemini is busy or not responding. Please resend in 1 minute.")


def parse_json_response(text):
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"```$", "", raw).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            return json.loads(raw[start:end + 1])
        raise


EXTRACT_PROMPT = """You are a freight dispatcher assistant.
Analyze this load/rate confirmation and return ONLY a valid JSON object, no explanation, no markdown, no backticks.
JSON format:
{
  "broker": "broker company name only",
  "load_number": "load number",
  "equipment": "equipment type",
  "weight": "total weight with unit",
  "rate": "total rate e.g. $2,500.00",
  "rate_per_mile": "rate per mile e.g. $3.38/mile or empty string",
  "miles": "total trip miles if shown in the document (number only), else empty string",
  "instructions": {
    "inspections": ["short English bullets: inspections, trailer photos, check-in/check-out, tracking proof"],
    "equipment": ["short English bullets: PPE/vests, straps, padlock, E-track, dress code, trailer condition"],
    "delays": ["short English bullets: when/how to notify about delays, tracking/update rules"],
    "penalties": ["short English bullets: deductions and fines WITH amounts"],
    "rules": ["short English bullets: contact restrictions, facility/safety rules, other do/don't"],
    "trailer": ["short English bullets: trailer return / drop rules and fees"]
  },
  "pickups": [
    {
      "number": 1,
      "facility": "facility name or empty string",
      "address_line1": "street address only e.g. 14901 N Beach St",
      "address_line2": "city, state, zip e.g. Fort Worth, TX, 76177",
      "date": "MM/DD/YYYY",
      "time": "time or ASAP",
      "instruction": "LIVE LOAD or DROP or empty",
      "commodity": "commodity description or empty",
      "vrid": "VRID number if shown in document, else empty string",
      "pu_number": "PU number/reference if shown in document, else empty string",
      "bol": "BOL number if shown in document, else empty string",
      "appt": "appointment number/confirmation number if shown in document, else empty string",
      "po": "PO number if shown in document, else empty string",
      "other_refs": []
    }
  ],
  "deliveries": [
    {
      "number": 1,
      "facility": "facility name or empty string",
      "address_line1": "street address only e.g. 124 Davis St",
      "address_line2": "city, state, zip e.g. Portland, TN, 37148",
      "date": "MM/DD/YYYY",
      "time": "time or ASAP",
      "instruction": "LIVE UNLOAD or DROP or empty",
      "commodity": "commodity description or empty",
      "vrid": "VRID number if shown in document, else empty string",
      "pu_number": "PU number/reference if shown in document, else empty string",
      "bol": "BOL number if shown in document, else empty string",
      "appt": "appointment number/confirmation number if shown in document, else empty string",
      "po": "PO number if shown in document, else empty string",
      "other_refs": []
    }
  ]
}
Rules:
- Include ALL pickup and delivery stops
- facility: location name/code
- address_line1: street only
- address_line2: city, state, zip
- date: always format as MM/DD/YYYY with a 4-digit year
- time: copy the appointment/arrival time EXACTLY as written in the document for that specific stop, character for character, including ranges, AM/PM and timezone (e.g. "7PM", "0900-1100", "09:00 - 11:00 CST"). Do NOT reformat, convert, round or shorten it. Look carefully in the whole document (stop details, appointment, window, schedule tables) for each stop's time; every stop, including deliveries, normally has one. Leave it empty ONLY if the document truly shows no time for that stop.
- instruction/commodity: empty string if not shown in the document
- vrid/pu_number/bol/appt/po: only fill in if explicitly shown in the document for that specific stop; otherwise return an empty string. Do not guess or invent values.
- instructions: ONLY what the DRIVER must do or have while moving the load. Each bullet max 14 words, plain English, include amounts/numbers. Empty list for a category with nothing in the document. Do NOT include paperwork, invoicing, BOL/POD emailing or deadlines, payment terms, legal boilerplate, insurance/indemnity text, or damage cost schedules.
- other_refs: any other reference numbers shown for that stop that are not already in vrid/pu_number/bol/appt/po, as "LABEL: value" strings (e.g. "Order #: 123", "Shipment ID: ABC", "Confirmation: XYZ"). Look for labels such as PO, P.O., PU, Pickup #, Pick-up number, Ref, Reference, BOL, Appointment, Appt, Confirmation, Order, Shipment, Seal, Trailer. Empty list if none.
- Return ONLY the JSON, nothing else"""

EDIT_PROMPT = """You are a freight dispatcher assistant helping edit load data.
Below is the CURRENT load data as JSON, followed by an instruction from the dispatcher
asking to change something about it (e.g. "change DO time to 3:00 PM", "PU 1 sanasini ertaga qo'y").

Decide:
1. If the dispatcher's message is clearly asking to CHANGE/EDIT/UPDATE/CORRECT something in the load data
   (times, dates, addresses, facility names, broker, load number, equipment, weight, rate, instructions,
   commodity, VRID/PU#/BOL#/Appt#/PO#, etc.), apply the change(s) to the JSON and return ONLY the updated
   JSON object, with the EXACT same structure/fields as the input, no explanation, no markdown, no backticks.
2. If the message is NOT an edit request (it's a question, comment, or unrelated chat), return ONLY this
   exact JSON: {{"__not_an_edit__": true}}

Only change the field(s) the dispatcher actually asked about. Keep every other field exactly as it was.
If the dispatcher refers to "DO" they mean a delivery stop; "PU" means a pickup stop. If they don't specify
a stop number and there is only one pickup or one delivery, apply it to that one. If there are multiple and
it's ambiguous which one, make your best reasonable guess based on the message.

CURRENT LOAD DATA:
{load_data}

DISPATCHER MESSAGE:
{user_text}

Return ONLY the JSON object described above, nothing else."""


def get_mime(filename):
    mime, _ = mimetypes.guess_type(filename)
    return mime or "application/octet-stream"


def _esc(value):
    return html.escape(str(value), quote=False)


def _ref_lines(stop):
    fields = [
        ("VRID#", stop.get("vrid", "")),
        ("PU#:", stop.get("pu_number", "")),
        ("BOL#", stop.get("bol", "")),
        ("Appt#", stop.get("appt", "")),
        ("PO#", stop.get("po", "")),
    ]
    return [f"❕{label} {_esc(value)}" for label, value in fields if value]


def _stop_block(lines, stop, header):
    lines.append("")
    lines.append(header)
    if stop.get("facility"):
        lines.append(_esc(stop["facility"]))
    if stop.get("address_line1"):
        lines.append(_esc(stop["address_line1"]))
    if stop.get("address_line2"):
        lines.append(_esc(stop["address_line2"]))
    lines.append(f"📅Date: {_esc(stop.get('date', ''))}")
    lines.append(f"🕔Time : {_esc(stop.get('time', ''))}")
    code_lines = []
    if stop.get("instruction"):
        code_lines.append(f"🚛 Instruction:{_esc(stop['instruction'])}")
    if stop.get("commodity"):
        code_lines.append(f"📤Commodity: {_esc(stop['commodity'])}")
    code_lines.extend(_ref_lines(stop))
    if code_lines:
        lines.append(f"<code>{chr(10).join(code_lines)}</code>")


def build_group_message(load_data, empty_miles, loaded_miles):
    lines = []
    lines.append(f"📌Broker:  {_esc(load_data.get('broker', ''))}")
    lines.append("Al Amin Express Inc")
    lines.append(f"Load:    {_esc(load_data.get('load_number', ''))}")

    for pu in load_data.get("pickups", []):
        _stop_block(lines, pu, f"🟢PU {pu.get('number', '')} :")

    for do_ in load_data.get("deliveries", []):
        _stop_block(lines, do_, f"🔴DO {do_.get('number', '')}:")

    lines.append("")
    lines.append(f"Empty :  {empty_miles} mile")
    lines.append(f"Loaded :  {loaded_miles} mile")

    lines.append("")
    lines.append("❌MUST SEND TRAILER PICTURES, TRAILER REGISTRATION PAPER, TRAILER REGISTRATION PAPER, TO THE GROUP AND WAIT FOR THE GOOD TO GO CONFIRMATION BY THE ONLY DISPATCHER/UPDATER.")
    lines.append("DO NOT DEPART WITHOUT CONFIRMATION!!!")
    lines.append("")
    lines.append("❌LATE PICKUP $500 DEDUCTION!!!")
    lines.append("")
    lines.append("❌LATE DELIVERY $700 DEDUCTION!!!")
    lines.append("")
    lines.append("❌MUST USE AMAZON RELAY")

    return "\n".join(lines)


# --- NEW LOAD format (driverga yuboriladigan) -----------------------------
CARRIER_NAME = "AL-AMIN EXPRESS INC"
CARRIER_MC = "1388474"

_TIME_RE = re.compile(r"\b(\d{1,2}):?(\d{2})?(?:\s*([AaPp][Mm]))?\b")


def _norm_time(raw):
    """'7PM' -> '19:00', '0900-1100' -> '09:00-11:00', '09:00 - 11:00 CST' -> '09:00 - 11:00 CST'."""
    raw = (raw or "").strip()
    if not raw:
        return ""

    def conv(m):
        h, mi, ap = m.group(1), m.group(2), m.group(3)
        if mi is None and ap is None:
            return m.group(0)
        h = int(h)
        mi = int(mi or 0)
        if ap:
            h = h % 12 + (12 if ap.lower() == "pm" else 0)
        if h > 23 or mi > 59:
            return m.group(0)
        return f"{h:02d}:{mi:02d}"

    return _TIME_RE.sub(conv, raw)


def _short_date(raw):
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{2,4})\s*$", raw or "")
    if not m:
        return (raw or "").strip()
    mo, d, y = m.groups()
    return f"{int(mo):02d}/{int(d):02d}/{y[-2:]}"


def _to_number(raw):
    m = re.search(r"[\d,]*\.?\d+", str(raw or "").replace(" ", ""))
    if not m:
        return 0.0
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return 0.0


def _full_addr(stop):
    l1 = (stop.get("address_line1") or "").strip()
    l2 = (stop.get("address_line2") or "").strip()
    return f"{l1}, {l2}".strip(", ").upper()


def _maps_search(addr):
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(addr)


def _maps_route(addrs):
    url = ("https://www.google.com/maps/dir/?api=1&origin=" + quote_plus(addrs[0])
           + "&destination=" + quote_plus(addrs[-1]))
    if len(addrs) > 2:
        url += "&waypoints=" + quote_plus("|".join(addrs[1:-1]))
    return url


def _h(x):
    return html.escape(str(x or ""), quote=True)


_REF_LABELS = [
    ("pu_number", "PU#"),
    ("po", "PO#"),
    ("bol", "BOL#"),
    ("appt", "Appt#"),
    ("vrid", "VRID#"),
]

INSTRUCTION_SECTIONS = [
    ("inspections", "🔍 Inspections and Check-in"),
    ("equipment", "🦺 Equipment and Dress code"),
    ("delays", "⏱ Delays and Updates"),
    ("penalties", "💸 Penalties"),
    ("rules", "🚫 Rules"),
    ("trailer", "🚛 Trailer"),
]


def _stop_refs(stop, skip_pu=""):
    out = []
    for key, label in _REF_LABELS:
        val = str(stop.get(key) or "").strip()
        if not val:
            continue
        if key == "pu_number" and val == skip_pu:
            continue  # already shown in the header
        out.append(f"🔖 {label} <code>{_h(val)}</code>")
    for ref in stop.get("other_refs") or []:
        ref = str(ref or "").strip()
        if ref:
            out.append(f"🔖 {_h(ref)}")
    return out


def build_instructions_block(load_data, max_chars=1800):
    ins = load_data.get("instructions")
    if not isinstance(ins, dict):
        # old-style plain text fallback
        txt = (load_data.get("requirements") or "").strip()
        if not txt:
            return ""
        return ("📋 <b>DRIVER INSTRUCTIONS — tap to open</b>\n"
                f"<blockquote expandable>{_h(txt[:max_chars])}</blockquote>")
    parts = []
    for key, title in INSTRUCTION_SECTIONS:
        items = [str(i).strip() for i in (ins.get(key) or []) if str(i).strip()][:6]
        if items:
            body = "\n".join("• " + _h(i[:160]) for i in items)
            parts.append(f"<b>{title}</b>\n{body}")
    while parts and len("\n\n".join(parts)) > max_chars:
        parts.pop()
    if not parts:
        return ""
    return ("📋 <b>DRIVER INSTRUCTIONS — tap to open</b>\n"
            "<blockquote expandable>" + "\n\n".join(parts) + "</blockquote>")


def build_message(load_data, empty_miles, loaded_miles, include_instructions=True):
    pickups = load_data.get("pickups", []) or []
    deliveries = load_data.get("deliveries", []) or []
    stops = [("PU", s) for s in pickups] + [("DO", s) for s in deliveries]
    addrs = [_full_addr(s) for _, s in stops if _full_addr(s)]

    pay = _to_number(load_data.get("rate"))
    miles = _to_number(load_data.get("miles")) or float(loaded_miles or 0)
    rpm = f"${pay / miles:.2f}/mi" if pay and miles else "N/A"
    pu_num = next((p.get("pu_number") for p in pickups if p.get("pu_number")), "")
    route = _maps_route(addrs) if len(addrs) >= 2 else None

    L = []
    L.append(f"📦 <b>NEW LOAD</b> • 🔖 REF: <code>{_h(load_data.get('load_number'))}</code>")
    L.append(f"🚛 Carrier: <code>{CARRIER_NAME}</code> • MC <code>{CARRIER_MC}</code>")
    L.append(f"🤝 Broker: {_h(load_data.get('broker'))}")
    if pu_num:
        L.append(f"PU# <code>{_h(pu_num)}</code>")
    L.append("")
    pay_icon = f'<a href="{_h(route)}">💰</a>' if route else "💰"
    L.append(f"{pay_icon} PAY: ${pay:,.0f}" if pay else f"{pay_icon} PAY: N/A")
    L.append(f"📉 RPM: {rpm}")
    L.append(f"🚚 Miles: {miles:,.0f}")
    if empty_miles:
        L.append(f"📍 Deadhead: {empty_miles:,.0f} mi")
    if route:
        L.append(f'🗺 <a href="{_h(route)}">Open full route</a>')

    for kind, s in stops:
        L.append("")
        L.append("🛻 Pickup" if kind == "PU" else "🏁 Delivery")
        L.append(f"📅 {_h(_short_date(s.get('date')))} @ {_h(_norm_time(s.get('time')))}")
        L.extend(_stop_refs(s, skip_pu=str(pu_num or "")))
        place = (s.get("facility") or "").strip().upper()
        if not place:
            place = re.split(r",", s.get("address_line2") or "")[0].strip().upper()
        instr = (s.get("instruction") or "").strip().upper()
        if place:
            L.append(f"🏠 {_h(place)}" + (f" ({_h(instr)})" if instr else ""))
        l1 = (s.get("address_line1") or "").strip().upper()
        l2 = (s.get("address_line2") or "").replace(",", "").strip().upper()
        L.append("")
        L.append(f"<pre>{_h(l1)}\n{_h(l2)}</pre>")
        L.append("")
        a = _full_addr(s)
        if a:
            L.append(f'👉 <a href="{_h(_maps_search(a))}">GOOGLE MAP</a>')

    commodity = next((s.get("commodity") for _, s in stops if s.get("commodity")), "")
    weight = re.sub(r"[^\d.]", "", str(load_data.get("weight") or "").replace(",", ""))
    specs = []
    if weight:
        specs.append(f"• ⚖️ <code>{_h(weight)}</code>")
    if load_data.get("equipment"):
        specs.append(f"• 🚛 {_h(str(load_data['equipment']).upper())}")
    if commodity:
        specs.append(f"• 📦 {_h(str(commodity).upper())}")
    if specs:
        L.append("")
        L.append("📦 <b>Load Specs</b>")
        L.extend(specs)

    if include_instructions:
        block = build_instructions_block(load_data)
        if block:
            L.append("")
            L.append(block)

    return "\n".join(L)


def build_dispatcher_note(load_data, empty_miles, loaded_miles):
    pay = _to_number(load_data.get("rate"))
    miles = _to_number(load_data.get("miles")) or float(loaded_miles or 0)
    parts = [f"📍 Deadhead: {empty_miles} mi", f"Loaded: {loaded_miles} mi"]
    total = (empty_miles or 0) + (loaded_miles or 0)
    if pay and total:
        parts.append(f"RPM (with deadhead): ${pay / total:.2f}/mi")
    return " • ".join(parts)


async def send_load(message, load_data, empty_miles, loaded_miles):
    opts = LinkPreviewOptions(is_disabled=True)
    text = build_message(load_data, empty_miles, loaded_miles)
    if len(text) <= 4000:
        await message.reply_text(text, parse_mode="HTML", link_preview_options=opts)
    else:
        await message.reply_text(
            build_message(load_data, empty_miles, loaded_miles, include_instructions=False),
            parse_mode="HTML", link_preview_options=opts)
        block = build_instructions_block(load_data, max_chars=3500)
        if block:
            await message.reply_text(block, parse_mode="HTML", link_preview_options=opts)
    await message.reply_text(build_dispatcher_note(load_data, empty_miles, loaded_miles))


async def _routes_api_miles(http, origin, destination):
    r = await http.post(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        headers={
            "X-Goog-Api-Key": GOOGLE_MAPS_KEY or "",
            "X-Goog-FieldMask": "routes.distanceMeters",
            "Content-Type": "application/json",
        },
        json={
            "origin": {"address": origin},
            "destination": {"address": destination},
            "travelMode": "DRIVE",
            "units": "IMPERIAL",
        },
    )
    data = r.json()
    if r.status_code != 200:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        raise RuntimeError("Routes API %s: %s" % (r.status_code, err.get("message", r.text[:200])))
    routes = data.get("routes") or []
    if not routes:
        raise RuntimeError("Routes API: route not found")
    return round(routes[0]["distanceMeters"] / 1609.344)


async def _distance_matrix_miles(http, origin, destination):
    r = await http.get(
        "https://maps.googleapis.com/maps/api/distancematrix/json",
        params={
            "origins": origin,
            "destinations": destination,
            "units": "imperial",
            "key": GOOGLE_MAPS_KEY,
        },
    )
    data = r.json()
    if data.get("status") != "OK":
        raise RuntimeError("Distance Matrix %s: %s" % (data.get("status"), data.get("error_message", "")))
    element = data["rows"][0]["elements"][0]
    if element.get("status") != "OK":
        raise RuntimeError("Distance Matrix element: %s" % element.get("status"))
    return round(element["distance"]["value"] / 1609.344)


async def get_distance_miles(origin, destination):
    """Returns (miles, error). error is None on success."""
    if not GOOGLE_MAPS_KEY:
        return 0, "GOOGLE_MAPS_KEY secret is not set"
    errors = []
    async with httpx.AsyncClient(timeout=15) as http:
        for fn in (_routes_api_miles, _distance_matrix_miles):
            try:
                return await fn(http, origin, destination), None
            except Exception as e:
                errors.append(str(e))
                logger.warning("Distance error (%s -> %s): %s", origin, destination, e)
    return 0, " | ".join(errors)


async def calculate_miles(current_location, load_data):
    """Returns (empty, loaded, errors)."""
    all_stops = []
    for pu in load_data.get("pickups", []):
        all_stops.append(pu.get("address_line1", "") + ", " + pu.get("address_line2", ""))
    for do_ in load_data.get("deliveries", []):
        all_stops.append(do_.get("address_line1", "") + ", " + do_.get("address_line2", ""))
    if not all_stops:
        return 0, 0, []
    tasks = [get_distance_miles(current_location, all_stops[0])]
    tasks += [get_distance_miles(all_stops[i], all_stops[i + 1]) for i in range(len(all_stops) - 1)]
    results = await asyncio.gather(*tasks)
    errors = [err for _, err in results if err]
    empty = results[0][0]
    loaded = sum(m for m, _ in results[1:])
    return empty, loaded, errors


async def _warn_if_errors(message, errors):
    if errors:
        await message.reply_text("⚠️ Miles could not be fully calculated:\n" + errors[0][:300])


def _read_docx(file_bytes):
    import docx as _docx
    doc = _docx.Document(io.BytesIO(file_bytes))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            parts.append("\t".join(c.text.strip() for c in row.cells))
    return "\n".join(parts)


def _read_xlsx(file_bytes):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    rows = []
    for sheet in wb.worksheets:
        rows.append("=== " + sheet.title + " ===")
        for row in sheet.iter_rows(values_only=True):
            rows.append("\t".join(str(c) if c is not None else "" for c in row))
    return "\n".join(rows)


async def extract_load_data(file_bytes, filename, caption=""):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    mime = get_mime(filename)

    if mime.startswith("image/"):
        part = types.Part.from_bytes(data=file_bytes, mime_type=mime)
        response = await generate_with_retry(model, [EXTRACT_PROMPT, part])
    elif mime == "application/pdf" or ext == "pdf":
        part = types.Part.from_bytes(data=file_bytes, mime_type="application/pdf")
        response = await generate_with_retry(model, [EXTRACT_PROMPT, part])
    elif ext == "docx":
        try:
            text = _read_docx(file_bytes)
        except Exception as e:
            text = "[Could not parse: " + str(e) + "]"
        response = await generate_with_retry(model, EXTRACT_PROMPT + "\n\nDocument content:\n" + text[:12000])
    elif ext == "doc":
        raise ValueError("Old .doc format is not supported. Please send .docx or PDF.")
    elif ext in ("xlsx", "xlsm"):
        try:
            text = _read_xlsx(file_bytes)
        except Exception as e:
            text = "[Could not parse: " + str(e) + "]"
        response = await generate_with_retry(model, EXTRACT_PROMPT + "\n\nSpreadsheet content:\n" + text[:12000])
    elif ext == "xls":
        raise ValueError("Old .xls format is not supported. Please send .xlsx, CSV or PDF.")
    elif ext == "csv":
        text = file_bytes.decode("utf-8", errors="replace")[:12000]
        response = await generate_with_retry(model, EXTRACT_PROMPT + "\n\nSpreadsheet content:\n" + text)
    else:
        text = file_bytes.decode("utf-8", errors="replace")[:12000]
        response = await generate_with_retry(model, EXTRACT_PROMPT + "\n\nFile content:\n" + text)

    return parse_json_response(response.text)


@require_auth
async def start(update, context):
    await update.message.reply_text(
        "👋 Dispatcher Bot ready!\n\n"
        "Send me a load confirmation (photo, PDF, Word, Excel) and I'll format it.\n"
        "I'll also ask your current location to calculate empty & loaded miles.\n\n"
        "/help for more info."
    )
    return ConversationHandler.END


@require_auth
async def help_cmd(update, context):
    await update.message.reply_text(
        "📌 Send any load/rate confirmation:\n"
        "🖼 Photo / screenshot\n"
        "📋 PDF\n"
        "📄 Word (.docx)\n"
        "📊 Excel (.xlsx) / CSV\n\n"
        "The bot will:\n"
        "1️⃣ Extract all load info\n"
        "2️⃣ Ask your current location\n"
        "3️⃣ Calculate empty & loaded miles\n"
        "4️⃣ Send formatted dispatcher message\n\n"
        "/group — get the last load in the old group format\n"
        "/cancel to cancel current operation"
    )
    return ConversationHandler.END


@require_auth
async def receive_file(update, context):
    msg = update.message
    caption = msg.caption or ""
    await msg.reply_text("⏳ Reading document...")
    try:
        if msg.document:
            f = await msg.document.get_file()
            file_bytes = bytes(await f.download_as_bytearray())
            filename = msg.document.file_name or "file"
        else:
            f = await msg.photo[-1].get_file()
            file_bytes = bytes(await f.download_as_bytearray())
            filename = "photo.jpg"

        load_data = await extract_load_data(file_bytes, filename, caption)
        context.user_data.clear()
        context.user_data["load_data"] = load_data

        pu_count = len(load_data.get("pickups", []))
        do_count = len(load_data.get("deliveries", []))
        await msg.reply_text(
            "✅ Found: " + str(pu_count) + " pickup(s), " + str(do_count) + " delivery stop(s)\n\n"
            "📍 What's your current location?\n"
            "(Type city name or full address, e.g. 'Dallas, TX')"
        )
        return WAITING_LOCATION
    except Exception as e:
        logger.exception("File processing error")
        await msg.reply_text("❌ Error reading file: " + str(e))
        return ConversationHandler.END


@require_auth
async def receive_location(update, context):
    current_location = update.message.text.strip()
    load_data = context.user_data.get("load_data", {})
    await update.message.reply_text("🗺 Calculating miles...")
    try:
        empty_miles, loaded_miles, errors = await calculate_miles(current_location, load_data)
        await send_load(update.message, load_data, empty_miles, loaded_miles)
        await _warn_if_errors(update.message, errors)
        context.user_data["current_location"] = current_location
        context.user_data["empty_miles"] = empty_miles
        context.user_data["loaded_miles"] = loaded_miles
    except Exception as e:
        logger.exception("Miles calculation error")
        await update.message.reply_text("❌ Error: " + str(e))
        context.user_data.clear()
    return ConversationHandler.END


@require_auth
async def group_cmd(update, context):
    load_data = context.user_data.get("load_data")
    if not load_data:
        await update.message.reply_text("Send a rate confirmation first.")
        return ConversationHandler.END
    msg = build_group_message(
        load_data,
        context.user_data.get("empty_miles", 0),
        context.user_data.get("loaded_miles", 0),
    )
    await update.message.reply_text(msg, parse_mode="HTML")
    return ConversationHandler.END


@require_auth
async def cancel(update, context):
    context.user_data.clear()
    await update.message.reply_text("❌ Cancelled. Send a new load document whenever you're ready.")
    return ConversationHandler.END


def _addresses_changed(old_data, new_data):
    def addr_set(data):
        addrs = []
        for pu in data.get("pickups", []):
            addrs.append((pu.get("address_line1", ""), pu.get("address_line2", "")))
        for do_ in data.get("deliveries", []):
            addrs.append((do_.get("address_line1", ""), do_.get("address_line2", "")))
        return addrs
    return addr_set(old_data) != addr_set(new_data)


async def edit_load_data(load_data, user_text):
    prompt = EDIT_PROMPT.format(
        load_data=json.dumps(load_data, ensure_ascii=False),
        user_text=user_text,
    )
    response = await generate_with_retry(model, prompt)
    parsed = parse_json_response(response.text)
    if isinstance(parsed, dict) and parsed.get("__not_an_edit__"):
        return None, False
    return parsed, True


@require_auth
async def chat_fallback(update, context):
    if not update.message or not update.message.text:
        return
    user_text = update.message.text.strip()
    if not user_text:
        return

    load_data = context.user_data.get("load_data")

    try:
        if load_data:
            updated_data, was_edit = await edit_load_data(load_data, user_text)
            if was_edit:
                context.user_data["load_data"] = updated_data

                if _addresses_changed(load_data, updated_data) and context.user_data.get("current_location"):
                    await update.message.reply_text("🗺 Address changed — recalculating miles...")
                    empty_miles, loaded_miles, errors = await calculate_miles(
                        context.user_data["current_location"], updated_data
                    )
                    await _warn_if_errors(update.message, errors)
                    context.user_data["empty_miles"] = empty_miles
                    context.user_data["loaded_miles"] = loaded_miles
                else:
                    empty_miles = context.user_data.get("empty_miles", 0)
                    loaded_miles = context.user_data.get("loaded_miles", 0)

                await update.message.reply_text("✅ Updated:")
                await send_load(update.message, updated_data, empty_miles, loaded_miles)
                return

            prompt = (
                "You are a helpful assistant for a freight dispatcher. "
                "The dispatcher is currently working on this load (JSON context):\n"
                + json.dumps(load_data, ensure_ascii=False)
                + "\n\nAnswer the dispatcher's question or message naturally and helpfully, "
                "using the load context above when relevant:\n\n" + user_text
            )
        else:
            prompt = (
                "You are a helpful, friendly assistant chatting with a freight dispatcher. "
                "Answer naturally and helpfully:\n\n" + user_text
            )

        response = await generate_with_retry(chat_model, prompt)
        reply = response.text.strip() if response.text else "🤔 I couldn't come up with a response to that."
        await update.message.reply_text(reply)
    except Exception as e:
        logger.exception("Chat fallback error")
        await update.message.reply_text("❌ Error: " + str(e))


async def on_error(update, context):
    logger.error("Unhandled error: %s", context.error, exc_info=context.error)


def main():
    missing = [n for n, v in [
        ("TELEGRAM_TOKEN", TELEGRAM_TOKEN),
        ("GEMINI_KEY", GEMINI_KEY),
        ("GOOGLE_MAPS_KEY", GOOGLE_MAPS_KEY),
        ("BOT_PASSWORD", BOT_PASSWORD),
    ] if not v]
    if missing:
        logger.error("Missing Fly.io secrets: %s", ", ".join(missing))
    if not TELEGRAM_TOKEN:
        raise SystemExit("TELEGRAM_TOKEN secret is not set")

    app = Application.builder().token(TELEGRAM_TOKEN).concurrent_updates(True).build()
    conv_handler = ConversationHandler(
        entry_points=[
            MessageHandler(filters.Document.ALL, receive_file),
            MessageHandler(filters.PHOTO, receive_file),
        ],
        states={
            WAITING_LOCATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_location)]
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
        ],
    )
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("group", group_cmd))
    app.add_handler(conv_handler)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat_fallback))
    logger.info("✅ Bot running…")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True, bootstrap_retries=-1)


if __name__ == "__main__":
    main()
