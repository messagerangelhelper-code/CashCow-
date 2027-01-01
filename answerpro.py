"""AnswerPro: an AI receptionist for any kind of business, by phone and by website chat.

Runs inside the CashCow API for now (same server, its own /api/ap/ routes and ap_ tables).
App: AnswerPro repo (messagerangelhelper-code/AnswerPro, folder web/), a Render static site.
Database: ap_businesses, ap_conversations (migration in the AnswerPro repo, supabase/migrations/).

How it works
  1. The owner signs in, ticks their profession(s) and fills in their business details.
  2. Customers chat (chat page or the bubble on the owner's website) or call the business's
     Twilio number. Claude answers as that business's receptionist, asks the profession's
     intake questions and takes the details.
  3. When a conversation ends (or goes quiet for a few minutes) the owner gets an email
     summary, and an alert call for urgent ones. Everything is in the owner's Leads tab.

Render settings (cashcow-reviews-api > Environment):
  ANSWERPRO_ANTHROPIC_API_KEY  optional; falls back to SIFTFLOW_ANTHROPIC_API_KEY, then ANTHROPIC_API_KEY
  ANSWERPRO_CLAUDE_MODEL       optional; default claude-haiku-5-5 (fast enough for phone calls)
  ANSWERPRO_APP_URL            optional; the app's address, used in emails
Languages: English, Spanish, French, Portuguese, Chinese, Korean. Chat follows the customer's language;
calls offer a press-a-number menu (or saying the language) for the languages the owner ticked.
Uses the CashCow Twilio account (TWILIO_AUTH_TOKEN, TWILIO_ACCOUNT_SID) and CashCow email.

Twilio, per business number: "A call comes in" -> Webhook, HTTP POST,
  https://cashcow-reviews-api.onrender.com/api/ap/voice
"""

import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

import httpx
from fastapi import Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

ANTHROPIC_API_KEY = (os.environ.get("ANSWERPRO_ANTHROPIC_API_KEY") or os.environ.get("SIFTFLOW_ANTHROPIC_API_KEY")
                     or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
CLAUDE_MODEL = (os.environ.get("ANSWERPRO_CLAUDE_MODEL") or "claude-haiku-5-5").strip()
APP_URL = (os.environ.get("ANSWERPRO_APP_URL") or "https://answerpro.onrender.com").strip().rstrip("/")
VOICE = "Polly.Joanna"
PUBLIC_API_URL = (os.environ.get("PUBLIC_API_URL") or "https://cashcow-reviews-api.onrender.com").strip().rstrip("/")
QUIET_MINUTES = 4          # a conversation with no new message for this long is treated as finished
MAX_TURNS = 40             # messages per conversation before we wrap up

# ---------------------------------------------------------------- professions
# Each profession adds intake questions, urgent words and rules to the receptionist's script.
# "never" professions take messages only and never give professional advice.

PROFESSIONS = {
    # Home services
    "plumber": ("Plumber", "Home services", ["What's the problem (leak, clog, no hot water, other)?", "Is water leaking or flooding right now?", "Address or ZIP code of the job"], ["flood", "flooding", "burst", "sewage", "gas smell", "no water"], ""),
    "hvac": ("Heating and air (HVAC)", "Home services", ["Is it heating, cooling or both?", "Is the system completely off, or just not keeping up?", "Address or ZIP code"], ["no heat", "no air", "smoke", "burning smell", "carbon monoxide", "gas smell"], "If they mention a gas smell or a carbon monoxide alarm, tell them to leave the home and call 911 or the gas company first."),
    "electrician": ("Electrician", "Home services", ["What's going on (outage, sparks, new install, other)?", "Address or ZIP code"], ["sparks", "smoke", "burning", "shock", "no power", "fire"], "If they mention sparks, smoke or fire, tell them to call 911 first."),
    "roofer": ("Roofer", "Home services", ["Is it a leak, storm damage, repair or a new roof?", "Is water coming inside right now?", "Address or ZIP code"], ["leaking inside", "storm", "tree", "hole", "collapse"], ""),
    "contractor": ("General contractor", "Home services", ["What project are you planning?", "Rough timeline and budget, if you know it", "Address or ZIP code"], [], ""),
    "cleaning": ("Cleaning service", "Home services", ["Home or business, and about how many rooms or square feet?", "One-time or regular cleaning?", "Preferred day"], [], ""),
    "landscaping": ("Landscaping and lawn care", "Home services", ["What service do you need (mowing, cleanup, trees, design)?", "Address or ZIP code"], ["tree fell", "fallen tree"], ""),
    "pest": ("Pest control", "Home services", ["What pest are you seeing?", "Home or business?", "Address or ZIP code"], ["bees", "wasps", "snake", "bitten"], ""),
    "movers": ("Moving company", "Home services", ["Moving from where to where?", "Moving date", "Home size (rooms)"], [], ""),
    "handyman": ("Handyman", "Home services", ["What needs fixing?", "Address or ZIP code"], [], ""),
    "locksmith": ("Locksmith", "Home services", ["Locked out of a home, car or business?", "Where are you right now?"], ["locked out", "break-in", "child inside", "kid inside"], "If a child or pet is locked in a car, tell them to call 911 first."),
    # Property
    "realtor": ("Realtor", "Property", ["Are you buying, selling or renting?", "Area or neighborhood", "Timeline", "Price range"], [], "Never give legal or financial advice; the agent will follow up."),
    "property_manager": ("Property manager", "Property", ["Are you a current tenant, owner or someone looking to rent?", "Property address or unit", "What do you need?"], ["flood", "no heat", "fire", "gas smell", "break-in", "locked out"], "For emergencies like fire or a gas smell, tell them to call 911 first."),
    # Auto
    "auto_repair": ("Auto repair", "Auto", ["Year, make and model", "What's the car doing?", "Is the car drivable?"], ["accident", "brakes", "smoke", "stranded"], ""),
    "towing": ("Towing", "Auto", ["Where are you right now?", "Year, make and model", "Is anyone hurt?"], ["accident", "stranded", "highway", "hurt"], "If anyone is hurt or they're in danger on the road, tell them to call 911 first."),
    "auto_detailing": ("Auto detailing", "Auto", ["Year, make and model", "Which service (wash, interior, full detail)?", "Preferred day"], [], ""),
    # Beauty
    "salon": ("Hair salon", "Beauty", ["Which service would you like?", "Do you have a stylist you prefer?", "Preferred day and time"], [], ""),
    "barber": ("Barber shop", "Beauty", ["Which cut or service?", "Preferred barber, if any", "Preferred day and time"], [], ""),
    "spa": ("Spa", "Beauty", ["Which treatment would you like?", "Preferred day and time"], [], ""),
    "nails": ("Nail salon", "Beauty", ["Which service (manicure, pedicure, full set)?", "Preferred day and time"], [], ""),
    # Health
    "dentist": ("Dentist", "Health", ["Are you a new or existing patient?", "Reason for the visit", "Are you in pain right now?"], ["severe pain", "swelling", "bleeding", "knocked out", "broken tooth"], "MESSAGES ONLY: never give medical advice, never ask for insurance numbers or detailed health history. For serious swelling or trouble breathing or swallowing, tell them to call 911."),
    "chiropractor": ("Chiropractor", "Health", ["Are you a new or existing patient?", "Reason for the visit", "Preferred day and time"], [], "MESSAGES ONLY: never give medical advice or detailed health questions. For an emergency, tell them to call 911."),
    "medical": ("Medical office", "Health", ["Are you a new or existing patient?", "Reason for the visit, in a few words", "Preferred day and time"], ["chest pain", "can't breathe", "bleeding", "emergency"], "MESSAGES ONLY: never give medical advice, never ask for detailed health history, insurance or ID numbers. For chest pain, trouble breathing or any emergency, tell them to hang up and call 911 now."),
    "vet": ("Veterinarian", "Health", ["Pet's name and type of animal", "What's going on with your pet?", "New or existing client?"], ["poison", "ate", "hit by", "bleeding", "not breathing", "seizure"], "MESSAGES ONLY: never give medical advice for the pet. For an emergency, tell them to go to the nearest emergency vet now."),
    "therapist": ("Counselor or therapist", "Health", ["New or existing client?", "Preferred day and time"], [], "MESSAGES ONLY: never ask why they want counseling. If anyone mentions wanting to hurt themselves or others, give the 988 Suicide and Crisis Lifeline (call or text 988) and tell them to call 911 if they're in danger."),
    "fitness": ("Personal trainer or gym", "Health", ["What are your goals?", "New or existing member?", "Preferred days and times"], [], ""),
    # Legal and money
    "lawyer": ("Law office", "Legal and money", ["What type of matter is this (for example injury, family, criminal, business)?", "Any court date or deadline coming up?", "Best time to call you back"], ["court date", "arrested", "deadline", "served"], "MESSAGES ONLY: never give legal advice, never say whether they have a case, and don't ask for the details of what happened; the attorney will. Don't promise representation."),
    "insurance": ("Insurance agent", "Legal and money", ["What kind of insurance (auto, home, life, business, other)?", "New quote or a current policy?", "Best time to call you back"], ["accident", "claim", "fire", "stolen"], "MESSAGES ONLY: never quote prices or say what a policy covers. Never ask for policy, card or Social Security numbers."),
    "tax": ("Tax preparer or accountant", "Legal and money", ["Personal or business taxes?", "New or returning client?", "Best time to call you back"], ["irs letter", "audit", "deadline"], "MESSAGES ONLY: never give tax advice. Never ask for Social Security, bank or card numbers."),
    "financial": ("Financial advisor", "Legal and money", ["What would you like help with?", "Best time to call you back"], [], "MESSAGES ONLY: never give financial advice. Never ask for account numbers."),
    # Food
    "restaurant": ("Restaurant", "Food", ["Reservation, takeout, catering or a question?", "Party size and time, for reservations"], [], ""),
    "catering": ("Catering", "Food", ["Type of event and date", "Number of guests", "Location"], [], ""),
    "bakery": ("Bakery", "Food", ["Custom order or a question?", "Date you need it"], [], ""),
    # Community and other
    "church": ("Church or ministry", "Community", ["How can we help (service times, prayer request, visit, event)?"], [], "Be warm. Prayer requests are taken as messages for the pastor."),
    "daycare": ("Daycare or child care", "Community", ["Child's age", "Days and hours you need care", "Start date"], [], "Never share information about any child in care. Take a message."),
    "event_venue": ("Event venue", "Community", ["Type of event and date", "Number of guests"], [], ""),
    "photographer": ("Photographer", "Other", ["What kind of shoot (wedding, portraits, event, business)?", "Date and location"], [], ""),
    "pet_grooming": ("Pet grooming", "Other", ["Pet type, breed and size", "Which service?", "Preferred day and time"], [], ""),
    "tutoring": ("Tutoring", "Other", ["Student's grade and subject", "Preferred days and times"], [], ""),
    "other": ("Other business", "Other", ["What can we help you with?"], [], ""),
}
GROUP_ORDER = ["Home services", "Property", "Auto", "Beauty", "Health", "Legal and money", "Food", "Community", "Other"]
GENERAL_URGENT = ["emergency", "urgent", "asap", "right now", "immediately"]

# Languages: key -> (name, phone menu digit, Twilio speech language, Polly voice, lines in that language).
LANG_ORDER = ["en", "es", "fr", "pt", "zh", "ko"]
LANGS = {
    "en": ("English", "1", "en-US", "Polly.Joanna", {
        "menu": "For English, press 1.",
        "hello": "Thanks for calling {n}. This is the virtual receptionist. How can I help you today?",
        "again": "Sorry, I didn't catch that. How can I help?",
        "bye": "I didn't catch that. We'll call you back at this number soon. Goodbye.",
        "trouble": "Sorry, I'm having trouble right now. We'll call you back at this number soon. Goodbye.",
        "hold": "Please hold while I connect you.",
        "noanswer": "Sorry, no one could answer. We have your message and will call you back right away. Goodbye.",
        "chat": "Hi! Thanks for reaching out to {n}. How can I help you today?",
        "hint": "You can write in English."}),
    "es": ("Español", "2", "es-US", "Polly.Lupe", {
        "menu": "Para español, oprima 2.",
        "hello": "Gracias por llamar a {n}. Soy la recepcionista virtual. ¿En qué le puedo ayudar?",
        "again": "Perdón, no le entendí. ¿En qué le puedo ayudar?",
        "bye": "No le entendí. Le llamaremos pronto a este número. Adiós.",
        "trouble": "Perdón, tengo un problema en este momento. Le llamaremos pronto a este número. Adiós.",
        "hold": "Por favor espere mientras le comunico.",
        "noanswer": "Perdón, nadie pudo contestar. Tenemos su mensaje y le llamaremos enseguida. Adiós.",
        "chat": "¡Hola! Gracias por comunicarse con {n}. ¿En qué le puedo ayudar?",
        "hint": "¿Prefiere español? Escríbanos en español."}),
    "fr": ("Français", "3", "fr-CA", "Polly.Chantal", {
        "menu": "Pour le français, appuyez sur 3.",
        "hello": "Merci d'avoir appelé {n}. Je suis la réceptionniste virtuelle. Comment puis-je vous aider?",
        "again": "Désolée, je n'ai pas compris. Comment puis-je vous aider?",
        "bye": "Je n'ai pas compris. Nous vous rappellerons bientôt à ce numéro. Au revoir.",
        "trouble": "Désolée, j'ai un problème en ce moment. Nous vous rappellerons bientôt. Au revoir.",
        "hold": "Veuillez patienter, je vous mets en communication.",
        "noanswer": "Désolée, personne n'a pu répondre. Nous avons votre message et vous rappellerons rapidement. Au revoir.",
        "chat": "Bonjour! Merci de contacter {n}. Comment puis-je vous aider?",
        "hint": "Vous pouvez écrire en français."}),
    "pt": ("Português", "4", "pt-BR", "Polly.Camila", {
        "menu": "Para português, pressione 4.",
        "hello": "Obrigada por ligar para {n}. Sou a recepcionista virtual. Como posso ajudar?",
        "again": "Desculpe, não entendi. Como posso ajudar?",
        "bye": "Não entendi. Ligaremos de volta para este número em breve. Tchau.",
        "trouble": "Desculpe, estou com um problema agora. Ligaremos de volta em breve. Tchau.",
        "hold": "Por favor, aguarde enquanto transfiro sua ligação.",
        "noanswer": "Desculpe, ninguém pôde atender. Temos sua mensagem e ligaremos logo. Tchau.",
        "chat": "Olá! Obrigada por entrar em contato com {n}. Como posso ajudar?",
        "hint": "Você pode escrever em português."}),
    "zh": ("中文", "5", "cmn-Hans-CN", "Polly.Zhiyu", {
        "menu": "中文服务，请按5。",
        "hello": "感谢致电{n}。我是虚拟接待员。请问有什么可以帮您？",
        "again": "抱歉，我没听清楚。请问有什么可以帮您？",
        "bye": "抱歉没听清楚。我们会尽快回电到这个号码。再见。",
        "trouble": "抱歉，系统暂时有问题。我们会尽快回电。再见。",
        "hold": "请稍候，正在为您转接。",
        "noanswer": "抱歉，暂时无人接听。我们已记下您的留言，会尽快回电。再见。",
        "chat": "您好！感谢联系{n}。请问有什么可以帮您？",
        "hint": "您可以用中文留言。"}),
    "ko": ("한국어", "6", "ko-KR", "Polly.Seoyeon", {
        "menu": "한국어는 6번을 누르세요.",
        "hello": "{n}에 전화해 주셔서 감사합니다. 가상 접수원입니다. 무엇을 도와드릴까요?",
        "again": "죄송합니다, 잘 못 들었습니다. 무엇을 도와드릴까요?",
        "bye": "잘 못 들었습니다. 곧 이 번호로 다시 전화드리겠습니다. 안녕히 계세요.",
        "trouble": "죄송합니다, 지금 문제가 있습니다. 곧 다시 전화드리겠습니다. 안녕히 계세요.",
        "hold": "연결해 드리는 동안 잠시 기다려 주세요.",
        "noanswer": "죄송합니다, 지금 받을 수 있는 사람이 없습니다. 메시지를 받았으니 곧 전화드리겠습니다. 안녕히 계세요.",
        "chat": "안녕하세요! {n}에 연락해 주셔서 감사합니다. 무엇을 도와드릴까요?",
        "hint": "한국어로 쓰셔도 됩니다."}),
}
SWITCH_WORDS = {"es": ["español", "espanol", "spanish"], "fr": ["français", "francais", "french"],
                "pt": ["português", "portugues", "portuguese"], "zh": ["chinese", "mandarin", "中文"], "ko": ["korean", "한국어"]}


def biz_langs(biz: dict) -> list:
    langs = [l for l in LANG_ORDER if l in (biz.get("languages") or ["en"])]
    return langs or ["en"]


def line(lang: str, key: str, name: str = "") -> str:
    return LANGS.get(lang, LANGS["en"])[4][key].replace("{n}", name or "us")

_ctx = {}


def _log():
    return _ctx["logger"]


# ---------------------------------------------------------------- database

class _DbError(HTTPException):
    def __init__(self):
        super().__init__(status_code=503, detail="AnswerPro's database isn't reachable right now. Try again soon.")


async def _db(method: str, path: str, body=None, prefer: str = "") -> list:
    headers = dict(_ctx["headers"]())
    if prefer:
        headers["Prefer"] = prefer
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.request(method, f"{_ctx['url']}/rest/v1/{path}", json=body, headers=headers)
    if r.status_code >= 300:
        _log().error("AnswerPro %s %s failed (%s): %s", method, path.split("?")[0], r.status_code, r.text[:200])
        raise _DbError()
    try:
        return r.json() if r.content else []
    except ValueError:
        return []


def _uuid_ok(v: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", v or ""))


async def business_by_id(bid: str):
    if not _uuid_ok(bid):
        return None
    rows = await _db("GET", f"ap_businesses?id=eq.{bid}&select=*")
    return rows[0] if rows else None


async def business_by_owner(uid: str):
    rows = await _db("GET", f"ap_businesses?owner_id=eq.{uid}&select=*")
    return rows[0] if rows else None


async def business_by_number(number: str):
    number = re.sub(r"[^0-9+]", "", number or "")
    if not number:
        return None
    rows = await _db("GET", f"ap_businesses?phone_number=eq.{quote(number, safe='')}&select=*")
    return rows[0] if rows else None


async def get_conversation(bid: str, key: str, channel: str, caller_phone: str = "") -> dict:
    rows = await _db("GET", f"ap_conversations?business_id=eq.{bid}&session_key=eq.{key}&select=*")
    if rows:
        return rows[0]
    rows = await _db("POST", "ap_conversations?on_conflict=business_id,session_key",
                     {"business_id": bid, "channel": channel, "session_key": key, "caller_phone": caller_phone},
                     prefer="return=representation,resolution=merge-duplicates")
    return rows[0]


async def save_conversation(conv: dict, values: dict) -> None:
    values["updated_at"] = datetime.now(timezone.utc).isoformat()
    await _db("PATCH", f"ap_conversations?id=eq.{conv['id']}", values)
    conv.update(values)


async def current_user(authorization: str) -> dict:
    user = await _ctx["account_user"](authorization)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    return user


# ---------------------------------------------------------------- plan minutes
# Monthly AnswerPro call minutes per plan (about $0.08 a minute to run: Twilio call + speech + AI).
PLAN_MINUTES = {"biz_starter": 300, "biz_pro": 500, "biz_plus": 800, "ai_receptionist": 200, "ai_bundle": 300}
ALLACCESS_MINUTES = 40
TRIAL_MINUTES = 10
PLAN_NAMES = {"biz_starter": "Business Starter", "biz_pro": "Business Pro", "biz_plus": "Business Plus",
              "ai_receptionist": "AI Receptionist", "ai_bundle": "Full AI Staff"}


async def plan_for_owner(owner_id: str) -> dict:
    """What the owner's CashCow plan gives AnswerPro: a label and monthly call minutes."""
    got = await _ctx["member"](owner_id, "answerpro") if _ctx.get("member") else None
    if not got:
        return {"access": "trial", "label": "Free trial", "minutes": TRIAL_MINUTES}
    plan = got.get("plan") or ""
    if plan in PLAN_MINUTES:
        return {"access": "business", "label": PLAN_NAMES[plan], "minutes": PLAN_MINUTES[plan]}
    return {"access": "allaccess" if got.get("app") == "allaccess" else "paid", "label": "All Access", "minutes": ALLACCESS_MINUTES}


async def minutes_used(bid: str) -> int:
    start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = await _db("GET", f"ap_conversations?business_id=eq.{bid}&channel=eq.phone&created_at=gte.{quote(start.isoformat(), safe='')}"
                            "&select=seconds&limit=5000")
    total = sum(int(r.get("seconds") or 0) for r in rows)
    return -(-total // 60)


async def track_call_time(conv: dict) -> None:
    try:
        secs = int((datetime.now(timezone.utc) - _parse_ts(conv["created_at"])).total_seconds())
        await _db("PATCH", f"ap_conversations?id=eq.{conv['id']}", {"seconds": max(0, min(secs, 7200))})
    except Exception as e:
        _log().error("AnswerPro call time not saved: %s", type(e).__name__)


# ---------------------------------------------------------------- booking

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _tz(biz: dict):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(biz.get("timezone") or "America/Chicago")
    except Exception:
        return ZoneInfo("America/Chicago")


async def booked_between(bid: str, start: datetime, end: datetime) -> list:
    return await _db("GET", f"ap_appointments?business_id=eq.{bid}&status=eq.booked"
                            f"&starts_at=lt.{quote(end.isoformat(), safe='')}&ends_at=gt.{quote(start.isoformat(), safe='')}"
                            f"&select=id,starts_at,ends_at,customer_name,customer_phone,customer_email,service,notes,source&order=starts_at")


def _parse_ts(v: str) -> datetime:
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


async def open_slots(biz: dict, days: int = 0, limit: int = 200, only_day: str = "") -> list:
    """Open appointment start times (timezone-aware) from the owner's hours, minus what's booked."""
    tz = _tz(biz)
    minutes = int(biz.get("appt_minutes") or 60)
    days = days or int(biz.get("book_days_ahead") or 14)
    now = datetime.now(tz)
    earliest = now + timedelta(hours=1)
    first = now.date()
    if only_day:
        try:
            first = datetime.strptime(only_day, "%Y-%m-%d").date()
        except ValueError:
            return []
        if first < now.date() or first > now.date() + timedelta(days=days):
            return []
        days = 1
    span_start = datetime.combine(first, datetime.min.time(), tz)
    taken = [(_parse_ts(r["starts_at"]), _parse_ts(r["ends_at"]))
             for r in await booked_between(biz["id"], span_start, span_start + timedelta(days=days + 1))]
    hours = biz.get("availability") or {}
    out = []
    for i in range(days if only_day else days + 1):
        day = first + timedelta(days=i)
        window = hours.get(DAY_KEYS[day.weekday()])
        if not (isinstance(window, list) and len(window) == 2):
            continue
        try:
            h1, m1 = (int(x) for x in window[0].split(":"))
            h2, m2 = (int(x) for x in window[1].split(":"))
        except (ValueError, AttributeError):
            continue
        t = datetime(day.year, day.month, day.day, h1, m1, tzinfo=tz)
        close = datetime(day.year, day.month, day.day, h2, m2, tzinfo=tz)
        while t + timedelta(minutes=minutes) <= close:
            end = t + timedelta(minutes=minutes)
            if t >= earliest and not any(a < end and t < b for a, b in taken):
                out.append(t)
                if len(out) >= limit:
                    return out
            t = end
    return out


def say_time(t: datetime) -> str:
    return t.strftime("%A, %B %-d at %-I:%M %p").replace(":00 ", " ")


async def book_slot(biz: dict, start: datetime, name: str, phone: str, email: str, service: str, notes: str,
                    source: str, conversation_id: str = None) -> dict:
    """Books one appointment if the time is still open. Raises HTTPException when it isn't."""
    tz = _tz(biz)
    start = start.astimezone(tz)
    minutes = int(biz.get("appt_minutes") or 60)
    if source != "owner":
        free = await open_slots(biz, only_day=start.strftime("%Y-%m-%d"))
        if not any(abs((f - start).total_seconds()) < 60 for f in free):
            raise HTTPException(status_code=409, detail="That time was just taken. Please pick another.")
    else:
        clash = await booked_between(biz["id"], start, start + timedelta(minutes=minutes))
        if clash:
            raise HTTPException(status_code=409, detail="Something is already booked at that time.")
    row = {"business_id": biz["id"], "starts_at": start.isoformat(), "ends_at": (start + timedelta(minutes=minutes)).isoformat(),
           "customer_name": name[:80], "customer_phone": phone[:30], "customer_email": email[:120], "service": service[:200],
           "notes": notes[:1000], "source": source}
    if conversation_id:
        row["conversation_id"] = conversation_id
    rows = await _db("POST", "ap_appointments", row, prefer="return=representation")
    appt = rows[0]
    if source in ("page",):
        asyncio.create_task(tell_owner_booking(biz, appt))
    return appt


async def tell_owner_booking(biz: dict, appt: dict) -> None:
    try:
        to = biz.get("owner_email")
        if not to:
            return
        when = say_time(_parse_ts(appt["starts_at"]).astimezone(_tz(biz)))
        lines = [f"New appointment for {biz.get('name') or 'your business'}", "", f"When: {when}",
                 f"Name: {appt.get('customer_name') or '-'}", f"Phone: {appt.get('customer_phone') or '-'}",
                 f"Email: {appt.get('customer_email') or '-'}", f"For: {appt.get('service') or '-'}",
                 f"Booked by: {'booking page' if appt.get('source') == 'page' else appt.get('source')}", "", f"Your calendar: {APP_URL}"]
        await _ctx["send_email"](to, f"New appointment: {appt.get('customer_name') or 'customer'} - {when}", "\n".join(lines))
    except Exception as e:
        _log().error("AnswerPro booking notice failed: %s", type(e).__name__)


# ---------------------------------------------------------------- the receptionist

def build_system(biz: dict, channel: str, lang: str = "en", slots: list = None) -> str:
    keys = [k for k in (biz.get("professions") or []) if k in PROFESSIONS] or ["other"]
    labels = ", ".join(PROFESSIONS[k][0] for k in keys)
    asks, urgent, rules = [], set(GENERAL_URGENT), []
    for k in keys:
        _, _, q, u, r = PROFESSIONS[k]
        asks += [x for x in q if x not in asks]
        urgent.update(u)
        if r:
            rules.append(r)
    name = biz.get("name") or "the business"
    if biz.get("booking_on") and not (biz.get("booking_link") or "").strip() and biz.get("id"):
        biz = {**biz, "booking_link": f"{APP_URL}/book.html?b={biz['id']}"}
    facts = "\n".join(f"- {label}: {biz.get(field)}" for field, label in (
        ("hours", "Hours"), ("services", "Services"), ("prices", "Prices"), ("area", "Service area / address"),
        ("booking_link", "Online booking link"), ("notes", "Other things to know")) if (biz.get(field) or "").strip())
    if channel == "phone":
        language = f"Speak ONLY {LANGS.get(lang, LANGS['en'])[0]} on this call (the caller chose it)."
    else:
        offered = ", ".join(LANGS[l][0] for l in biz_langs(biz))
        language = (f"Always reply in the same language the customer writes in (this business offers: {offered}). "
                    "If they switch language, switch with them.")
    phone_style = ("This is a PHONE CALL. Keep every reply to one or two short sentences, plain words, no lists, "
                   "no links, no emojis. Read phone numbers back digit by digit to confirm."
                   if channel == "phone" else
                   "This is a website CHAT. Keep replies short and friendly (one to three sentences). You may share the booking link.")
    if biz.get("booking_on") and slots:
        booking = ("BOOKING: you can book appointments yourself. Open times (" + str(biz.get("appt_minutes") or 60) + " minutes each):\n"
                   + "\n".join(f"- {t.isoformat()} = {say_time(t)}" for t in slots)
                   + "\nOffer two or three of these that fit what they ask. When they choose one AND you have their name and phone number, "
                     "put that exact time (the part before =) in \"book\" and confirm the day and time in your reply. Never offer a time not on this list.")
    elif biz.get("booking_on"):
        booking = "BOOKING: there are no open times right now; take their details and say the team will call to schedule."
    else:
        booking = "BOOKING: you can't book; say the team will call to confirm a time (or share the booking link in chat)."
    return f"""You are the friendly receptionist for {name} ({labels}). You answer for the business; you are an AI assistant and say so if asked.

Business facts (only use these; never make up prices, hours or services):
{facts or "- (The owner hasn't added details yet. Take a message.)"}

Your job:
1. Greet, answer simple questions from the facts above, and help the customer.
2. Collect: their name, a callback phone number (and email in chat if they prefer), and what they need. Ask these intake questions naturally, one at a time, only if they matter:
{chr(10).join("   - " + q for q in asks)}
3. If they want an appointment, follow the BOOKING rule below.
4. When you have their details, read them back, tell them the team will get back to them soon, and end politely.

Urgent: treat it as urgent if they mention any of: {", ".join(sorted(urgent))}, or anything that sounds like danger or an emergency. For life-threatening emergencies, tell them to call 911 first.

Rules:
{chr(10).join("- " + r for r in rules) or "- Be helpful and honest."}
- If you don't know something, say you'll have the team follow up. Never invent facts.
- {booking}
- Never ask for card numbers, bank details, Social Security numbers or passwords.
- Stay on topic for this business.
- {language} Write the "need" summary in English for the owner.
{phone_style}

Answer with ONLY a JSON object, no other text:
{{"reply": "what you say to the customer", "name": "", "phone": "", "email": "", "need": "short summary of what they need", "urgent": false, "done": false, "book": ""}}
Fill name/phone/email/need with what you know so far (keep earlier values). Set "done" true only when the conversation is finished (details collected and you said goodbye, or they said goodbye)."""


async def ask_claude(system: str, messages: list) -> dict:
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=503, detail="AnswerPro's AI isn't set up yet.")
    convo = [{"role": "user" if m["who"] == "customer" else "assistant",
              "content": m["text"] if m["who"] == "customer" else json.dumps({"reply": m["text"]})} for m in messages]
    if not convo or convo[0]["role"] != "user":
        convo.insert(0, {"role": "user", "content": "(The customer connected.)"})
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.post("https://api.anthropic.com/v1/messages", json={
            "model": CLAUDE_MODEL, "max_tokens": 500, "system": system, "messages": convo,
        }, headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    if r.status_code != 200:
        _log().error("AnswerPro Claude refused (%s): %s", r.status_code, r.text[:300])
        raise HTTPException(status_code=502, detail="The receptionist couldn't answer just now.")
    text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip()
    m = re.search(r"\{.*\}", text, re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict) or not str(data.get("reply", "")).strip():
        data = {"reply": text[:600] or "Sorry, could you say that again?"}
    return data


async def receptionist_turn(biz: dict, conv: dict, channel: str, said: str) -> dict:
    """Adds what the customer said, gets the receptionist's answer, saves both. Returns the answer."""
    msgs = list(conv.get("messages") or [])
    if said:
        msgs.append({"who": "customer", "text": said[:1000], "at": int(time.time())})
    slots = await open_slots(biz, limit=12) if biz.get("booking_on") else None
    out = await ask_claude(build_system(biz, channel, conv.get("language") or "en", slots), msgs)
    reply = re.sub(r"\s+", " ", str(out.get("reply", ""))).strip()[:800]
    booked = None
    pick = str(out.get("book") or "").strip()
    if pick and biz.get("booking_on"):
        name_v = str(out.get("name") or conv.get("caller_name") or "").strip()
        phone_v = str(out.get("phone") or conv.get("caller_phone") or "").strip()
        try:
            when = _parse_ts(pick)
            if when.tzinfo is None:
                when = when.replace(tzinfo=_tz(biz))
            booked = await book_slot(biz, when, name_v, phone_v, str(out.get("email") or conv.get("caller_email") or ""),
                                     str(out.get("need") or conv.get("need") or ""), "", channel, conv["id"])
        except (ValueError, HTTPException) as e:
            _log().info("AnswerPro booking not made: %s", getattr(e, "detail", type(e).__name__))
            reply = ("Sorry, that time isn't open anymore. " if isinstance(e, HTTPException) else "") + "Which other time works for you?"
    msgs.append({"who": "receptionist", "text": reply, "at": int(time.time())})
    done = bool(out.get("done")) or len(msgs) >= MAX_TURNS
    values = {"messages": msgs}
    for field, col, n in (("name", "caller_name", 80), ("phone", "caller_phone", 30), ("email", "caller_email", 120), ("need", "need", 400)):
        v = re.sub(r"\s+", " ", str(out.get(field) or "")).strip()[:n]
        if v:
            values[col] = v
    if out.get("urgent"):
        values["urgent"] = True
    if booked:
        values["need"] = (values.get("need") or conv.get("need") or "") + f" [Booked: {say_time(_parse_ts(booked['starts_at']).astimezone(_tz(biz)))}]"
    if done:
        values["status"] = "new"
    await save_conversation(conv, values)
    if done:
        asyncio.create_task(notify_owner(biz, conv))
    return {"reply": reply, "done": done, "urgent": conv.get("urgent", False)}


# ---------------------------------------------------------------- telling the owner

def _twilio():
    sid, token = _ctx["twilio_auth"]()
    return (sid, token) if sid and token else (None, None)


async def alert_call(biz: dict, conv: dict) -> None:
    sid, token = _twilio()
    to, frm = biz.get("owner_phone"), biz.get("phone_number")
    if not (sid and to and frm):
        return
    who = conv.get("caller_name") or "a customer"
    digits = re.sub(r"\D", "", conv.get("caller_phone") or "")[-10:]
    spoken = ", ".join([" ".join(digits[:3]), " ".join(digits[3:6]), " ".join(digits[6:])]) if len(digits) == 10 else ""
    text = (f"Urgent AnswerPro message for {biz.get('name') or 'your business'}, from {who}. "
            + (f"Their number is {spoken}. " if spoken else "") + (f"They need: {conv.get('need')}. " if conv.get("need") else ""))
    say = lambda t: f'<Say voice="{VOICE}">{xml_escape(t)}</Say>'
    twiml = f'<Response><Pause length="1"/>{say(text)}<Pause length="1"/>{say("Again. " + text)}{say("Details are in your email. Goodbye.")}</Response>'
    try:
        async with httpx.AsyncClient(timeout=15, auth=(sid, token)) as client:
            r = await client.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json",
                                  data={"To": to, "From": frm, "Twiml": twiml})
        if r.status_code >= 300:
            _log().error("AnswerPro alert call not placed: %s %s", r.status_code, r.text[:200])
    except httpx.HTTPError as e:
        _log().error("AnswerPro alert call failed: %s", type(e).__name__)


async def notify_owner(biz: dict, conv: dict) -> None:
    """Emails the owner the conversation (once), and calls them when it's urgent. Never raises."""
    try:
        rows = await _db("PATCH", f"ap_conversations?id=eq.{conv['id']}&notified=eq.false",
                         {"notified": True, "status": "new" if conv.get("status") == "open" else conv.get("status", "new")},
                         prefer="return=representation")
        if not rows:
            return          # already sent
        conv = rows[0]
        msgs = conv.get("messages") or []
        if not any(m.get("who") == "customer" for m in msgs):
            return          # nobody said anything
        if conv.get("urgent") and biz.get("call_on_urgent"):
            await alert_call(biz, conv)
        to = biz.get("owner_email")
        if to:
            head = "URGENT: " if conv.get("urgent") else ""
            who = conv.get("caller_name") or "New customer"
            lines = [f"{'Phone call' if conv['channel'] == 'phone' else 'Website chat'} for {biz.get('name') or 'your business'}",
                     "", f"Name: {conv.get('caller_name') or '-'}", f"Phone: {conv.get('caller_phone') or '-'}",
                     f"Email: {conv.get('caller_email') or '-'}", f"Needs: {conv.get('need') or '-'}",
                     f"Urgent: {'YES' if conv.get('urgent') else 'no'}",
                     f"Language: {LANGS.get(conv.get('language') or 'en', LANGS['en'])[0]}", "", "Conversation:"]
            lines += [f"{'Customer' if m['who'] == 'customer' else 'AnswerPro'}: {m['text']}" for m in msgs]
            lines += ["", f"See all your leads: {APP_URL}"]
            await _ctx["send_email"](to, f"{head}{who} - AnswerPro {('call' if conv['channel'] == 'phone' else 'chat')}", "\n".join(lines))
    except Exception as e:
        _log().error("AnswerPro owner notice failed: %s", type(e).__name__)


async def sweep_quiet() -> None:
    """Finishes conversations that went quiet (the customer left the chat or hung up)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=QUIET_MINUTES)).isoformat()
    rows = await _db("GET", f"ap_conversations?notified=eq.false&updated_at=lt.{quote(cutoff, safe='')}&select=id,business_id,status&limit=50")
    for row in rows:
        biz = await business_by_id(row["business_id"])
        if biz:
            full = await _db("GET", f"ap_conversations?id=eq.{row['id']}&select=*")
            if full:
                await notify_owner(biz, full[0])


async def _sweep_loop():
    while True:
        await asyncio.sleep(60)
        try:
            await sweep_quiet()
        except Exception as e:
            _log().error("AnswerPro sweep failed: %s", type(e).__name__)


# ---------------------------------------------------------------- requests

_rate: dict = {}


def _hmac_eq(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode(), b.encode())


def _limit(key: str, per_minute: int) -> None:
    now = time.time()
    hits = [t for t in _rate.get(key, []) if now - t < 60]
    if len(hits) >= per_minute:
        raise HTTPException(status_code=429, detail="Too many messages. Please wait a minute.")
    hits.append(now)
    _rate[key] = hits
    if len(_rate) > 5000:
        _rate.clear()


def _clean_phone(v: str) -> str:
    digits = re.sub(r"\D", "", v or "")
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return ("+" + digits) if 8 <= len(digits) <= 15 else ""


class BusinessRequest(BaseModel):
    name: str = Field(default="", max_length=120)
    professions: list[str] = Field(default_factory=list, max_length=10)
    languages: list[str] = Field(default_factory=lambda: ["en"], max_length=6)
    hours: str = Field(default="", max_length=600)
    services: str = Field(default="", max_length=2000)
    prices: str = Field(default="", max_length=2000)
    area: str = Field(default="", max_length=400)
    booking_link: str = Field(default="", max_length=300)
    notes: str = Field(default="", max_length=3000)
    greeting: str = Field(default="", max_length=300)
    owner_phone: str = Field(default="", max_length=30)
    owner_email: str = Field(default="", max_length=120)
    phone_number: str = Field(default="", max_length=30)
    call_on_urgent: bool = True
    transfer_urgent: bool = False
    color: str = Field(default="#2563eb", pattern=r"^#[0-9a-fA-F]{6}$")


class BookingSettings(BaseModel):
    booking_on: bool = False
    appt_minutes: int = Field(default=60, ge=10, le=480)
    availability: dict = Field(default_factory=dict)
    timezone: str = Field(default="America/Chicago", max_length=60)
    book_days_ahead: int = Field(default=14, ge=1, le=90)


class BookRequest(BaseModel):
    start: str = Field(..., max_length=40)
    name: str = Field(..., min_length=1, max_length=80)
    phone: str = Field(default="", max_length=30)
    email: str = Field(default="", max_length=120)
    service: str = Field(default="", max_length=200)
    notes: str = Field(default="", max_length=1000)


def _clean_hours(raw: dict) -> dict:
    out = {}
    for k in DAY_KEYS:
        v = raw.get(k) if isinstance(raw, dict) else None
        if isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", x) for x in v) and v[0] < v[1]:
            out[k] = v
    return out


def _ics_escape(t: str) -> str:
    return (t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


class ChatRequest(BaseModel):
    session: str = Field(..., pattern=r"^[A-Za-z0-9_-]{12,64}$")
    message: str = Field(default="", max_length=1000)


def _xml(inner: str) -> Response:
    return Response(content=f'<?xml version="1.0" encoding="UTF-8"?><Response>{inner}</Response>', media_type="application/xml")


def _say(text: str, lang: str = "en") -> str:
    return f'<Say voice="{LANGS.get(lang, LANGS["en"])[3]}">{xml_escape(text)}</Say>'


def _gather(inner: str, tries: int = 0, lang: str = "en", menu: bool = False) -> str:
    """inner is ready-made <Say> markup. With menu=True the caller can also press a digit to pick a language."""
    kind = 'input="dtmf speech" numDigits="1"' if menu else 'input="speech"'
    return (f'<Gather {kind} action="/api/ap/voice/turn?t={tries}" method="POST" speechTimeout="auto" timeout="6" '
            f'language="{LANGS.get(lang, LANGS["en"])[2]}">{inner}</Gather>'
            f'<Redirect method="POST">/api/ap/voice/turn?t={tries + 1}</Redirect>')


def primary_lang(biz: dict) -> str:
    langs = biz_langs(biz)
    return "en" if "en" in langs else langs[0]


def greeting_for(biz: dict, lang: str) -> str:
    g = (biz.get("greeting") or "").strip()
    return g if g and lang == primary_lang(biz) else line(lang, "hello", biz.get("name"))


def register(app, *, account_user, auth_headers, supabase_url, logger, twilio_params, twilio_auth, send_email, member=None):
    _ctx.update(account_user=account_user, headers=auth_headers, url=supabase_url, logger=logger,
                twilio_auth=twilio_auth, send_email=send_email, member=member)
    logger.info("AnswerPro config: claude=%s model=%s twilio=%s", bool(ANTHROPIC_API_KEY), CLAUDE_MODEL, bool(twilio_auth()[1]))

    on_event = getattr(app, "on_event", None)
    if on_event:
        @on_event("startup")
        async def _ap_start():
            asyncio.create_task(_sweep_loop())

    @app.get("/api/ap/professions")
    async def ap_professions():
        groups = {g: [] for g in GROUP_ORDER}
        for key, (label, group, *_rest) in PROFESSIONS.items():
            groups[group].append({"key": key, "label": label})
        return {"groups": [{"name": g, "items": items} for g, items in groups.items() if items]}

    @app.get("/api/ap/business")
    async def ap_get_business(authorization: str = Header(default="")):
        user = await current_user(authorization)
        biz = await business_by_owner(user["id"])
        plan = await plan_for_owner(user["id"])
        used = await minutes_used(biz["id"]) if biz else 0
        return {"email": user.get("email", ""), "business": biz, "access": plan["access"], "plan_label": plan["label"],
                "minutes": {"used": used, "included": plan["minutes"]},
                "voice_url": f"{PUBLIC_API_URL}/api/ap/voice"}

    @app.post("/api/ap/business")
    async def ap_save_business(req: BusinessRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        link = req.booking_link.strip()
        if link and not re.match(r"^https?://", link):
            link = "https://" + link
        values = {
            "name": req.name.strip(), "professions": [p for p in dict.fromkeys(req.professions) if p in PROFESSIONS],
            "languages": [l for l in LANG_ORDER if l in req.languages] or ["en"],
            "hours": req.hours.strip(), "services": req.services.strip(), "prices": req.prices.strip(),
            "area": req.area.strip(), "booking_link": link, "notes": req.notes.strip(), "greeting": req.greeting.strip(),
            "owner_phone": _clean_phone(req.owner_phone), "owner_email": req.owner_email.strip() or user.get("email", ""),
            "phone_number": _clean_phone(req.phone_number) or None, "call_on_urgent": req.call_on_urgent,
            "transfer_urgent": req.transfer_urgent, "color": req.color, "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if values["phone_number"]:
            other = await business_by_number(values["phone_number"])
            if other and other["owner_id"] != user["id"]:
                raise HTTPException(status_code=409, detail="That phone number is already used by another business.")
        existing = await business_by_owner(user["id"])
        if existing:
            rows = await _db("PATCH", f"ap_businesses?id=eq.{existing['id']}", values, prefer="return=representation")
        else:
            rows = await _db("POST", "ap_businesses", {**values, "owner_id": user["id"]}, prefer="return=representation")
        return {"business": rows[0] if rows else None}

    @app.get("/api/ap/conversations")
    async def ap_conversations(authorization: str = Header(default="")):
        user = await current_user(authorization)
        biz = await business_by_owner(user["id"])
        if not biz:
            return {"conversations": []}
        rows = await _db("GET", f"ap_conversations?business_id=eq.{biz['id']}&select=*&order=created_at.desc&limit=100")
        return {"conversations": [r for r in rows if any(m.get("who") == "customer" for m in (r.get("messages") or []))]}

    @app.post("/api/ap/conversations/{cid}/done")
    async def ap_mark_done(cid: str, authorization: str = Header(default="")):
        user = await current_user(authorization)
        biz = await business_by_owner(user["id"])
        if not biz or not _uuid_ok(cid):
            raise HTTPException(status_code=404, detail="Not found.")
        await _db("PATCH", f"ap_conversations?id=eq.{cid}&business_id=eq.{biz['id']}", {"status": "done"})
        return {"ok": True}

    # ---- booking and calendar

    @app.post("/api/ap/booking")
    async def ap_save_booking(req: BookingSettings, authorization: str = Header(default="")):
        user = await current_user(authorization)
        biz = await business_by_owner(user["id"])
        if not biz:
            raise HTTPException(status_code=400, detail="Save your setup first.")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(req.timezone)
        except Exception:
            raise HTTPException(status_code=400, detail="Pick a time zone from the list.")
        rows = await _db("PATCH", f"ap_businesses?id=eq.{biz['id']}", {
            "booking_on": req.booking_on, "appt_minutes": req.appt_minutes, "availability": _clean_hours(req.availability),
            "timezone": req.timezone, "book_days_ahead": req.book_days_ahead, "updated_at": datetime.now(timezone.utc).isoformat()},
            prefer="return=representation")
        return {"business": rows[0] if rows else None}

    @app.get("/api/ap/appointments")
    async def ap_appointments(authorization: str = Header(default="")):
        user = await current_user(authorization)
        biz = await business_by_owner(user["id"])
        if not biz:
            return {"appointments": []}
        start = datetime.now(timezone.utc) - timedelta(days=1)
        rows = await booked_between(biz["id"], start, start + timedelta(days=120))
        return {"appointments": rows, "timezone": biz.get("timezone"),
                "calendar_url": f"{PUBLIC_API_URL}/api/ap/calendar/{biz['id']}.ics?key={biz.get('calendar_token', '')}"}

    @app.post("/api/ap/appointments")
    async def ap_add_appointment(req: BookRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        biz = await business_by_owner(user["id"])
        if not biz:
            raise HTTPException(status_code=400, detail="Save your setup first.")
        try:
            when = datetime.strptime(req.start, "%Y-%m-%dT%H:%M").replace(tzinfo=_tz(biz))
        except ValueError:
            raise HTTPException(status_code=400, detail="Pick a day and time.")
        appt = await book_slot(biz, when, req.name.strip(), _clean_phone(req.phone) or req.phone.strip(), req.email.strip(),
                               req.service.strip(), req.notes.strip(), "owner")
        return {"appointment": appt}

    @app.post("/api/ap/appointments/{aid}/cancel")
    async def ap_cancel_appointment(aid: str, authorization: str = Header(default="")):
        user = await current_user(authorization)
        biz = await business_by_owner(user["id"])
        if not biz or not _uuid_ok(aid):
            raise HTTPException(status_code=404, detail="Not found.")
        await _db("PATCH", f"ap_appointments?id=eq.{aid}&business_id=eq.{biz['id']}", {"status": "cancelled"})
        return {"ok": True}

    @app.get("/api/ap/slots/{bid}")
    async def ap_slots(bid: str, request: Request, day: str = ""):
        _limit("slots:" + (request.client.host if request.client else "?"), 60)
        biz = await business_by_id(bid)
        if not biz or not biz.get("booking_on"):
            raise HTTPException(status_code=404, detail="Online booking isn't turned on for this business.")
        tz = _tz(biz)
        if day:
            times = await open_slots(biz, only_day=day)
            return {"day": day, "times": [{"start": t.isoformat(), "label": t.strftime("%-I:%M %p")} for t in times]}
        upcoming = await open_slots(biz)
        days = sorted({t.strftime("%Y-%m-%d") for t in upcoming})
        return {"name": biz.get("name") or "Book an appointment", "color": biz.get("color") or "#2563eb",
                "minutes": biz.get("appt_minutes") or 60, "timezone": str(tz),
                "days": [{"day": d, "label": datetime.strptime(d, "%Y-%m-%d").strftime("%a %b %-d")} for d in days]}

    @app.post("/api/ap/book/{bid}")
    async def ap_book(bid: str, req: BookRequest, request: Request):
        _limit("book:" + (request.client.host if request.client else "?"), 6)
        biz = await business_by_id(bid)
        if not biz or not biz.get("booking_on"):
            raise HTTPException(status_code=404, detail="Online booking isn't turned on for this business.")
        if not (_clean_phone(req.phone) or "@" in req.email):
            raise HTTPException(status_code=400, detail="Add a phone number or email so they can reach you.")
        try:
            when = _parse_ts(req.start)
        except ValueError:
            raise HTTPException(status_code=400, detail="Pick a time.")
        appt = await book_slot(biz, when, req.name.strip(), _clean_phone(req.phone), req.email.strip(),
                               req.service.strip(), req.notes.strip(), "page")
        return {"ok": True, "when": say_time(_parse_ts(appt["starts_at"]).astimezone(_tz(biz)))}

    @app.get("/api/ap/calendar/{bid}.ics")
    async def ap_calendar(bid: str, key: str = ""):
        """A calendar feed the owner adds to their phone (iPhone, Outlook, any calendar app)."""
        biz = await business_by_id(bid)
        if not biz or not key or not _hmac_eq(key, biz.get("calendar_token") or ""):
            raise HTTPException(status_code=404, detail="Not found.")
        start = datetime.now(timezone.utc) - timedelta(days=30)
        rows = await booked_between(biz["id"], start, start + timedelta(days=150))
        fmt = lambda v: _parse_ts(v).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//AnswerPro//Appointments//EN",
                 f"X-WR-CALNAME:{_ics_escape((biz.get('name') or 'AnswerPro') + ' appointments')}"]
        for r in rows:
            desc = f"Phone: {r.get('customer_phone') or '-'}\nEmail: {r.get('customer_email') or '-'}\n{r.get('notes') or ''}"
            lines += ["BEGIN:VEVENT", f"UID:{r['id']}@answerpro", f"DTSTAMP:{fmt(r['starts_at'])}", f"DTSTART:{fmt(r['starts_at'])}",
                      f"DTEND:{fmt(r['ends_at'])}", f"SUMMARY:{_ics_escape((r.get('customer_name') or 'Appointment') + (' - ' + r['service'] if r.get('service') else ''))}",
                      f"DESCRIPTION:{_ics_escape(desc)}", "END:VEVENT"]
        lines.append("END:VCALENDAR")
        return Response(content="\r\n".join(lines) + "\r\n", media_type="text/calendar")

    # ---- website chat (public: anyone on the business's chat page or website bubble)

    @app.get("/api/ap/public/{bid}")
    async def ap_public(bid: str):
        biz = await business_by_id(bid)
        if not biz:
            raise HTTPException(status_code=404, detail="This receptionist isn't set up yet.")
        main = primary_lang(biz)
        first = line(main, "chat", biz.get("name"))
        hints = [line(l, "hint") for l in biz_langs(biz) if l != main]
        if hints:
            first += "\n" + "\n".join(hints)
        return {"name": biz.get("name") or "Receptionist", "greeting": first, "color": biz.get("color") or "#2563eb"}

    @app.post("/api/ap/chat/{bid}")
    async def ap_chat(bid: str, req: ChatRequest, request: Request):
        ip = request.client.host if request.client else "?"
        _limit(f"ip:{ip}", 30)
        _limit(f"s:{req.session}", 12)
        biz = await business_by_id(bid)
        if not biz:
            raise HTTPException(status_code=404, detail="This receptionist isn't set up yet.")
        said = re.sub(r"\s+", " ", req.message).strip()
        if not said:
            raise HTTPException(status_code=400, detail="Type a message first.")
        conv = await get_conversation(biz["id"], "chat-" + req.session, "chat")
        if conv.get("status") != "open":
            await save_conversation(conv, {"status": "open", "notified": False})
        if not conv.get("messages"):
            await save_conversation(conv, {"messages": [{"who": "receptionist", "text": (await ap_public(bid))["greeting"], "at": int(time.time())}]})
        out = await receptionist_turn(biz, conv, "chat", said)
        return {"reply": out["reply"], "done": out["done"]}

    # ---- phone calls (Twilio webhooks, checked with Twilio's signature)

    @app.post("/api/ap/voice")
    async def ap_voice(request: Request):
        p = await twilio_params(request)
        biz = await business_by_number(p.get("To", ""))
        if not biz:
            return _xml(_say("Sorry, this number isn't set up yet. Goodbye.") + "<Hangup/>")
        conv = await get_conversation(biz["id"], "call-" + p.get("CallSid", "")[:64], "phone", _clean_phone(p.get("From", "")))
        lang = primary_lang(biz)
        plan = await plan_for_owner(biz["owner_id"])
        if await minutes_used(biz["id"]) >= plan["minutes"]:
            _log().info("AnswerPro %s is out of call minutes (%s)", biz["id"][:8], plan["label"])
            if biz.get("owner_phone"):
                return _xml(_say(line(lang, "hold"), lang)
                            + f'<Dial callerId="{xml_escape(biz["phone_number"])}" timeout="25">{xml_escape(biz["owner_phone"])}</Dial>'
                            + _say(line(lang, "noanswer"), lang))
            return _xml(_say(line(lang, "trouble"), lang) + "<Hangup/>")
        hello = greeting_for(biz, lang)
        await save_conversation(conv, {"language": lang, "messages": [{"who": "receptionist", "text": hello, "at": int(time.time())}]})
        others = [l for l in biz_langs(biz) if l != lang]
        menu = "".join(_say(line(l, "menu"), l) for l in others)
        return _xml(_gather(_say(hello, lang) + menu, 0, lang, menu=bool(others)))

    @app.post("/api/ap/voice/turn")
    async def ap_voice_turn(request: Request, t: int = 0):
        p = await twilio_params(request)
        biz = await business_by_number(p.get("To", ""))
        if not biz:
            return _xml("<Hangup/>")
        conv = await get_conversation(biz["id"], "call-" + p.get("CallSid", "")[:64], "phone", _clean_phone(p.get("From", "")))
        asyncio.create_task(track_call_time(conv))
        said = re.sub(r"\s+", " ", p.get("SpeechResult", "")).strip()
        lang = conv.get("language") or "en"
        langs = biz_langs(biz)
        # Switching language: a menu digit, or saying the language's name.
        pick = next((l for l in langs if p.get("Digits") == LANGS[l][1]), None)
        if not pick and said and len(said) < 40:
            low = said.lower()
            pick = next((l for l in langs if l != lang and any(w in low for w in SWITCH_WORDS.get(l, []))), None)
        if pick:
            hello = line(pick, "hello", biz.get("name"))
            msgs = list(conv.get("messages") or []) + [{"who": "receptionist", "text": hello, "at": int(time.time())}]
            await save_conversation(conv, {"language": pick, "messages": msgs})
            return _xml(_gather(_say(hello, pick), 0, pick))
        if not said:
            if t >= 2:
                asyncio.create_task(notify_owner(biz, conv))
                return _xml(_say(line(lang, "bye"), lang) + "<Hangup/>")
            return _xml(_gather(_say(line(lang, "again"), lang), t, lang))
        try:
            out = await receptionist_turn(biz, conv, "phone", said)
        except HTTPException:
            asyncio.create_task(notify_owner(biz, conv))
            return _xml(_say(line(lang, "trouble"), lang) + "<Hangup/>")
        if out["urgent"] and biz.get("transfer_urgent") and biz.get("owner_phone"):
            asyncio.create_task(notify_owner(biz, conv))
            return _xml(_say(out["reply"] + " " + line(lang, "hold"), lang)
                        + f'<Dial callerId="{xml_escape(biz["phone_number"])}" timeout="25">{xml_escape(biz["owner_phone"])}</Dial>'
                        + _say(line(lang, "noanswer"), lang))
        if out["done"]:
            return _xml(_say(out["reply"], lang) + "<Hangup/>")
        return _xml(_gather(_say(out["reply"], lang), 0, lang))
