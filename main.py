import os
import asyncio
from typing import Optional
import re
import logging
import time
import httpx
import stripe
import smtplib
from email.utils import formataddr
from email.message import EmailMessage
from datetime import datetime, timezone
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, field_validator

app = FastAPI(title="CashCow Reviews API")
logger = logging.getLogger("uvicorn.error")

# Locked to the real site(s) instead of "*". A wildcard origin doesn't stop a
# server-to-server bot from posting fake reviews, but it does stop random
# other websites from embedding this API in their own pages and riding on
# it — and it costs nothing to tighten. Add any other real domains this API
# is called from (a staging URL, etc.) to this list.
ALLOWED_ORIGINS = [
    "https://cashcowai.online",
    "https://www.cashcowai.online",
    "https://integrity-records-platform.onrender.com",  # Render address of the same site
    "https://mybillpilot.onrender.com",                 # MyBillPilot app (Premium checkout)
    "https://my-health-check-scan.onrender.com",        # My Health Check Scan app (Premium checkout)
    "https://my-home-kitchen-remedies.onrender.com",    # My Home Kitchen Remedies app (Premium checkout)
    "https://my-letter-helper.onrender.com",            # My Letter Helper app (Premium checkout)
    "https://my-recall-check.onrender.com",             # My Recall Check app (Premium checkout, recall lookups)
    "https://my-caregiver-circle.onrender.com",         # My Caregiver Circle app (shared care circles)
    "https://my-fix-it-helper.onrender.com",            # My Fix-It Helper app (Premium checkout)
    "https://my-shopping-helper.onrender.com",          # My Shopping Helper app (Premium checkout)
    "https://cashcow-mail.onrender.com",                # CashCow Mail dashboard (admins only)
    "https://scamshield-email-guard.onrender.com",      # ScamShield Email Guard (part of ScamShield Premium)
    "https://cashcow-ecommerce.onrender.com",           # CashCow eCommerce control dashboard (admins only)
    "https://integrity-records-app.onrender.com",       # Integrity Records app (ringtone checkout)
    "https://siftflow-e7oj.onrender.com",               # SiftFlow app (siftflow.py)
    "https://answerpro.onrender.com",                   # AnswerPro app (answerpro.py)
    "https://cashcow-business.onrender.com",            # CashCow Business app (business.py)
    "https://messengerangelhelper.com",                 # All Things Biblical shop app (atb.py)
    "https://www.messengerangelhelper.com",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)


# --- Simple in-memory rate limiter ---
# Works because this runs as a single long-lived Render web service, not
# serverless functions — counts persist across requests on the one
# instance. If this ever scales to multiple instances, swap this for a
# shared store (Redis, a Supabase table, etc.).
_request_log: dict[str, list[float]] = {}
RATE_LIMIT = 5           # max submissions
RATE_WINDOW_SECONDS = 60 # per this many seconds, per IP


def check_rate_limit(request: Request):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    hits = [t for t in _request_log.get(ip, []) if now - t < RATE_WINDOW_SECONDS]
    if len(hits) >= RATE_LIMIT:
        raise HTTPException(status_code=429, detail="Too many reviews submitted — please slow down.")
    hits.append(now)
    _request_log[ip] = hits


# Reject anything that looks like it's trying to inject markup. The
# frontend also escapes review text before rendering it (defense in
# depth), but rejecting it here means it never even reaches storage.
HTML_TAG_RE = re.compile(r"[<>]")


class ReviewRequest(BaseModel):
    name: str
    product: str  # "ScamShield", "Encompass", "Integrity Records", or "General"
    rating: int  # 1-5
    comment: str

    @field_validator("name", "product", "comment")
    @classmethod
    def no_markup(cls, v: str) -> str:
        if HTML_TAG_RE.search(v):
            raise ValueError("Field cannot contain '<' or '>' characters.")
        return v

    @field_validator("name", "comment")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Field cannot be blank.")
        return v


# --- Supabase config ---
# Get these from your Supabase project: Settings -> API
SUPABASE_URL = os.environ.get("SUPABASE_URL", "REPLACE_WITH_REAL_URL")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "REPLACE_WITH_REAL_KEY")


def supabase_headers():
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
    }


@app.get("/")
def root():
    return {"status": "CashCow Reviews API is running"}


# --- Hire-me lead capture ---
# Emails leads straight to your own inbox over Gmail's SMTP, using your own
# Gmail account and an app password — no third-party form service, nothing
# to sign up for, and nothing to check anywhere else. Set these on Render:
# Environment -> Add Environment Variable.
LEAD_GMAIL_ADDRESS = os.environ.get("LEAD_GMAIL_ADDRESS", "")       # e.g. cashcowaiadmin@gmail.com
LEAD_GMAIL_APP_PASSWORD = os.environ.get("LEAD_GMAIL_APP_PASSWORD", "")  # 16-char Gmail app password
LEAD_NOTIFY_TO = os.environ.get("LEAD_NOTIFY_TO", LEAD_GMAIL_ADDRESS)
# Startup check (logs only whether each setting is present, never the values).
logger.info("Lead email config: address set=%s, app password set=%s",
            bool(LEAD_GMAIL_ADDRESS), bool(LEAD_GMAIL_APP_PASSWORD))


class LeadRequest(BaseModel):
    name: str
    email: EmailStr
    message: str
    phone: str = ""      # optional (chat receptionist)
    source: str = ""     # where it came from: hire, chat, allaccess...
    topic: str = ""      # what it's about, e.g. "Hire me", "Help with an app"
    company: str = ""    # optional business name or website (screened leads)
    screen: dict = {}    # screening answers from the chat (see LEAD_SCREEN)
    hp: str = ""         # hidden "honeypot" field: people never fill it in, spam bots do
    elapsed: int = 0     # milliseconds the form was open before sending
    news: bool = False   # ticked "Send me CashCow news": gets the confirm email, then the welcome email

    @field_validator("name", "message", "phone", "source", "topic", "company")
    @classmethod
    def no_markup_lead(cls, v: str) -> str:
        if HTML_TAG_RE.search(v):
            raise ValueError("Field cannot contain '<' or '>' characters.")
        return v

    @field_validator("name", "message")
    @classmethod
    def not_blank_lead(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Field cannot be blank.")
        return v


LEAD_SOURCES = {
    "hire": "the Hire Me page on cashcowai.online",
    "chat": "the chat receptionist on cashcowai.online",
    "allaccess": "the All Access sign-up on cashcowai.online",
    "phone": "the CashCow phone line",
}


# --- Lead screening ---
# The chat asks business leads four tap-to-answer questions before the contact form.
# Each answer is worth points; red flags (fake-looking details, spammy messages)
# take points away. The grade goes in the email subject so you can see at a glance
# who to call first. Only these answers are accepted; anything else is ignored.
LEAD_SCREEN = {
    "need": {"rebrand": ("Rebrand one of our apps", 25), "custom": ("A new custom app", 25),
             "buy": ("Buy an app outright", 25), "curious": ("Just looking around", 0)},
    "who": {"owner": ("Owns or runs the business", 25), "staff": ("Works at the business", 15),
            "personal": ("Personal project", 5)},
    "budget": {"u500": ("Under $500", 0), "500": ("$500–$2,000", 10), "2k": ("$2,000–$10,000", 20),
               "10k": ("$10,000+", 25), "unsure": ("Not sure yet", 8)},
    "when": {"now": ("Within a month", 20), "soon": ("1–3 months", 15), "later": ("Just exploring", 5)},
}
LEAD_SCREEN_LABELS = {"need": "Wants", "who": "Business", "budget": "Budget", "when": "Timeline"}
DISPOSABLE_EMAIL_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "temp-mail.org",
    "yopmail.com", "trashmail.com", "getnada.com", "sharklasers.com", "throwawaymail.com",
    "dispostable.com", "maildrop.cc", "fakeinbox.com", "mintemail.com", "emailondeck.com",
    "moakt.com", "tempail.com", "mohmal.com", "burnermail.io", "spamgourmet.com",
}
SPAM_WORDS_RE = re.compile(r"\b(seo|backlinks?|crypto|bitcoin|forex|casino|viagra|loan offer|guest post|rank your (site|website)|web traffic|investment opportunity)\b", re.I)


def clean_screen(raw) -> dict:
    out = {}
    if isinstance(raw, dict):
        for key, options in LEAD_SCREEN.items():
            v = raw.get(key)
            if isinstance(v, str) and v in options:
                out[key] = v
    return out


def grade_lead(name: str, email: str, message: str, phone: str, company: str, screen: dict):
    """Returns (grade, score, reasons, flags). Grade is Hot, Warm, Cold or Unscreened."""
    score, reasons, flags = 0, [], []
    for key, value in screen.items():
        label, pts = LEAD_SCREEN[key][value]
        score += pts
    if phone and len(re.sub(r"\D", "", phone)) >= 10:
        score += 5
        reasons.append("left a phone number")
    if company:
        score += 5
        reasons.append("gave a business name or website")
    if len(message) >= 40:
        score += 5
        reasons.append("described the project")

    domain = email.rsplit("@", 1)[-1].lower()
    if domain in DISPOSABLE_EMAIL_DOMAINS:
        flags.append("throwaway email address")
    letters = re.sub(r"[^a-z]", "", name.lower())
    if len(letters) < 2 or re.search(r"\d{3,}", name):
        flags.append("name looks fake")
    if re.search(r"https?://|www\.", message, re.I):
        flags.append("message contains links")
    if SPAM_WORDS_RE.search(message):
        flags.append("sounds like a sales pitch or spam")
    words = re.findall(r"[A-Za-z]{3,}", message)
    if words and sum(1 for w in words if not re.search(r"[aeiouy]", w, re.I)) / len(words) > 0.4:
        flags.append("message looks like gibberish")
    if len(message) >= 20 and message.upper() == message and re.search(r"[A-Z]{8,}", message):
        flags.append("all capital letters")
    score -= 20 * len(flags)

    if screen.get("need") == "curious":
        flags.append("said they're just looking around")
    if screen.get("budget") == "u500":
        reasons.append("budget under $500")

    if not screen:
        return "Unscreened", max(score, 0), reasons, flags
    grade = "Hot" if score >= 80 else "Warm" if score >= 40 else "Cold"
    if screen.get("need") == "curious":
        grade = "Cold"
    return grade, max(score, 0), reasons, flags


GRADE_TAGS = {"Hot": "🔥 HOT", "Warm": "WARM", "Cold": "Cold (low priority)", "Unscreened": "New"}


def _ses_ok():
    try:
        import mail as _mail
        return bool(_mail.ses_ready())
    except Exception:
        return False


def _gmail_send(msg):
    """Gmail over SSL (465); if Gmail closes that connection, try STARTTLS (587), then Amazon SES."""
    last = None
    # No Gmail app password on Render: skip Gmail and go straight to Amazon SES.
    for attempt in (("ssl", "starttls") if LEAD_GMAIL_APP_PASSWORD else ()):
        try:
            if attempt == "ssl":
                with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
                    smtp.login(LEAD_GMAIL_ADDRESS, LEAD_GMAIL_APP_PASSWORD)
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as smtp:
                    smtp.starttls()
                    smtp.login(LEAD_GMAIL_ADDRESS, LEAD_GMAIL_APP_PASSWORD)
                    smtp.send_message(msg)
            return
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError) as e:
            last = e
    try:                       # last resort: Amazon SES (CashCow Mail's sender)
        import mail as _mail
        if _mail.ses_ready():
            to = [a.strip() for a in ",".join(filter(None, [msg.get("To", ""), msg.get("Bcc", "")])).split(",") if "@" in a]
            del msg["Bcc"]
            del msg["From"]
            msg["From"] = os.environ.get("MAIL_FROM") or "CashCow <news@cashcowai.online>"
            for t in to:
                import email.utils as _eu
                asyncio.run(_mail.ses_send_raw(msg.as_bytes(), _eu.parseaddr(t)[1]))
            return
    except Exception as e:
        last = e
    raise last or RuntimeError("Email couldn't be sent.")


def send_lead_email(name: str, email: str, message: str, source: str = "hire", phone: str = "", topic: str = "",
                    company: str = "", screen: dict = None, graded: tuple = None):
    if not LEAD_NOTIFY_TO or not (LEAD_GMAIL_APP_PASSWORD or _ses_ok()):
        raise RuntimeError("Lead email isn't configured yet.")

    where = LEAD_SOURCES.get(source, LEAD_SOURCES["hire"])
    msg = EmailMessage()
    screen = screen or {}
    if graded:
        grade, score, reasons, flags = graded
        bits = [LEAD_SCREEN[k][screen[k]][0] for k in ("need", "budget", "when") if k in screen]
        msg["Subject"] = f"{GRADE_TAGS[grade]} lead — {name}" + (f" ({', '.join(bits)})" if bits else (f" ({topic})" if topic else ""))
    else:
        msg["Subject"] = f"New CashCow lead — {name}" + (f" ({topic})" if topic else "")
    msg["From"] = LEAD_GMAIL_ADDRESS
    msg["To"] = LEAD_NOTIFY_TO
    if email:
        msg["Reply-To"] = email
    lines = [f"New message from {where}", "", f"Name: {name}"]
    if email:
        lines.append(f"Email: {email}")
    if phone:
        lines.append(f"Phone: {phone}")
    if topic:
        lines.append(f"About: {topic}")
    if company:
        lines.append(f"Business: {company}")
    if graded:
        grade, score, reasons, flags = graded
        lines += ["", f"Lead grade: {grade} ({score} points)"]
        for key in ("need", "who", "budget", "when"):
            if key in screen:
                lines.append(f"  {LEAD_SCREEN_LABELS[key]}: {LEAD_SCREEN[key][screen[key]][0]}")
        if reasons:
            lines.append("  Plus: " + "; ".join(reasons))
        if flags:
            lines.append("  Watch out: " + "; ".join(flags))
    lines += ["", "Message:", message, ""]
    msg.set_content("\n".join(lines))

    _gmail_send(msg)


# --- Instant lead alerts to your cell: a phone call now, a text once texting is registered ---
# Render settings:
#   TWILIO_ACCOUNT_SID   your Twilio Account SID (starts with AC); TWILIO_AUTH_TOKEN is already set
#   LEAD_ALERT_TO        your cell number, like +12145551234
#   LEAD_ALERT_FROM      the Twilio number that calls or texts you (default +19457775177)
#   LEAD_ALERT_MODE      call (default), sms (after A2P 10DLC texting registration is approved), both, or off
#   LEAD_ALERT_QUIET     hours with no calls, like 22-7 (default: 10 PM to 7 AM Central); texts and emails still go out
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
LEAD_ALERT_TO = re.sub(r"[^0-9+]", "", os.environ.get("LEAD_ALERT_TO", ""))
LEAD_ALERT_FROM = re.sub(r"[^0-9+]", "", os.environ.get("LEAD_ALERT_FROM", "") or "+19457775177")
LEAD_ALERT_MODE = (os.environ.get("LEAD_ALERT_MODE", "") or "call").strip().lower()
LEAD_ALERT_QUIET = (os.environ.get("LEAD_ALERT_QUIET", "") or "22-7").strip()
_last_alert_call = {"t": 0.0}
_twilio_sid_seen: dict = {}      # the account that owns the phone number, learned from incoming calls


def _quiet_now() -> bool:
    try:
        from zoneinfo import ZoneInfo
        start, end = (int(x) for x in LEAD_ALERT_QUIET.split("-"))
        h = datetime.now(ZoneInfo("America/Chicago")).hour
        return (start <= h or h < end) if start > end else (start <= h < end)
    except (ValueError, ImportError):
        return False


async def lead_alert(who: str, contact: str, said: str, source: str):
    """Call and/or text the owner about a new lead. Never raises; the lead email already went out."""
    sid = _twilio_sid_seen.get("sid") or TWILIO_ACCOUNT_SID
    if not (sid and TWILIO_AUTH_TOKEN and LEAD_ALERT_TO) or LEAD_ALERT_MODE == "off":
        return
    said = re.sub(r"\s+", " ", said or "").strip()
    base = f"https://api.twilio.com/2010-04-01/Accounts/{sid}"
    try:
        async with httpx.AsyncClient(timeout=15, auth=(sid, TWILIO_AUTH_TOKEN)) as client:
            if LEAD_ALERT_MODE in ("sms", "both"):
                body = f"📞 New CashCow lead ({source}): {who}" + (f" · {contact}" if contact else "") + (f"\n“{said[:300]}”" if said else "")
                r = await client.post(f"{base}/Messages.json", data={"To": LEAD_ALERT_TO, "From": LEAD_ALERT_FROM, "Body": body[:600]})
                if r.status_code >= 300:
                    logger.error("Lead text not sent: %s %s", r.status_code, r.text[:200])
            if LEAD_ALERT_MODE in ("call", "both") and not _quiet_now() and time.time() - _last_alert_call["t"] > 180:
                _last_alert_call["t"] = time.time()
                digits = re.sub(r"\D", "", contact or "")[-10:]
                spoken_contact = (", ".join([" ".join(digits[:3]), " ".join(digits[3:6]), " ".join(digits[6:])])
                                  if len(digits) == 10 and not "@" in (contact or "") else contact)
                text = (f"New CashCow lead from {who}. " + (f"Contact: {spoken_contact}. " if contact else "")
                        + (f"They said: {said[:400]}" if said else "Check your email for details."))
                twiml = (f'<Response><Pause length="1"/><Say voice="{VOICE}">{_xml_escape(text)}</Say><Pause length="1"/>'
                         f'<Say voice="{VOICE}">Again. {_xml_escape(text)}</Say><Say voice="{VOICE}">The full message is in your email. Goodbye.</Say></Response>')
                r = await client.post(f"{base}/Calls.json", data={"To": LEAD_ALERT_TO, "From": LEAD_ALERT_FROM, "Twiml": twiml})
                if r.status_code >= 300:
                    logger.error("Lead alert call not placed: %s %s", r.status_code, r.text[:200])
    except Exception as e:
        logger.error("Lead alert failed: %s", type(e).__name__)


@app.post("/api/leads")
async def submit_lead(payload: LeadRequest, request: Request):
    check_rate_limit(request)

    name = payload.name.strip()[:80]
    email = str(payload.email).strip()[:120]
    message = payload.message.strip()[:2000]
    phone = re.sub(r"[^0-9+()\-. ]", "", payload.phone)[:30].strip()
    source = payload.source.strip().lower()[:20]
    source = source if source in LEAD_SOURCES and source != "phone" else "hire"
    topic = payload.topic.strip()[:60]
    company = payload.company.strip()[:100]
    screen = clean_screen(payload.screen)

    # Spam bots fill in the hidden field or send the form instantly. Tell them it worked
    # (so they don't retry) but send nothing.
    if payload.hp.strip() or 0 < payload.elapsed < 2500:
        logger.info("Lead dropped as likely spam (hidden field filled or sent too fast).")
        return {"success": True}

    sales = source == "hire" or topic.lower().startswith("hire") or bool(screen)
    graded = grade_lead(name, email, message, phone, company, screen) if sales else None

    if payload.news:
        asyncio.create_task(lead_to_mail_list(email, name, request.client.host if request.client else ""))

    lead_row = {"source": source, "name": name, "email": email, "phone": phone, "company": company,
                "topic": topic, "message": message, "grade": (graded[0] if graded else None)}
    try:
        await asyncio.to_thread(send_lead_email, name, email, message, source=source, phone=phone, topic=topic,
                                company=company, screen=screen, graded=graded)
        asyncio.create_task(save_lead({**lead_row, "emailed": True}))
    except RuntimeError:
        asyncio.create_task(save_lead(lead_row))
        logger.error("Lead email NOT sent: no Gmail app password and Amazon SES isn't ready.")
        return {"success": False, "error": "Lead email isn't configured yet."}
    except Exception as e:
        logger.error("Lead email NOT sent: %s: %s", type(e).__name__, e)
        asyncio.create_task(save_lead(lead_row))
        short = {"hire": "Hire Me page", "chat": "website chat", "allaccess": "All Access sign-up"}.get(source, source)
        asyncio.create_task(lead_alert(name or "a website visitor", phone or email, message, short))
        return {"success": False, "error": "Could not send that right now — please try again."}

    short = {"hire": "Hire Me page", "chat": "website chat", "allaccess": "All Access sign-up"}.get(source, source)
    asyncio.create_task(lead_alert(name or "a website visitor", phone or email, message, short))
    return {"success": True}


async def lead_to_mail_list(email: str, name: str, ip: str):
    """Lead ticked the news box: add them to CashCow Mail (tag "cashcow") and send the confirm email."""
    try:
        await cashcow_mail.start_subscribe(email, name, ["cashcow"], "lead", ip)
    except Exception as e:
        logger.error("Lead not added to CashCow Mail: %s", type(e).__name__)


async def save_lead(row: dict):
    """Keeps a permanent copy of every lead in Supabase (table cashcow_leads), even if the email is lost."""
    if not (AUTH_SUPABASE_URL and AUTH_SUPABASE_SERVICE_KEY):
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{AUTH_SUPABASE_URL}/rest/v1/cashcow_leads",
                                  headers={**_auth_headers(), "Prefer": "return=minimal"}, json=row)
        if r.status_code >= 300:
            logger.error("Lead not saved to Supabase: %s %s", r.status_code, r.text[:200])
    except Exception as e:
        logger.error("Lead not saved to Supabase: %s", e)


# --- Stripe checkout ---
# Set these on Render: Environment -> Add Environment Variable.
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
stripe.api_key = STRIPE_SECRET_KEY

SITE_URL = "https://cashcowai.online"

# CashCow's own bundled rent/lease/buy plans. Prices are built inline here
# (price_data) rather than referencing pre-created Stripe Price IDs, so
# nothing extra needs to be set up in the Stripe dashboard beyond the
# secret key — change a price here and it takes effect on the next
# checkout, no dashboard trip required.
PLANS = {
    # --- CashCow All Access: Premium in every CashCow app, including ScamShield Premium.
    # Needs a signed-in CashCow account, because it unlocks Premium across apps.
    "rent": {
        "label": "Monthly",
        "name": "CashCow All Access — Monthly",
        "amount": 3499,      # $34.99, in cents
        "mode": "subscription",
        "interval": "month",
        "grants": "allaccess",
    },
    "lease": {
        "label": "Yearly",
        "name": "CashCow All Access — Yearly",
        "amount": 29900,     # $299.00
        "mode": "subscription",
        "interval": "year",
        "grants": "allaccess",
    },
    "buy": {
        "label": "Lifetime",
        "name": "CashCow All Access — Lifetime",
        "amount": 49900,     # $499.00
        "mode": "payment",
        "interval": None,
        "grants": "allaccess",
    },
    # --- CashCow All Access Business: All Access + the business app + more AnswerPro minutes and texts.
    "biz_starter": {
        "label": "Business Starter",
        "name": "CashCow All Access Business — Starter",
        "amount": 7900,      # $79.00
        "mode": "subscription",
        "interval": "month",
        "grants": "business",
        "includes": "Everything in All Access, plus the CashCow business app and 300 AnswerPro call minutes a month.",
    },
    "biz_pro": {
        "label": "Business Pro",
        "name": "CashCow All Access Business — Pro",
        "amount": 9900,      # $99.00
        "mode": "subscription",
        "interval": "month",
        "grants": "business",
        "includes": "Everything in All Access, plus the CashCow business app, 500 AnswerPro call minutes and 500 texts a month.",
    },
    "biz_plus": {
        "label": "Business Plus",
        "name": "CashCow All Access Business — Plus",
        "amount": 14900,     # $149.00
        "mode": "subscription",
        "interval": "month",
        "grants": "business",
        "includes": "Everything in All Access, plus the CashCow business app, 800 AnswerPro call minutes and 1,000 texts a month.",
    },
    # --- CashCow AI Staff: hire one AI worker at a time, or the whole staff (business app, AI Staff tab) ---
    **{f"ai_{k}": {"label": label, "name": f"CashCow AI Staff — {label}", "amount": cents, "mode": "subscription",
                   "interval": "month", "app": f"ai_{k}", "includes": inc}
       for k, label, cents, inc in [
           ("receptionist", "AI Receptionist", 3900, "AnswerPro with 200 call minutes a month: answers your calls and website chat, books appointments and texts you urgent calls."),
           ("inbox", "AI Inbox Assistant", 1900, "Puts real customers at the top of your email, so no lead waits."),
           ("billing", "AI Billing Clerk", 1900, "Unlimited quotes and invoices, with late payments chased for you."),
           ("reviews", "AI Review Manager", 1900, "Asks every paid customer for a review and sends happy ones to Google."),
           ("social", "AI Social Media Writer", 1900, "Writes a week of posts for your business from one sentence."),
           ("bookkeeper", "AI Bookkeeper", 1500, "Reads your receipt photos and sorts them for tax time."),
           ("bundle", "Full AI Staff bundle", 6900, "All 7 AI workers: receptionist (300 call minutes a month), inbox, billing, reviews, social, bookkeeper and office manager."),
       ]},
    # --- MyBillPilot Premium (sold separately, returns to the MyBillPilot app) ---
    "mbp_monthly": {
        "label": "Monthly",
        "name": "MyBillPilot Premium — Monthly",
        "amount": 499,       # $4.99
        "mode": "subscription",
        "interval": "month",
        "app": "mybillpilot",
    },
    "mbp_yearly": {
        "label": "Yearly",
        "name": "MyBillPilot Premium — Yearly",
        "amount": 4900,      # $49.00
        "mode": "subscription",
        "interval": "year",
        "app": "mybillpilot",
    },
    # --- My Health Check Scan Premium (returns to the My Health Check Scan app) ---
    "hcs_monthly": {
        "label": "Monthly",
        "name": "My Health Check Scan Premium — Monthly",
        "amount": 299,       # $2.99
        "mode": "subscription",
        "interval": "month",
        "app": "healthscan",
    },
    "hcs_yearly": {
        "label": "Yearly",
        "name": "My Health Check Scan Premium — Yearly",
        "amount": 1999,      # $19.99
        "mode": "subscription",
        "interval": "year",
        "app": "healthscan",
    },
    "hcs_lifetime": {
        "label": "Lifetime",
        "name": "My Health Check Scan Premium — Lifetime",
        "amount": 3999,      # $39.99, one-time
        "mode": "payment",
        "interval": None,
        "app": "healthscan",
    },
    # --- My Home Kitchen Remedies Premium (returns to the remedies app) ---
    "hkr_monthly": {
        "label": "Monthly",
        "name": "My Home Kitchen Remedies Premium — Monthly",
        "amount": 199,       # $1.99
        "mode": "subscription",
        "interval": "month",
        "app": "homeremedy",
    },
    "hkr_yearly": {
        "label": "Yearly",
        "name": "My Home Kitchen Remedies Premium — Yearly",
        "amount": 1499,      # $14.99
        "mode": "subscription",
        "interval": "year",
        "app": "homeremedy",
    },
    "hkr_lifetime": {
        "label": "Lifetime",
        "name": "My Home Kitchen Remedies Premium — Lifetime",
        "amount": 2999,      # $29.99, one-time
        "mode": "payment",
        "interval": None,
        "app": "homeremedy",
    },
    # --- My Letter Helper Premium (returns to the letter app) ---
    "mlh_monthly": {
        "label": "Monthly",
        "name": "My Letter Helper Premium — Monthly",
        "amount": 199,       # $1.99
        "mode": "subscription",
        "interval": "month",
        "app": "letterhelper",
    },
    "mlh_yearly": {
        "label": "Yearly",
        "name": "My Letter Helper Premium — Yearly",
        "amount": 1499,      # $14.99
        "mode": "subscription",
        "interval": "year",
        "app": "letterhelper",
    },
    "mlh_lifetime": {
        "label": "Lifetime",
        "name": "My Letter Helper Premium — Lifetime",
        "amount": 2999,      # $29.99, one-time
        "mode": "payment",
        "interval": None,
        "app": "letterhelper",
    },
    # --- My Recall Check Premium (returns to the recall app) ---
    "mrc_monthly": {
        "label": "Monthly",
        "name": "My Recall Check Premium — Monthly",
        "amount": 199,       # $1.99
        "mode": "subscription",
        "interval": "month",
        "app": "recallcheck",
    },
    "mrc_yearly": {
        "label": "Yearly",
        "name": "My Recall Check Premium — Yearly",
        "amount": 1499,      # $14.99
        "mode": "subscription",
        "interval": "year",
        "app": "recallcheck",
    },
    "mrc_lifetime": {
        "label": "Lifetime",
        "name": "My Recall Check Premium — Lifetime",
        "amount": 2999,      # $29.99, one-time
        "mode": "payment",
        "interval": None,
        "app": "recallcheck",
    },
    # --- My Caregiver Circle Premium (returns to the caregiver app) ---
    "cgc_monthly": {
        "label": "Monthly",
        "name": "My Caregiver Circle Premium — Monthly",
        "amount": 299,       # $2.99
        "mode": "subscription",
        "interval": "month",
        "app": "caregiver",
    },
    "cgc_yearly": {
        "label": "Yearly",
        "name": "My Caregiver Circle Premium — Yearly",
        "amount": 1999,      # $19.99
        "mode": "subscription",
        "interval": "year",
        "app": "caregiver",
    },
    "cgc_lifetime": {
        "label": "Lifetime",
        "name": "My Caregiver Circle Premium — Lifetime",
        "amount": 3999,      # $39.99, one-time
        "mode": "payment",
        "interval": None,
        "app": "caregiver",
    },
    # --- My Fix-It Helper Premium (returns to the fix-it app) ---
    "fih_monthly": {
        "label": "Monthly",
        "name": "My Fix-It Helper Premium — Monthly",
        "amount": 199,       # $1.99
        "mode": "subscription",
        "interval": "month",
        "app": "fixit",
    },
    "fih_yearly": {
        "label": "Yearly",
        "name": "My Fix-It Helper Premium — Yearly",
        "amount": 1499,      # $14.99
        "mode": "subscription",
        "interval": "year",
        "app": "fixit",
    },
    "fih_lifetime": {
        "label": "Lifetime",
        "name": "My Fix-It Helper Premium — Lifetime",
        "amount": 2999,      # $29.99, one-time
        "mode": "payment",
        "interval": None,
        "app": "fixit",
    },
    # --- My Shopping Helper Premium (returns to the shopping app) ---
    "msh_monthly": {
        "label": "Monthly",
        "name": "My Shopping Helper Premium — Monthly",
        "amount": 199,       # $1.99
        "mode": "subscription",
        "interval": "month",
        "app": "shopping",
    },
    "msh_yearly": {
        "label": "Yearly",
        "name": "My Shopping Helper Premium — Yearly",
        "amount": 1499,      # $14.99
        "mode": "subscription",
        "interval": "year",
        "app": "shopping",
    },
    "msh_lifetime": {
        "label": "Lifetime",
        "name": "My Shopping Helper Premium — Lifetime",
        "amount": 2999,      # $29.99, one-time
        "mode": "payment",
        "interval": None,
        "app": "shopping",
    },
    # --- ScamShield Premium (includes Email Guard; checkout from the Email Guard app) ---
    "ssp_monthly": {
        "label": "Monthly",
        "name": "ScamShield Premium — Monthly",
        "amount": 2900,      # $29.00
        "mode": "subscription",
        "interval": "month",
        "app": "scamshield",
    },
    "ssp_yearly": {
        "label": "Yearly",
        "name": "ScamShield Premium — Yearly",
        "amount": 24900,     # $249.00
        "mode": "subscription",
        "interval": "year",
        "app": "scamshield",
    },
    # --- Face clock full version: one-time, unlocks on the buyer's own devices ---
    "faceclock": {
        "label": "One time",
        "name": "Face clock — full version",
        "amount": 499,       # $4.99, one time
        "mode": "payment",
        "interval": None,
        "app": "faceclock",
    },
}

# What each purchase includes, shown under the plan name on Stripe's checkout page.
PLAN_INCLUDES = {
    "allaccess": "Premium in every CashCow app with a CashCow sign-in: ScamShield Premium (unlimited checks and Email Guard), "
                 "My Health Check Scan, My Home Kitchen Remedies, My Letter Helper, My Recall Check, My Caregiver Circle, "
                 "My Fix-It Helper, My Shopping Helper, AnswerPro (AI receptionist, 40 call minutes a month), LeadReplyRadar (leads first in your inbox), and every new CashCow app. Sign in with the same CashCow account in any app. "
                 "Not included: Encompass, Integrity Records, Fit-Rend-Base and Face clock (each sold separately).",
    "mybillpilot": "Unlimited bills and kids, plus every MyBillPilot Premium feature.",
    "healthscan": "Healthier swaps with side-by-side comparisons, your avoid list, and your full scan history.",
    "homeremedy": "My Remedies (save favorites), My Kitchen (see what you can make now), and a shopping list.",
    "letterhelper": "My Letters: save every letter, track sent dates, and get follow-up reminders.",
    "recallcheck": "Save up to 10 vehicles in My Garage, each re-checked for new recalls automatically.",
    "caregiver": "Circles of up to 10 people, up to 3 circles, and a printable care card. Covers everyone in your circle.",
    "fixit": "My Home: saved projects, a repair log with costs, and home maintenance reminders.",
    "shopping": "More lists, price notes with the best price you found, and restock reminders.",
    "scamshield": "Unlimited scam checks in every ScamShield tool, plus Email Guard automatic email protection.",
    "faceclock": "Your own photos with the cartoon look, the Christmas pack (Santa, Mrs. Claus, an elf, a reindeer and a snow frame) "
                 "and every holiday pack added later. Works on up to 3 of your devices.",
}


def plan_description(plan: dict) -> str:
    what = plan.get("includes") or PLAN_INCLUDES.get(plan.get("grants") or plan.get("app") or "", "")
    if plan["mode"] == "payment":
        term = "One-time payment, yours for life."
    else:
        term = f"Renews every {plan['interval']} until you cancel. Cancel anytime."
    return (what + " " + term).strip()


MYBILLPILOT_URL = os.environ.get("MYBILLPILOT_URL", "https://mybillpilot.onrender.com")
HEALTHSCAN_URL = os.environ.get("HEALTHSCAN_URL", "https://my-health-check-scan.onrender.com")
REMEDIES_URL = os.environ.get("REMEDIES_URL", "https://my-home-kitchen-remedies.onrender.com")
LETTERS_URL = os.environ.get("LETTERS_URL", "https://my-letter-helper.onrender.com")
RECALLS_URL = os.environ.get("RECALLS_URL", "https://my-recall-check.onrender.com")
CAREGIVER_URL = os.environ.get("CAREGIVER_URL", "https://my-caregiver-circle.onrender.com")
FIXIT_URL = os.environ.get("FIXIT_URL", "https://my-fix-it-helper.onrender.com")
SHOPPING_URL = os.environ.get("SHOPPING_URL", "https://my-shopping-helper.onrender.com")
GUARD_URL = os.environ.get("GUARD_APP_URL", "https://scamshield-email-guard.onrender.com")

# Apps that sell their own Premium through CashCow, and where Stripe sends people back.
APP_URLS = {
    "mybillpilot": MYBILLPILOT_URL,
    "healthscan": HEALTHSCAN_URL,
    "homeremedy": REMEDIES_URL,
    "letterhelper": LETTERS_URL,
    "recallcheck": RECALLS_URL,
    "caregiver": CAREGIVER_URL,
    "fixit": FIXIT_URL,
    "shopping": SHOPPING_URL,
    "scamshield": GUARD_URL,
    "faceclock": f"{SITE_URL}/faceclock",
    "leadreplyradar": os.environ.get("LEADREPLYRADAR_URL", "https://leadreplyradar-realtor.onrender.com"),
}

# Other places a checkout can start from, so people land back where they began.
RETURN_URLS = {
    **APP_URLS,
    "scamshield_web": os.environ.get("SCAMSHIELD_WEB_URL", "https://scamshield-app-x89o.onrender.com"),
    "scamguard": os.environ.get("SCAMGUARD_URL", "https://scamguard-global.onrender.com"),
    "aistaff": os.environ.get("BUSINESS_APP_URL", "https://cashcow-business.onrender.com"),
}
# Premium that apps can ask about: each app's own, plus All Access.
PREMIUM_KEYS = set(APP_URLS) | {"allaccess"}

# Sold separately: All Access never unlocks these.
ALLACCESS_EXCLUDED = {"faceclock", "encompass", "integrityrecords", "fitrendbase"}


# AI Staff workers that are whole apps: buying the worker (or the AI Staff bundle) unlocks that app too.
AI_STAFF_UNLOCKS = {"answerpro": ("ai_receptionist", "ai_bundle"), "leadreplyradar": ("ai_inbox", "ai_bundle")}


def unlocks_for(app: str) -> tuple:
    """Purchases that unlock this app: its own, plus All Access unless the app is sold separately."""
    base = (app,) if app in ALLACCESS_EXCLUDED else (app, "allaccess", "business")
    return base + AI_STAFF_UNLOCKS.get(app, ())


class CheckoutRequest(BaseModel):
    plan: str
    return_app: Optional[str] = None

    @field_validator("plan")
    @classmethod
    def known_plan(cls, v: str) -> str:
        if v not in PLANS:
            raise ValueError("Unknown plan.")
        return v


@app.get("/api/plans")
def get_plans():
    # Lets the cart page render live prices/labels without hardcoding
    # them a second time in the frontend.
    return {
        key: {"label": p["label"], "name": p["name"], "amount": p["amount"], "mode": p["mode"], "interval": p["interval"],
              "description": plan_description(p)}
        for key, p in PLANS.items()
        if not p.get("app") and p.get("enabled", True)  # app plans and unreleased bundle plans aren't listed
    }


@app.post("/api/create-checkout-session")
async def create_checkout_session(payload: CheckoutRequest, request: Request):
    check_rate_limit(request)

    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Payments aren't configured yet.")

    plan = PLANS[payload.plan]
    if not plan.get("enabled", True):
        raise HTTPException(status_code=400, detail="That plan isn't available yet.")

    # Signed in with a CashCow account? Then the purchase is tied to the account,
    # so Premium works on every device the person signs in on.
    user = await account_user(request.headers.get("authorization", ""))
    grants = plan.get("app") or plan.get("grants") or "cashcow"
    if plan.get("grants") in ("allaccess", "business") and not user:
        raise HTTPException(status_code=401, detail="Sign in to your CashCow account first, so All Access can unlock Premium in every app.")
    if str(plan.get("app", "")).startswith("ai_") and not user:
        raise HTTPException(status_code=401, detail="Sign in to the CashCow Business app first, so your AI staff is tied to your account.")
    price_data = {
        "currency": "usd",
        "product_data": {"name": plan["name"], "description": plan_description(plan)},
        "unit_amount": plan["amount"],
    }
    if plan["mode"] == "subscription":
        price_data["recurring"] = {"interval": plan["interval"]}

    # Stripe fills in {CHECKOUT_SESSION_ID}; the app or page confirms it with /api/verify-session.
    back = payload.return_app if payload.return_app in RETURN_URLS else plan.get("app")
    if back in RETURN_URLS:
        app_url = RETURN_URLS[back]
        success_url = f"{app_url}/?session_id={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{app_url}/"
    else:
        success_url = f"{SITE_URL}/success.html?plan={payload.plan}&session_id={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{SITE_URL}/cart.html?plan={payload.plan}"

    metadata = {"plan": payload.plan, "app": grants}
    extra = {}
    if user:
        metadata["user_id"] = user["id"]
        extra["client_reference_id"] = user["id"]
        if user.get("email"):
            extra["customer_email"] = user["email"]
    if plan["mode"] == "subscription":
        extra["subscription_data"] = {"metadata": metadata}

    try:
        session = stripe.checkout.Session.create(
            mode=plan["mode"],
            line_items=[{"price_data": price_data, "quantity": 1}],
            success_url=success_url,
            cancel_url=cancel_url,
            metadata=metadata,
            **extra,
        )
    except stripe.error.StripeError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {"url": session.url}


# ---------------------------------------------------------------------------
# Integrity Records app: one-time purchases (ringtones, ebook, planner).
# Prices live here on the server, so the browser can't change them.
# IR_STRIPE_KEY is its own key: a Stripe *test* key while testing, the live
# key once it's approved. Without it, checkout is switched off.
# ---------------------------------------------------------------------------
IR_STRIPE_KEY = os.environ.get("IR_STRIPE_KEY", "")
IR_APP_URL = "https://integrity-records-app.onrender.com"
_IR_TAKES = ["Take 4", "Take 6", "Take 8", "Take 9", "Take 10", "Take 11", "Take 13", "Original"]
IR_CATALOG = {f"rt-{i}": (f"Truly Amazing ringtone ({t})", 200) for i, t in enumerate(_IR_TAKES)}
IR_CATALOG["ebook-contract"] = ("What You Need to Understand Before Signing a Music Contract (ebook)", 899)
IR_CATALOG["planner-daily"] = ("Daily Planner for the Working Artist (ebook)", 1299)
# Paid downloads, kept on the server (not public). Missing file = "coming soon".
IR_FILES = {
    "ebook-contract": ("ir_files/what-you-need-to-understand-before-signing-a-music-contract.pdf",
                       "What You Need to Understand Before Signing a Music Contract.pdf"),
    "planner-daily": ("ir_files/daily-planner-for-the-working-artist.pdf",
                      "Daily Planner for the Working Artist.pdf"),
}


@app.post("/api/ir/checkout")
async def ir_checkout(request: Request):
    check_rate_limit(request)
    if not IR_STRIPE_KEY:
        raise HTTPException(status_code=503, detail="Checkout isn't switched on yet.")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Bad request.")
    ids = []
    for item in (body.get("items") or [])[:20]:
        iid = str((item or {}).get("id", ""))
        if iid.startswith("sub-"):
            raise HTTPException(status_code=400, detail="Subscriptions aren't available yet. Remove it from your cart to buy the rest.")
        if iid not in IR_CATALOG:
            raise HTTPException(status_code=400, detail="Something in your cart isn't for sale.")
        if iid not in ids:
            ids.append(iid)
    if not ids:
        raise HTTPException(status_code=400, detail="Your cart is empty.")
    line_items = [{
        "price_data": {"currency": "usd", "product_data": {"name": IR_CATALOG[i][0]}, "unit_amount": IR_CATALOG[i][1]},
        "quantity": 1,
    } for i in ids]
    try:
        session = stripe.checkout.Session.create(
            api_key=IR_STRIPE_KEY,
            mode="payment",
            line_items=line_items,
            success_url=f"{IR_APP_URL}/?ir_session={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{IR_APP_URL}/",
            metadata={"app": "integrity-records", "items": ",".join(ids)},
        )
    except stripe.error.StripeError as e:
        logger.error("Integrity Records checkout failed: %s", e)
        raise HTTPException(status_code=400, detail="Couldn't start checkout. Please try again.")
    return {"url": session.url}


@app.get("/api/ir/verify")
async def ir_verify(session_id: str, request: Request):
    """After Stripe checkout: says which items were paid for, nothing about the buyer."""
    check_rate_limit(request)
    if not IR_STRIPE_KEY or not session_id.startswith("cs_"):
        return {"paid": False, "items": []}
    try:
        s = stripe.checkout.Session.retrieve(session_id, api_key=IR_STRIPE_KEY)
    except stripe.error.StripeError:
        return {"paid": False, "items": []}
    md = s.get("metadata") or {}
    if md.get("app") != "integrity-records" or s.get("payment_status") != "paid":
        return {"paid": False, "items": []}
    items = [i for i in (md.get("items") or "").split(",") if i in IR_CATALOG]
    return {"paid": True, "items": items}


@app.get("/api/ir/download")
async def ir_download(session_id: str, item: str, request: Request):
    """Sends a paid ebook, only for a checkout session that paid for it."""
    from fastapi.responses import FileResponse
    check_rate_limit(request)
    if item not in IR_FILES or not IR_STRIPE_KEY or not session_id.startswith("cs_"):
        raise HTTPException(status_code=404, detail="Not found.")
    try:
        s = stripe.checkout.Session.retrieve(session_id, api_key=IR_STRIPE_KEY)
    except stripe.error.StripeError:
        raise HTTPException(status_code=404, detail="Not found.")
    md = s.get("metadata") or {}
    if md.get("app") != "integrity-records" or s.get("payment_status") != "paid" or item not in (md.get("items") or "").split(","):
        raise HTTPException(status_code=403, detail="That download isn't part of this purchase.")
    # Download links work for 7 days after purchase.
    if time.time() - int(s.get("created") or 0) > 7 * 86400:
        raise HTTPException(status_code=403, detail="This download link expired 7 days after purchase. Contact Integrity Records and we'll send you a fresh one.")
    path, name = IR_FILES[item]
    full = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    if not os.path.exists(full):
        # Not in the repo yet: fetch it once from a private Dropbox link kept in Render's settings.
        remote = os.environ.get("IR_CONTRACT_PDF_URL", "") if item == "ebook-contract" else ""
        if not remote:
            raise HTTPException(status_code=404, detail="This download is almost ready. Please check back soon.")
        base = remote.replace("&dl=0", "").replace("?dl=0", "?").replace("&dl=1", "")
        tries = [
            base + ("&" if "?" in base else "?") + "raw=1",
            base + ("&" if "?" in base else "?") + "dl=1",
            base.replace("www.dropbox.com", "dl.dropboxusercontent.com"),
        ]
        got = None
        async with httpx.AsyncClient(follow_redirects=True, timeout=30,
                                     headers={"User-Agent": "Mozilla/5.0 (CashCow server)"}) as client:
            for url in tries:
                try:
                    r = await client.get(url)
                    if r.status_code == 200 and r.content.lstrip()[:5] == b"%PDF-":
                        got = r.content
                        break
                    logger.error("Integrity Records ebook fetch: %s gave %s %s %r", url.split("?")[0][-40:],
                                 r.status_code, r.headers.get("content-type"), r.content[:40])
                except Exception as e:
                    logger.error("Integrity Records ebook fetch error: %s", e)
        if not got:
            raise HTTPException(status_code=503, detail="This download is almost ready. Please check back soon.")
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(got)
    # Stamp every page with the buyer's email, so a shared copy shows whose it is.
    email = ((s.get("customer_details") or {}).get("email") or "").strip()
    try:
        data = _ir_stamp_pdf(full, email, session_id[-8:])
    except Exception as e:
        logger.error("Integrity Records stamp failed: %s", e)
        return FileResponse(full, media_type="application/pdf", filename=name)
    from fastapi.responses import Response as _Resp
    return _Resp(content=data, media_type="application/pdf",
                 headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _ir_stamp_pdf(path, email, order):
    """Adds a small 'Licensed to <email>' line to the bottom of every page."""
    import io
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas as _canvas
    text = f"Licensed to {email or 'the buyer'}  \u00b7  Order {order}  \u00b7  Personal use only, please don't share"
    reader = PdfReader(path)
    writer = PdfWriter()
    for page in reader.pages:
        w = float(page.mediabox.width)
        h = float(page.mediabox.height)
        buf = io.BytesIO()
        c = _canvas.Canvas(buf, pagesize=(w, h))
        c.setFont("Helvetica", 7)
        c.setFillColorRGB(0.45, 0.45, 0.5)
        c.drawCentredString(w / 2, 16, text)
        c.save()
        buf.seek(0)
        page.merge_page(PdfReader(buf).pages[0])
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@app.get("/api/verify-session")
async def verify_session(session_id: str, request: Request, app: str = "mybillpilot"):
    """
    Used by the MyBillPilot and My Health Check Scan apps after Stripe checkout
    (and again every few days) to confirm a Premium purchase is paid and the
    subscription is still active. Returns only yes/no and the plan, never
    customer details. ?app= says which app is asking (default: mybillpilot).
    """
    check_rate_limit(request)
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Payments aren't configured yet.")
    if not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", session_id or ""):
        raise HTTPException(status_code=400, detail="Invalid session.")

    try:
        session = stripe.checkout.Session.retrieve(session_id, expand=["subscription"])
    except stripe.error.InvalidRequestError:
        return {"premium": False, "reason": "not_found"}
    except stripe.error.StripeError:
        raise HTTPException(status_code=502, detail="Couldn't reach Stripe. Try again shortly.")

    if app not in PREMIUM_KEYS:
        raise HTTPException(status_code=400, detail="Unknown app.")
    metadata = session.get("metadata") or {}
    bought = metadata.get("app")
    if bought not in unlocks_for(app):
        return {"premium": False, "reason": f"not_{app}"}

    paid = session.get("status") == "complete" and session.get("payment_status") in ("paid", "no_payment_required")
    active = paid
    sub = session.get("subscription")
    if sub and not isinstance(sub, str):
        active = sub.get("status") in ("active", "trialing", "past_due")

    # Bought while signed in: remember it on the account.
    if paid and metadata.get("user_id"):
        await save_entitlement(metadata["user_id"], bought, metadata.get("plan", ""), session)

    return {"premium": bool(paid and active), "plan": metadata.get("plan"), "via": bought}


# ---------------------------------------------------------------------------
# Face clock (cashcowai.online/faceclock): the page itself only has the free
# part. The paid part (own photos, cartoon look, holiday packs, frames) lives
# in faceclock_pro.js and is handed out here only after Stripe confirms the
# purchase. Each purchase works on up to FACECLOCK_MAX_DEVICES devices; the
# device list is kept on the Stripe payment itself, so no database is needed.
# A refunded or disputed payment stops working the next time the page opens.
# ---------------------------------------------------------------------------
import base64 as _fc_b64
import hashlib as _fc_hashlib
import hmac as _fc_hmac
import json as _fc_json

FACECLOCK_MAX_DEVICES = int(os.environ.get("FACECLOCK_MAX_DEVICES", "3"))
FACECLOCK_TOKEN_DAYS = 30
FACECLOCK_ORIGINS = {"https://cashcowai.online", "https://www.cashcowai.online"}
_FC_SECRET = (os.environ.get("FACECLOCK_SECRET")
              or _fc_hashlib.sha256(("faceclock-token|" + STRIPE_SECRET_KEY).encode()).hexdigest()).encode()
_FC_SESSION_RE = re.compile(r"cs_(test|live)_[A-Za-z0-9]{10,200}")
_FC_DEVICE_RE = re.compile(r"[a-f0-9]{32}")
_fc_hits: dict[str, list[float]] = {}
_FC_CODE = None


def _fc_rate(request: Request, limit: int = 20, window: int = 60):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    hits = [t for t in _fc_hits.get(ip, []) if now - t < window]
    if len(hits) >= limit:
        raise HTTPException(status_code=429, detail="Too many tries. Please wait a minute and try again.")
    hits.append(now)
    _fc_hits[ip] = hits


def _fc_origin(request: Request):
    # Only the real Face clock page may ask; copies on other sites are turned away.
    if request.headers.get("origin", "") not in FACECLOCK_ORIGINS:
        raise HTTPException(status_code=403, detail="Open the Face clock at cashcowai.online/faceclock.")


def _fc_sign(session_id: str, device: str) -> str:
    body = _fc_b64.urlsafe_b64encode(_fc_json.dumps(
        {"s": session_id, "d": device, "e": int(time.time()) + FACECLOCK_TOKEN_DAYS * 86400},
        separators=(",", ":")).encode()).decode().rstrip("=")
    sig = _fc_hmac.new(_FC_SECRET, body.encode(), _fc_hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def _fc_read(token: str):
    try:
        body, sig = (token or "").split(".", 1)
        good = _fc_hmac.new(_FC_SECRET, body.encode(), _fc_hashlib.sha256).hexdigest()
        if not _fc_hmac.compare_digest(sig, good):
            return None
        data = _fc_json.loads(_fc_b64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if int(data.get("e", 0)) < time.time():
            return None
        return data
    except Exception:
        return None


def _fc_module(order: str) -> str:
    global _FC_CODE
    if _FC_CODE is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "faceclock_pro.js")
        with open(path, encoding="utf-8") as f:
            _FC_CODE = f.read()
    # Every copy says whose it is, and refuses to run anywhere but cashcowai.online.
    return (f"/* Face clock full version. Licensed to order {order}. Personal use only, please don't share. */\n"
            "if(!/(^|\\.)cashcowai\\.online$/i.test(location.hostname))throw new Error('Face clock: this copy only works at cashcowai.online');\n"
            + _FC_CODE)


def _fc_check(session_id: str, device: str, add: bool) -> str:
    """Confirms with Stripe that this purchase is paid for, not refunded or
    disputed, and that this device is one of its allowed devices. Returns a
    short order number for the page."""
    try:
        session = stripe.checkout.Session.retrieve(session_id, expand=["payment_intent.latest_charge"])
    except stripe.error.InvalidRequestError:
        raise HTTPException(status_code=403, detail="We couldn't find that purchase. Check your unlock code.")
    except stripe.error.StripeError:
        raise HTTPException(status_code=502, detail="Couldn't reach the payment service. Try again shortly.")
    md = session.get("metadata") or {}
    paid = session.get("status") == "complete" and session.get("payment_status") in ("paid", "no_payment_required")
    if md.get("app") not in unlocks_for("faceclock") or not paid:
        raise HTTPException(status_code=403, detail="That code isn't a paid Face clock purchase.")
    order = session_id[-8:].upper()
    pi = session.get("payment_intent")
    if not pi or isinstance(pi, str):
        return order  # $0 promo checkouts and All Access have no payment to attach devices to
    charge = pi.get("latest_charge")
    if charge and not isinstance(charge, str) and (charge.get("refunded") or charge.get("disputed")):
        raise HTTPException(status_code=403, detail="This purchase was refunded, so the full version is off.")
    pmd = pi.get("metadata") or {}
    devices = [d for d in (pmd.get("faceclock_devices") or "").split(",") if d]
    if device in devices:
        return order
    if not add:
        raise HTTPException(status_code=403, detail="This device isn't unlocked yet. Paste your unlock code.")
    if len(devices) >= FACECLOCK_MAX_DEVICES:
        raise HTTPException(status_code=403, detail=f"This unlock code is already used on {FACECLOCK_MAX_DEVICES} devices. "
                                                    "Email hello@cashcowai.online and we'll help.")
    try:
        stripe.PaymentIntent.modify(pi["id"], metadata={"faceclock_devices": ",".join(devices + [device])})
    except stripe.error.StripeError as e:
        logger.error("Face clock: couldn't save device on payment %s: %s", pi.get("id"), e)
        raise HTTPException(status_code=502, detail="Couldn't finish unlocking. Try again shortly.")
    return order


class FaceclockActivate(BaseModel):
    session_id: str
    device: str


class FaceclockLoad(BaseModel):
    token: str
    device: str


@app.post("/api/faceclock/activate")
def faceclock_activate(payload: FaceclockActivate, request: Request):
    """After checkout, or with the unlock code on another device: checks the
    purchase with Stripe, adds this device, and hands out the paid part."""
    _fc_origin(request)
    _fc_rate(request, limit=8)
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Payments aren't configured yet.")
    if not _FC_SESSION_RE.fullmatch(payload.session_id or "") or not _FC_DEVICE_RE.fullmatch(payload.device or ""):
        raise HTTPException(status_code=400, detail="That unlock code doesn't look right.")
    order = _fc_check(payload.session_id, payload.device, add=True)
    return {"token": _fc_sign(payload.session_id, payload.device), "code": _fc_module(order), "order": order}


@app.get("/api/faceclock/zip")
def faceclock_zip(zip: str, request: Request):
    """Turns a US ZIP code into a rough spot for the clock's weather, from the
    ZIP list already on this server, so no outside map service is used."""
    _fc_origin(request)
    _fc_rate(request)
    z = re.sub(r"\D", "", zip or "")[:5]
    if len(z) != 5:
        raise HTTPException(status_code=400, detail="Enter a 5-digit US ZIP code.")
    import ecom
    v = ecom.zips().get(z)
    if not v:
        raise HTTPException(status_code=404, detail="We couldn't find that ZIP code.")
    return {"lat": round(float(v[0]), 2), "lon": round(float(v[1]), 2), "city": v[2], "state": v[3]}


_fc_wx_cache: dict[str, tuple[float, dict]] = {}


@app.get("/api/faceclock/weather")
async def faceclock_weather(lat: float, lon: float, request: Request):
    """Backup for the clock's weather when a phone can't reach the National
    Weather Service itself. Rounds the spot to about a kilometer, keeps
    nothing but a 30-minute cache, and returns only the forecast."""
    _fc_origin(request)
    _fc_rate(request)
    if not (18 <= lat <= 72 and -180 <= lon <= -60):
        raise HTTPException(status_code=404, detail="Weather works for US places only.")
    key = f"{lat:.2f},{lon:.2f}"
    hit = _fc_wx_cache.get(key)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    headers = {"User-Agent": "CashCow Face clock (hello@cashcowai.online)", "Accept": "application/geo+json"}
    try:
        async with httpx.AsyncClient(timeout=10, headers=headers) as client:
            pr = await client.get(f"https://api.weather.gov/points/{key}")
            if pr.status_code == 404:
                raise HTTPException(status_code=404, detail="Weather works for US places only.")
            pr.raise_for_status()
            props = pr.json().get("properties") or {}
            fu = props.get("forecast") or ""
            if not fu.startswith("https://api.weather.gov/"):
                raise HTTPException(status_code=502, detail="The weather service didn't answer. It will try again soon.")
            fr = await client.get(fu)
            fr.raise_for_status()
            periods = (fr.json().get("properties") or {}).get("periods") or []
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as e:
        logger.error("Face clock weather: %s", e)
        raise HTTPException(status_code=502, detail="The weather service didn't answer. It will try again soon.")
    rl = ((props.get("relativeLocation") or {}).get("properties") or {})
    keep = ("name", "startTime", "isDaytime", "temperature", "shortForecast", "probabilityOfPrecipitation")
    out = {"place": f"{rl.get('city', '')}, {rl.get('state', '')}".strip(", "),
           "periods": [{k: p.get(k) for k in keep} for p in periods[:8]]}
    if len(_fc_wx_cache) > 2000:
        _fc_wx_cache.clear()
    _fc_wx_cache[key] = (time.time(), out)
    return out


@app.post("/api/faceclock/pro")
def faceclock_pro(payload: FaceclockLoad, request: Request):
    """Each time the page opens on an unlocked device: re-checks the purchase
    (so refunds switch it off) and sends the paid part with a fresh token."""
    _fc_origin(request)
    _fc_rate(request)
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Payments aren't configured yet.")
    data = _fc_read(payload.token)
    if not data or data.get("d") != payload.device:
        raise HTTPException(status_code=401, detail="Please unlock this device again.")
    order = _fc_check(data["s"], payload.device, add=False)
    return {"token": _fc_sign(data["s"], payload.device), "code": _fc_module(order), "order": order}


@app.post("/api/reviews")
async def submit_review(payload: ReviewRequest, request: Request):
    check_rate_limit(request)

    if SUPABASE_URL == "REPLACE_WITH_REAL_URL":
        return {"success": False, "error": "Reviews storage isn't configured yet."}

    rating = max(1, min(5, payload.rating))  # clamp to 1-5
    review = {
        "name": payload.name.strip()[:80],
        "product": payload.product.strip()[:40],
        "rating": rating,
        "comment": payload.comment.strip()[:1000],
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{SUPABASE_URL}/rest/v1/reviews",
                headers={**supabase_headers(), "Prefer": "return=representation"},
                json=review,
            )
            resp.raise_for_status()
            saved = resp.json()
    except httpx.HTTPError:
        return {"success": False, "error": "Could not save review right now."}

    return {"success": True, "review": saved[0] if saved else review}


@app.get("/api/reviews")
async def get_reviews():
    if SUPABASE_URL == "REPLACE_WITH_REAL_URL":
        return {"reviews": []}

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{SUPABASE_URL}/rest/v1/reviews?order=submitted_at.desc&limit=50",
                headers=supabase_headers(),
            )
            resp.raise_for_status()
            reviews = resp.json()
    except httpx.HTTPError:
        return {"reviews": []}

    return {"reviews": reviews}


# --- CashCow accounts ---
# One account (email + password) works in every CashCow app. Accounts live in the
# same Supabase project ScamShield uses. Purchases made while signed in are saved
# in the cashcow_entitlements table (see cashcow_accounts.sql), so Premium follows
# the person to any phone or computer they sign in on.
# Render settings: AUTH_SUPABASE_URL (the project URL) and AUTH_SUPABASE_SERVICE_KEY
# (the project's secret key, the same one the ScamShield API uses).
AUTH_SUPABASE_URL = (os.environ.get("AUTH_SUPABASE_URL") or "https://wbugdujmydwmzemccbiy.supabase.co").strip().rstrip("/")
AUTH_SUPABASE_SERVICE_KEY = (os.environ.get("AUTH_SUPABASE_SERVICE_KEY") or "").strip()
logger.info("CashCow accounts config: service key set=%s", bool(AUTH_SUPABASE_SERVICE_KEY))


def accounts_enabled() -> bool:
    return bool(AUTH_SUPABASE_URL and AUTH_SUPABASE_SERVICE_KEY)


def _auth_headers() -> dict:
    # Newer Supabase secret keys (sb_secret_...) go only in the apikey header.
    h = {"apikey": AUTH_SUPABASE_SERVICE_KEY, "Content-Type": "application/json"}
    if not AUTH_SUPABASE_SERVICE_KEY.startswith("sb_"):
        h["Authorization"] = f"Bearer {AUTH_SUPABASE_SERVICE_KEY}"
    return h


async def account_user(authorization: str):
    """Returns the signed-in CashCow user ({id, email}) or None."""
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token or not accounts_enabled():
        return None
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(f"{AUTH_SUPABASE_URL}/auth/v1/user",
                                    headers={"apikey": AUTH_SUPABASE_SERVICE_KEY, "Authorization": f"Bearer {token}"})
        if resp.status_code != 200:
            return None
        data = resp.json()
        return {"id": data["id"], "email": data.get("email", "")} if data.get("id") else None
    except (httpx.HTTPError, ValueError, KeyError):
        return None


async def save_entitlement(user_id: str, app_name: str, plan: str, session) -> None:
    if not accounts_enabled():
        return
    sub = session.get("subscription")
    sub_id = sub if isinstance(sub, str) else (sub.get("id") if sub else None)
    row = {
        "user_id": user_id,
        "app": app_name,
        "plan": plan,
        "stripe_session_id": session.get("id"),
        "stripe_subscription_id": sub_id,
        "mode": session.get("mode"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            await client.post(
                f"{AUTH_SUPABASE_URL}/rest/v1/cashcow_entitlements?on_conflict=stripe_session_id",
                headers={**_auth_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
                json=row,
            )
    except httpx.HTTPError as e:
        logger.error("Couldn't save entitlement: %s", type(e).__name__)


def _still_active(row) -> bool:
    """Checks Stripe live, so cancelled or unpaid subscriptions turn off on their own."""
    if row.get("stripe_subscription_id"):
        try:
            sub = stripe.Subscription.retrieve(row["stripe_subscription_id"])
            return sub.get("status") in ("active", "trialing", "past_due")
        except stripe.error.StripeError:
            return True  # Stripe unreachable: don't take Premium away by mistake
    return row.get("mode") == "payment"  # one-time (lifetime) purchase


@app.get("/api/entitlements")
async def get_entitlements(request: Request, app: str = "healthscan"):
    """Is the signed-in person Premium in this app? Checks their own purchases
    for the app, plus CashCow All Access once it exists."""
    if app not in APP_URLS:
        raise HTTPException(status_code=400, detail="Unknown app.")
    user = await account_user(request.headers.get("authorization", ""))
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to your CashCow account.")
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(
                f"{AUTH_SUPABASE_URL}/rest/v1/cashcow_entitlements",
                headers=_auth_headers(),
                params={"user_id": f"eq.{user['id']}", "app": "in.(" + ",".join(unlocks_for(app)) + ")", "select": "*", "order": "updated_at.desc"},
            )
        rows = resp.json() if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=502, detail="Couldn't check your account right now.")
    for row in rows if isinstance(rows, list) else []:
        if _still_active(row):
            return {"premium": True, "plan": row.get("plan"), "via": row.get("app")}
    return {"premium": False}


class ClaimRequest(BaseModel):
    session_id: str


@app.post("/api/entitlements/claim")
async def claim_purchase(payload: ClaimRequest, request: Request, app: str = "healthscan"):
    """Attaches a purchase made on this device (before signing in) to the
    signed-in account, so it also works on their other devices."""
    check_rate_limit(request)
    if app not in APP_URLS:
        raise HTTPException(status_code=400, detail="Unknown app.")
    user = await account_user(request.headers.get("authorization", ""))
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to your CashCow account.")
    if not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", payload.session_id or ""):
        raise HTTPException(status_code=400, detail="Invalid purchase.")
    try:
        session = stripe.checkout.Session.retrieve(payload.session_id)
    except stripe.error.StripeError:
        raise HTTPException(status_code=404, detail="Purchase not found.")
    metadata = session.get("metadata") or {}
    paid = session.get("status") == "complete" and session.get("payment_status") in ("paid", "no_payment_required")
    if metadata.get("app") not in unlocks_for(app) or not paid:
        raise HTTPException(status_code=400, detail="That purchase isn't for this app.")
    owner = metadata.get("user_id")
    if owner and owner != user["id"]:
        raise HTTPException(status_code=409, detail="That purchase belongs to another account.")
    # Already claimed by someone else?
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(f"{AUTH_SUPABASE_URL}/rest/v1/cashcow_entitlements", headers=_auth_headers(),
                                    params={"stripe_session_id": f"eq.{payload.session_id}", "select": "user_id"})
        existing = resp.json() if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        existing = []
    if existing and existing[0].get("user_id") != user["id"]:
        raise HTTPException(status_code=409, detail="That purchase belongs to another account.")
    await save_entitlement(user["id"], metadata.get("app"), metadata.get("plan", ""), session)
    return {"claimed": True}


# --- Health topics from MedlinePlus.gov (search help in My Home Kitchen Remedies) ---
# Free U.S. National Library of Medicine service; no key needed. NLM asks for
# no more than 85 requests a minute and suggests caching results for 12-24 hours,
# and asks apps to say the information is from MedlinePlus.gov.
import html as _html
import xml.etree.ElementTree as ET

MEDLINE_URL = "https://wsearch.nlm.nih.gov/ws/query"
MEDLINE_CACHE_SECONDS = 24 * 60 * 60
MEDLINE_MAX_PER_MINUTE = 60          # stay well under NLM's 85/minute
TOPIC_IP_LIMIT = 30                  # lookups per minute per visitor
_medline_cache: dict[str, tuple[float, list]] = {}
_medline_calls: list[float] = []
_topic_ip_log: dict[str, list[float]] = {}
_TOPIC_QUERY_RE = re.compile(r"^[A-Za-z0-9 '\-]{2,80}$")
_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_TAG_RE = re.compile(r"</?(p|br|li|ul|ol|div|h[1-6])\b[^>]*>", re.I)


def _plain_text(text: str) -> str:
    text = _html.unescape(text or "")
    text = _BLOCK_TAG_RE.sub(" ", text)   # paragraph and line breaks become spaces
    text = _TAG_RE.sub("", text)          # highlight spans etc. vanish
    text = _html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _short_summary(text: str, limit: int = 420) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return cut[: end + 1] if end > 120 else cut.rsplit(" ", 1)[0] + "…"


def parse_medline(xml_text: str, limit: int = 3) -> list:
    root = ET.fromstring(xml_text)
    results = []
    for doc in root.iter("document"):
        url = (doc.get("url") or "").strip().replace("http://", "https://", 1)
        if not url.startswith("https://medlineplus.gov/"):
            continue
        fields = {c.get("name"): "".join(c.itertext()) for c in doc.iter("content")}
        title = _plain_text(fields.get("title", ""))
        summary = _plain_text(fields.get("FullSummary") or fields.get("snippet") or "")
        if title:
            results.append({"title": title[:120], "url": url, "summary": _short_summary(summary)})
        if len(results) >= limit:
            break
    return results


async def _medline_search(client: httpx.AsyncClient, term: str) -> list:
    now = time.time()
    _medline_calls[:] = [t for t in _medline_calls if now - t < 60]
    if len(_medline_calls) >= MEDLINE_MAX_PER_MINUTE:
        raise HTTPException(status_code=503, detail="Health information is busy. Try again in a minute.")
    _medline_calls.append(now)
    resp = await client.get(MEDLINE_URL, params={
        "db": "healthTopics", "term": term, "retmax": 5, "rettype": "brief", "tool": "cashcow-kitchen-remedies",
    })
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail="MedlinePlus isn't answering right now.")
    return parse_medline(resp.text)


@app.get("/api/health-topics")
async def health_topics(q: str, request: Request):
    q = " ".join(q.split())
    if not _TOPIC_QUERY_RE.match(q):
        raise HTTPException(status_code=400, detail="Use 2 to 80 letters or numbers.")
    key = q.lower()
    hit = _medline_cache.get(key)
    if hit and time.time() - hit[0] < MEDLINE_CACHE_SECONDS:
        return {"results": hit[1], "source": "MedlinePlus.gov"}

    ip = request.client.host if request.client else "unknown"
    now = time.time()
    hits = [t for t in _topic_ip_log.get(ip, []) if now - t < 60]
    if len(hits) >= TOPIC_IP_LIMIT:
        raise HTTPException(status_code=429, detail="Too many searches. Please wait a minute.")
    _topic_ip_log[ip] = hits + [now]

    try:
        async with httpx.AsyncClient(timeout=8) as client:
            results = await _medline_search(client, key)
            words = key.split()
            if not results and len(words) > 1:
                results = await _medline_search(client, " OR ".join(words))
    except (httpx.HTTPError, ET.ParseError):
        raise HTTPException(status_code=502, detail="MedlinePlus isn't answering right now.")

    if len(_medline_cache) >= 2000:
        _medline_cache.pop(next(iter(_medline_cache)))
    _medline_cache[key] = (time.time(), results)
    return {"results": results, "source": "MedlinePlus.gov"}


# --- Vehicle recalls from NHTSA (My Recall Check) ---
# Free U.S. government data, no key needed. Answers are cached so repeat
# lookups are fast and NHTSA isn't asked the same thing over and over.
from datetime import date as _date

NHTSA_RECALLS = "https://api.nhtsa.gov/recalls/recallsByVehicle"
NHTSA_MAKES = "https://api.nhtsa.gov/products/vehicle/makes"
NHTSA_MODELS = "https://api.nhtsa.gov/products/vehicle/models"
VPIC_DECODE = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}"
NHTSA_MAX_PER_MINUTE = 60
RECALL_IP_LIMIT = 40                 # lookups per minute per visitor
_nhtsa_cache: dict[str, tuple[float, object]] = {}
_nhtsa_calls: list[float] = []
_recall_ip_log: dict[str, list[float]] = {}
_NAME_RE = re.compile(r"^[A-Za-z0-9 .&'/\-]{1,60}$")
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")


def _ci(item: dict, *names: str):
    """Reads a field whatever its capitalization (NHTSA mixes styles)."""
    low = {str(k).lower(): v for k, v in item.items()}
    for n in names:
        if n.lower() in low:
            return low[n.lower()]
    return None


def _result_list(data) -> list:
    if isinstance(data, dict):
        v = _ci(data, "results")
        return v if isinstance(v, list) else []
    return data if isinstance(data, list) else []


def _iso_date(text) -> str:
    t = str(text or "").strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", t)   # NHTSA sends DD/MM/YYYY
    if m:
        try:
            return _date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            return ""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t)
    return m.group(0) if m else ""


def _flag(v) -> bool:
    return v is True or str(v).strip().lower() in ("true", "yes", "y", "1")


def _recall_guard(request: Request):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    hits = [t for t in _recall_ip_log.get(ip, []) if now - t < 60]
    if len(hits) >= RECALL_IP_LIMIT:
        raise HTTPException(status_code=429, detail="Too many lookups. Please wait a minute.")
    _recall_ip_log[ip] = hits + [now]


async def _nhtsa_get(url: str, params: dict, ttl: int):
    key = url + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    hit = _nhtsa_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    now = time.time()
    _nhtsa_calls[:] = [t for t in _nhtsa_calls if now - t < 60]
    if len(_nhtsa_calls) >= NHTSA_MAX_PER_MINUTE:
        raise HTTPException(status_code=503, detail="Recall lookups are busy. Try again in a minute.")
    _nhtsa_calls.append(now)
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            resp = await client.get(url, params=params)
        if resp.status_code == 400:
            data = {"results": []}       # NHTSA answers 400 when it has nothing for that vehicle
        elif resp.status_code != 200:
            raise HTTPException(status_code=502, detail="NHTSA isn't answering right now. Try again soon.")
        else:
            data = resp.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=502, detail="NHTSA isn't answering right now. Try again soon.")
    if len(_nhtsa_cache) >= 3000:
        _nhtsa_cache.pop(next(iter(_nhtsa_cache)))
    _nhtsa_cache[key] = (time.time(), data)
    return data


def _check_year(year: int):
    if not 1950 <= year <= _date.today().year + 2:
        raise HTTPException(status_code=400, detail="Choose a model year.")


def _check_name(value: str, what: str) -> str:
    value = " ".join(value.split()).upper()
    if not _NAME_RE.match(value):
        raise HTTPException(status_code=400, detail=f"Choose a {what}.")
    return value


@app.get("/api/recalls/makes")
async def recall_makes(year: int, request: Request):
    _check_year(year)
    _recall_guard(request)
    data = await _nhtsa_get(NHTSA_MAKES, {"modelYear": year, "issueType": "r"}, 7 * 86400)
    makes = sorted({str(_ci(i, "make") or "").strip().upper() for i in _result_list(data) if isinstance(i, dict)} - {""})
    return {"year": year, "makes": makes}


@app.get("/api/recalls/models")
async def recall_models(year: int, make: str, request: Request):
    _check_year(year)
    make = _check_name(make, "make")
    _recall_guard(request)
    data = await _nhtsa_get(NHTSA_MODELS, {"modelYear": year, "make": make, "issueType": "r"}, 7 * 86400)
    models = sorted({str(_ci(i, "model") or "").strip().upper() for i in _result_list(data) if isinstance(i, dict)} - {""})
    return {"year": year, "make": make.upper(), "models": models}


@app.get("/api/recalls/vin")
async def recall_vin(vin: str, request: Request):
    vin = vin.strip().upper()
    if not _VIN_RE.match(vin):
        raise HTTPException(status_code=400, detail="A VIN is 17 letters and numbers (never I, O or Q).")
    _recall_guard(request)
    data = await _nhtsa_get(VPIC_DECODE.format(vin=vin), {"format": "json"}, 30 * 86400)
    rows = _result_list(data)
    row = rows[0] if rows and isinstance(rows[0], dict) else {}
    year = str(_ci(row, "ModelYear") or "").strip()
    make = str(_ci(row, "Make") or "").strip().upper()
    model = str(_ci(row, "Model") or "").strip().upper()
    if not (year.isdigit() and make and model):
        raise HTTPException(status_code=404, detail="We couldn't read that VIN. Check it, or pick the year, make and model instead.")
    code = str(_ci(row, "ErrorCode") or "0").strip()
    return {"vin": vin, "year": int(year), "make": make, "model": model, "checkDigitWarning": not code.startswith("0")}


@app.get("/api/recalls/vehicle")
async def recall_vehicle(year: int, make: str, model: str, request: Request):
    _check_year(year)
    make = _check_name(make, "make")
    model = _check_name(model, "model")
    _recall_guard(request)
    data = await _nhtsa_get(NHTSA_RECALLS, {"make": make, "model": model, "modelYear": year}, 12 * 3600)
    recalls, seen = [], set()
    for i in _result_list(data):
        if not isinstance(i, dict):
            continue
        campaign = str(_ci(i, "NHTSACampaignNumber") or "").strip()
        if not campaign or campaign in seen:
            continue
        seen.add(campaign)
        recalls.append({
            "campaign": campaign[:20],
            "date": _iso_date(_ci(i, "ReportReceivedDate")),
            "component": str(_ci(i, "Component") or "")[:300],
            "summary": str(_ci(i, "Summary") or "")[:3000],
            "consequence": str(_ci(i, "Consequence") or "")[:2000],
            "remedy": str(_ci(i, "Remedy") or "")[:2000],
            "notes": str(_ci(i, "Notes") or "")[:2000],
            "manufacturer": str(_ci(i, "Manufacturer") or "")[:200],
            "parkIt": _flag(_ci(i, "parkIt")),
            "parkOutside": _flag(_ci(i, "parkOutSide", "parkOutside")),
            "overTheAir": _flag(_ci(i, "overTheAirUpdate")),
        })
    recalls.sort(key=lambda r: (not r["parkIt"], not r["parkOutside"], r["date"] and -int(r["date"].replace("-", "")) or 0))
    return {"year": year, "make": make.upper(), "model": model.upper(), "count": len(recalls), "recalls": recalls, "source": "NHTSA"}


# --- Phone receptionist (Twilio) ---
# A free, scripted phone line: it greets callers, tells them about the apps,
# and takes a spoken message that's emailed to you like any other lead.
# It stays OFF until TWILIO_AUTH_TOKEN is set on Render, and every request is
# checked with Twilio's signature, so nobody else can trigger lead emails.
# Twilio setup: buy a number, and under "A call comes in" choose Webhook,
# HTTP POST, https://cashcow-reviews-api.onrender.com/api/voice/incoming
import base64 as _b64
import hashlib as _hashlib
import hmac as _hmac
from urllib.parse import parse_qs as _parse_qs, quote
from fastapi.responses import Response as _Response
from xml.sax.saxutils import escape as _xml_escape

TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL", "https://cashcow-reviews-api.onrender.com").rstrip("/")
FORWARD_TO = os.environ.get("RECEPTIONIST_FORWARD_TO", "")   # optional: your cell, e.g. +12145550123
VOICE = "Polly.Joanna"

PHONE_APPS = (
    "ScamShield checks messages, links, phone numbers and emails for scams. "
    "MyBillPilot keeps your bills in one place and reminds you when they're due. "
    "My Health Check Scan scans food barcodes for banned ingredients and allergens. "
    "My Home Kitchen Remedies has simple remedies from your kitchen, with safety checks. "
    "My Letter Helper writes letters for billing disputes, refunds and cancellations. "
    "My Recall Check checks your car for safety recalls. "
    "My Caregiver Circle helps families share appointments, medicines and tasks for a loved one. "
    "My Fix-It Helper walks you through simple home and car repairs, step by step. "
    "And My Shopping Helper searches Walmart, Amazon, Target, H-E-B and more with one search. "
    "Most features are free. You'll find them all at cash cow A I dot online."
)


def _twilio_valid(request: Request, params: dict) -> bool:
    if not TWILIO_AUTH_TOKEN:
        return False
    url = PUBLIC_API_URL + request.url.path + (f"?{request.url.query}" if request.url.query else "")
    data = url + "".join(k + params[k] for k in sorted(params))
    digest = _hmac.new(TWILIO_AUTH_TOKEN.encode(), data.encode(), _hashlib.sha1).digest()
    expected = _b64.b64encode(digest).decode()
    return _hmac.compare_digest(expected, request.headers.get("X-Twilio-Signature", ""))


async def _twilio_params(request: Request) -> dict:
    body = (await request.body()).decode("utf-8", "replace")
    params = {k: v[0] for k, v in _parse_qs(body, keep_blank_values=True).items()}
    if not _twilio_valid(request, params):
        raise HTTPException(status_code=403, detail="Not allowed.")
    sid = params.get("AccountSid", "")
    if re.fullmatch(r"AC[0-9a-f]{32}", sid) and sid != _twilio_sid_seen.get("sid"):
        _twilio_sid_seen["sid"] = sid      # this account's token just signed the call, so this SID pairs with TWILIO_AUTH_TOKEN
        if TWILIO_ACCOUNT_SID and sid != TWILIO_ACCOUNT_SID:
            logger.warning("Twilio: the phone number belongs to account %s…, not TWILIO_ACCOUNT_SID %s…; alerts will use the number's account.",
                           sid[:8], TWILIO_ACCOUNT_SID[:8])
    return params


def _twiml(inner: str) -> _Response:
    return _Response(content=f'<?xml version="1.0" encoding="UTF-8"?><Response>{inner}</Response>', media_type="application/xml")


def _say(text: str) -> str:
    return f'<Say voice="{VOICE}">{_xml_escape(text)}</Say>'


MENU_OPTIONS = (
    "To hear about our everyday apps, press 1 or say apps. "
    "For business tools, like invoices, staff scheduling and an A I receptionist, press 2 or say business. "
    "For nursing homes, nurse staffing and home care agencies, press 3 or say nursing. "
    "To have us build an app for your business, press 4 or say build. "
    "For help with one of our apps, press 5 or say help. "
    "To leave a message, press 6 or say message."
)
MENU_HINTS = "apps, business, nursing, staffing, home care, build, help, message, person"
PLIVO_HINTS = MENU_HINTS.replace(", ", ",")


def _menu_prompt(first: bool) -> str:
    opening = "Thanks for calling CashCow, simple apps for everyday problems. " if first else ""
    talk = " To talk to a person, press 0." if FORWARD_TO else ""
    return _say(opening + MENU_OPTIONS + talk)


def _ask_message(topic: str) -> str:
    return (
        f'<Gather input="speech" action="/api/voice/message?topic={topic}&amp;try=1" method="POST" speechTimeout="auto" timeout="8">'
        + _say("Please say your name, the best phone number or email to reach you, and how we can help. When you're done, just stop talking.")
        + "</Gather>"
        + f'<Redirect method="POST">/api/voice/message?topic={topic}&amp;try=1</Redirect>'
    )


@app.post("/api/voice/incoming")
async def voice_incoming(request: Request):
    await _twilio_params(request)
    retry = request.query_params.get("retry") == "1"
    gather = (
        '<Gather input="speech dtmf" numDigits="1" action="/api/voice/menu" method="POST" timeout="6" speechTimeout="auto" '
        f'hints="{MENU_HINTS}">' + _menu_prompt(first=not retry) + "</Gather>"
    )
    after = _ask_message("message") if retry else '<Redirect method="POST">/api/voice/incoming?retry=1</Redirect>'
    return _twiml(gather + after)


def _menu_choice(digit: str, said: str) -> str:
    """Keypresses first; for speech, check the specific words before "app",
    so "I need help with an app" goes to help, not the app list."""
    said = (said or "").lower()
    if digit:
        return {"1": "apps", "2": "business", "3": "nursing", "4": "build", "5": "help", "6": "message", "0": "person"}.get(digit, "message")
    if any(w in said for w in ("person", "human", "someone", "representative", "operator")):
        return "person"
    if any(w in said for w in ("nurs", "staffing", "home care", "caregiver", "facility")):
        return "nursing"
    if any(w in said for w in ("build", "custom", "rebrand")):
        return "build"
    if any(w in said for w in ("business", "invoice", "receptionist", "schedul", "time clock")):
        return "business"
    if any(w in said for w in ("help", "support", "problem", "trouble", "issue", "cancel", "refund")):
        return "help"
    if "message" in said:
        return "message"
    if "app" in said:
        return "apps"
    return "message"


MENU_LINES = {
    "apps": [PHONE_APPS, "If you'd like us to call you back, leave a message now."],
    "business": [
        "CashCow Business runs your whole business from one app. Send quotes and invoices your customers pay online. "
        "Schedule staff, and they clock in with a PIN. Get more reviews, keep daily checklists, scan receipts and write social posts. "
        "AnswerPro, our A I receptionist, answers your calls and website chat day and night, in six languages, and books appointments. "
        "And LeadReplyRadar flags the emails you need to answer fast. "
        "Business plans start at 79 dollars a month. You'll find them at cash cow A I dot online.",
        "If you'd like a quick demo, leave your name and number now.",
    ],
    "nursing": [
        "For nursing homes and nurse staffing agencies, CashCow tracks every license, C P R card and T B test, and warns you before they expire. "
        "Post open shifts, and nurses can only claim one when their credentials are current. Bill each facility with one invoice. "
        "For home care agencies, schedule caregivers, they check in at the client's home from their phone, and the family gets an update. "
        "And AnswerPro answers your calls day and night. Plans start at 79 dollars a month.",
        "To set up a quick demo, leave your name, your facility or agency, and the best number to reach you.",
    ],
    "build": ["Great. CashCow builds custom apps and can rebrand any of ours for your business."],
    "help": ["Sorry you're having trouble. Tell us which app and what's happening."],
}


@app.post("/api/voice/menu")
async def voice_menu(request: Request):
    p = await _twilio_params(request)
    choice = _menu_choice(p.get("Digits", ""), p.get("SpeechResult", ""))
    if choice in MENU_LINES:
        return _twiml("".join(_say(t) for t in MENU_LINES[choice]) + _ask_message(choice))
    if choice == "person" and FORWARD_TO:
        return _twiml(_say("Connecting you now.") + f'<Dial timeout="20">{_xml_escape(FORWARD_TO)}</Dial>'
                      + _say("Sorry, nobody's available right now.") + _ask_message("message"))
    return _twiml(_ask_message("message"))


VOICE_TOPICS = {"apps": "Apps question (phone)", "business": "Business tools (phone)", "nursing": "Nursing / staffing / home care (phone)", "build": "Build an app (phone)", "help": "Help with an app (phone)", "message": "Phone message"}


@app.post("/api/voice/message")
async def voice_message(request: Request):
    p = await _twilio_params(request)
    topic = request.query_params.get("topic", "message")
    topic = topic if topic in VOICE_TOPICS else "message"
    said = p.get("SpeechResult", "").strip()
    caller = re.sub(r"[^0-9+]", "", p.get("From", ""))[:20]
    if not said:
        if request.query_params.get("try") == "1":
            return _twiml(_say("Sorry, I didn't catch that.") + _ask_message(topic).replace("try=1", "try=2"))
        return _twiml(_say("Sorry, we didn't get a message. Please call back, or visit cash cow A I dot online. Goodbye.") + "<Hangup/>")
    try:
        await asyncio.to_thread(
            send_lead_email,
            name=f"Caller {caller or 'unknown number'}",
            email="",
            message=f"Transcribed by the phone line (check for mistakes):\n\n{said[:2000]}",
            source="phone",
            phone=caller,
            topic=VOICE_TOPICS[topic],
        )
    except Exception as e:  # still thank the caller; the log shows what went wrong
        logger.error("Phone lead email NOT sent: %s: %s", type(e).__name__, e)
    asyncio.create_task(lead_alert("a caller", caller, said, "phone"))
    return _twiml(_say("Thank you. We got your message and we'll get back to you within one business day. Goodbye.") + "<Hangup/>")


# --- Phone receptionist (Plivo) ---
# The same scripted phone line as the Twilio one above, for a Plivo number
# (Plivo's pay-as-you-go plan starts with free trial credit). It stays OFF
# until PLIVO_WEBHOOK_KEY is set on Render. The key is part of the web address
# you give Plivo, so only Plivo (which knows the address) can reach it:
#   Answer URL: https://cashcow-reviews-api.onrender.com/api/plivo/<your key>/incoming  (POST)
PLIVO_WEBHOOK_KEY = os.environ.get("PLIVO_WEBHOOK_KEY", "")
PLIVO_VOICE = os.environ.get("PLIVO_VOICE", "WOMAN")


def _plivo_check(key: str):
    if len(PLIVO_WEBHOOK_KEY) < 16 or not _hmac.compare_digest(key, PLIVO_WEBHOOK_KEY):
        raise HTTPException(status_code=404, detail="Not found.")


async def _plivo_params(request: Request) -> dict:
    params = dict(request.query_params)
    if request.method == "POST":
        body = (await request.body()).decode("utf-8", "replace")
        params.update({k: v[0] for k, v in _parse_qs(body, keep_blank_values=True).items()})
    return params


def _plivo_url(path: str) -> str:
    return f"{PUBLIC_API_URL}/api/plivo/{PLIVO_WEBHOOK_KEY}/{path}"


def _pspeak(text: str) -> str:
    return f'<Speak voice="{_xml_escape(PLIVO_VOICE)}" language="en-US">{_xml_escape(text)}</Speak>'


def _plivo_xml(inner: str) -> _Response:
    return _Response(content=f'<?xml version="1.0" encoding="UTF-8"?><Response>{inner}</Response>', media_type="application/xml")


def _plivo_ask_message(topic: str, attempt: int = 1) -> str:
    action = _xml_escape(_plivo_url(f"message?topic={topic}&try={attempt}"))
    return (
        f'<GetInput action="{action}" method="POST" inputType="speech" executionTimeout="30" '
        f'speechEndTimeout="3" redirect="true">'
        + _pspeak("Please say your name, the best phone number or email to reach you, and how we can help. When you're done, just stop talking.")
        + "</GetInput>"
        + f'<Redirect method="POST">{action}</Redirect>'
    )


def _plivo_menu_prompt(first: bool) -> str:
    opening = "Thanks for calling CashCow, simple apps for everyday problems. " if first else ""
    talk = " To talk to a person, press 0." if FORWARD_TO else ""
    return _pspeak(opening + MENU_OPTIONS + talk)


@app.get("/api/plivo/{key}/incoming")
@app.post("/api/plivo/{key}/incoming")
async def plivo_incoming(key: str, request: Request):
    _plivo_check(key)
    p = await _plivo_params(request)
    retry = p.get("retry") == "1"
    action = _xml_escape(_plivo_url("menu"))
    gather = (
        f'<GetInput action="{action}" method="POST" inputType="dtmf speech" numDigits="1" executionTimeout="8" '
        f'redirect="true" hints="{PLIVO_HINTS}">' + _plivo_menu_prompt(first=not retry) + "</GetInput>"
    )
    after = _plivo_ask_message("message") if retry else f'<Redirect method="POST">{_xml_escape(_plivo_url("incoming?retry=1"))}</Redirect>'
    return _plivo_xml(gather + after)


@app.get("/api/plivo/{key}/menu")
@app.post("/api/plivo/{key}/menu")
async def plivo_menu(key: str, request: Request):
    _plivo_check(key)
    p = await _plivo_params(request)
    choice = _menu_choice(p.get("Digits", ""), p.get("Speech", ""))
    if choice in MENU_LINES:
        return _plivo_xml("".join(_pspeak(t) for t in MENU_LINES[choice]) + _plivo_ask_message(choice))
    if choice == "person" and FORWARD_TO:
        return _plivo_xml(_pspeak("Connecting you now.") + f"<Dial><Number>{_xml_escape(FORWARD_TO)}</Number></Dial>"
                          + _pspeak("Sorry, nobody's available right now.") + _plivo_ask_message("message"))
    return _plivo_xml(_plivo_ask_message("message"))


@app.get("/api/plivo/{key}/message")
@app.post("/api/plivo/{key}/message")
async def plivo_message(key: str, request: Request):
    _plivo_check(key)
    p = await _plivo_params(request)
    topic = p.get("topic", "message")
    topic = topic if topic in VOICE_TOPICS else "message"
    said = p.get("Speech", "").strip()
    caller = re.sub(r"[^0-9+]", "", p.get("From", ""))[:20]
    if not said:
        if p.get("try") == "1":
            return _plivo_xml(_pspeak("Sorry, I didn't catch that.") + _plivo_ask_message(topic, attempt=2))
        return _plivo_xml(_pspeak("Sorry, we didn't get a message. Please call back, or visit cash cow A I dot online. Goodbye.") + "<Hangup/>")
    try:
        await asyncio.to_thread(
            send_lead_email,
            name=f"Caller {caller or 'unknown number'}",
            email="",
            message=f"Transcribed by the phone line (check for mistakes):\n\n{said[:2000]}",
            source="phone",
            phone=caller,
            topic=VOICE_TOPICS[topic],
        )
    except Exception as e:  # still thank the caller; the log shows what went wrong
        logger.error("Phone lead email NOT sent: %s: %s", type(e).__name__, e)
    return _plivo_xml(_pspeak("Thank you. We got your message and we'll get back to you within one business day. Goodbye.") + "<Hangup/>")


# --- My Caregiver Circle: shared family care plans ---
# Data lives in the Supabase tables from caregiver_circle.sql. Only this server can
# reach them: it checks who is signed in, then the database functions check that
# the person belongs to the circle before showing or changing anything.
import uuid as _uuid

CARE_APP = "caregiver"
CARE_FREE_MEMBERS, CARE_PREMIUM_MEMBERS = 2, 10
CARE_FREE_CIRCLES, CARE_PREMIUM_CIRCLES = 1, 3
CARE_WRITE_LIMIT = 60   # changes per minute per person
_care_write_log: dict[str, list[float]] = {}

CARE_ERRORS = {
    "not_member": (403, "You're not in this circle anymore."),
    "not_owner": (403, "Only the circle's organizer can do that."),
    "limit_circles": (403, "You've reached your circle limit. Premium lets you organize up to 3 circles."),
    "limit_members": (403, "This circle is full. The organizer can upgrade to Premium for up to 10 members."),
    "bad_code": (404, "That invite code didn't match a circle. Check it and try again."),
    "already_member": (409, "You're already in this circle."),
    "not_found": (404, "That item was already removed."),
    "owner_cannot_leave": (400, "The organizer can't leave. Delete the circle instead, or keep it."),
    "bad_assignee": (400, "That person isn't in this circle."),
    "too_many_items": (400, "This circle has too many items. Delete some old ones first."),
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")

# Allowed fields per kind: (name, max length or "date"/"time").
CARE_FIELDS = {
    "appointment": [("title", 80), ("date", "date"), ("time", "time"), ("place", 120), ("with", 80), ("notes", 500)],
    "medicine": [("name", 80), ("dose", 80), ("when", 120), ("purpose", 120), ("prescriber", 80), ("pharmacy", 80),
                 ("pharmacy_phone", 40), ("rx_number", 40), ("refill_date", "date"), ("notes", 500)],
    "todo": [("title", 120), ("due", "date"), ("notes", 300)],
    "card": [("person", 60), ("birth_date", "date"), ("phone", 40), ("address", 200), ("conditions", 500),
             ("allergies", 300), ("doctors", 500), ("insurance", 300), ("pharmacy", 200), ("contacts", 500),
             ("hospital", 120), ("notes", 800)],
}
CARE_REQUIRED = {"appointment": "title", "medicine": "name", "todo": "title"}


def _care_clean(kind: str, data) -> dict:
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Something was missing. Please try again.")
    out = {}
    for name, rule in CARE_FIELDS[kind]:
        v = data.get(name)
        if v is None:
            continue
        v = str(v).strip()
        if not v:
            continue
        if rule == "date":
            if not _DATE_RE.match(v):
                raise HTTPException(status_code=400, detail="Please pick a valid date.")
        elif rule == "time":
            if not _TIME_RE.match(v):
                raise HTTPException(status_code=400, detail="Please pick a valid time.")
        else:
            v = v[:rule]
        out[name] = v
    need = CARE_REQUIRED.get(kind)
    if need and not out.get(need):
        raise HTTPException(status_code=400, detail=f"Please add a {need}.")
    return out


def _uuid_or_400(v: str) -> str:
    try:
        return str(_uuid.UUID(str(v)))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="That link doesn't look right.")


async def _care_user(request: Request) -> dict:
    user = await account_user(request.headers.get("authorization", ""))
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in to your CashCow account.")
    return user


def _care_write_guard(user_id: str):
    now = time.time()
    hits = [t for t in _care_write_log.get(user_id, []) if now - t < 60]
    if len(hits) >= CARE_WRITE_LIMIT:
        raise HTTPException(status_code=429, detail="That's a lot of changes at once. Please wait a minute.")
    _care_write_log[user_id] = hits + [now]


async def _care_rpc(fn: str, args: dict):
    if not accounts_enabled():
        raise HTTPException(status_code=503, detail="Circles aren't set up yet.")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(f"{AUTH_SUPABASE_URL}/rest/v1/rpc/{fn}", headers=_auth_headers(), json=args)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Couldn't reach your circle right now. Please try again.")
    if resp.status_code >= 400:
        try:
            msg = str(resp.json().get("message", ""))
        except ValueError:
            msg = ""
        if msg in CARE_ERRORS:
            code, text = CARE_ERRORS[msg]
            raise HTTPException(status_code=code, detail=text)
        logger.error("care rpc %s failed: %s %s", fn, resp.status_code, msg[:200])
        raise HTTPException(status_code=502, detail="Something went wrong saving that. Please try again.")
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


async def _user_premium(user_id: str, app_name: str) -> bool:
    """Same check as /api/entitlements, for any user id (used for circle limits)."""
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(
                f"{AUTH_SUPABASE_URL}/rest/v1/cashcow_entitlements",
                headers=_auth_headers(),
                params={"user_id": f"eq.{user_id}", "app": "in.(" + ",".join(unlocks_for(app_name)) + ")", "select": "*", "order": "updated_at.desc"},
            )
        rows = resp.json() if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return False
    return any(_still_active(r) for r in (rows if isinstance(rows, list) else []))


class CareCircleIn(BaseModel):
    name: str
    display_name: str


class CareJoinIn(BaseModel):
    code: str
    display_name: str


class CareItemIn(BaseModel):
    kind: str
    data: dict
    assigned_to: str | None = None


class CareItemUpdate(BaseModel):
    data: dict | None = None
    done: bool | None = None
    set_assigned: bool = False
    assigned_to: str | None = None


class CareCardIn(BaseModel):
    card: dict


class CareNameIn(BaseModel):
    name: str


class CareMemberIn(BaseModel):
    user_id: str


@app.get("/api/care/limits")
async def care_limits(request: Request):
    user = await _care_user(request)
    premium = await _user_premium(user["id"], CARE_APP)
    return {
        "premium": premium,
        "max_members": CARE_PREMIUM_MEMBERS if premium else CARE_FREE_MEMBERS,
        "max_circles": CARE_PREMIUM_CIRCLES if premium else CARE_FREE_CIRCLES,
    }


@app.get("/api/care/circles")
async def care_circles(request: Request):
    user = await _care_user(request)
    return {"circles": await _care_rpc("care_my_circles", {"p_user": user["id"]}) or []}


@app.post("/api/care/circles")
async def care_create_circle(payload: CareCircleIn, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    premium = await _user_premium(user["id"], CARE_APP)
    return await _care_rpc("care_create", {
        "p_user": user["id"], "p_name": payload.name[:200], "p_display": payload.display_name[:200],
        "p_max_owned": CARE_PREMIUM_CIRCLES if premium else CARE_FREE_CIRCLES,
    })


@app.post("/api/care/join")
async def care_join_circle(payload: CareJoinIn, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    code = re.sub(r"[^A-Za-z0-9]", "", payload.code).upper()[:12]
    if len(code) != 8:
        raise HTTPException(status_code=400, detail="Invite codes are 8 letters and numbers.")
    found = await _care_rpc("care_code_owner", {"p_code": code})
    if not found:
        raise HTTPException(status_code=404, detail=CARE_ERRORS["bad_code"][1])
    owner_premium = await _user_premium(found["owner"], CARE_APP)
    return await _care_rpc("care_join", {
        "p_user": user["id"], "p_code": code, "p_display": payload.display_name[:200],
        "p_max_members": CARE_PREMIUM_MEMBERS if owner_premium else CARE_FREE_MEMBERS,
    })


@app.get("/api/care/circles/{circle_id}")
async def care_get_circle(circle_id: str, request: Request):
    user = await _care_user(request)
    cid = _uuid_or_400(circle_id)
    data = await _care_rpc("care_get", {"p_user": user["id"], "p_circle": cid})
    if not data:
        raise HTTPException(status_code=404, detail="That circle was deleted.")
    owner_premium = await _user_premium(data["circle"]["owner"], CARE_APP)
    data["limits"] = {"premium": owner_premium, "max_members": CARE_PREMIUM_MEMBERS if owner_premium else CARE_FREE_MEMBERS}
    return data


@app.post("/api/care/circles/{circle_id}/items")
async def care_add_item(circle_id: str, payload: CareItemIn, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    if payload.kind not in CARE_REQUIRED:
        raise HTTPException(status_code=400, detail="Unknown item type.")
    return await _care_rpc("care_add_item", {
        "p_user": user["id"], "p_circle": _uuid_or_400(circle_id), "p_kind": payload.kind,
        "p_data": _care_clean(payload.kind, payload.data),
        "p_assigned": _uuid_or_400(payload.assigned_to) if payload.assigned_to else None,
    })


@app.post("/api/care/items/{item_id}/update")
async def care_update_item(item_id: str, payload: CareItemUpdate, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    data = None
    if payload.data is not None:
        kind = str(payload.data.get("_kind", ""))
        if kind not in CARE_REQUIRED:
            raise HTTPException(status_code=400, detail="Unknown item type.")
        data = _care_clean(kind, payload.data)
    await _care_rpc("care_update_item", {
        "p_user": user["id"], "p_item": _uuid_or_400(item_id), "p_data": data, "p_done": payload.done,
        "p_set_assigned": payload.set_assigned,
        "p_assigned": _uuid_or_400(payload.assigned_to) if (payload.set_assigned and payload.assigned_to) else None,
    })
    return {"ok": True}


@app.post("/api/care/items/{item_id}/delete")
async def care_delete_item(item_id: str, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    await _care_rpc("care_delete_item", {"p_user": user["id"], "p_item": _uuid_or_400(item_id)})
    return {"ok": True}


@app.post("/api/care/circles/{circle_id}/card")
async def care_set_card(circle_id: str, payload: CareCardIn, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    await _care_rpc("care_set_card", {"p_user": user["id"], "p_circle": _uuid_or_400(circle_id),
                                      "p_card": _care_clean("card", payload.card)})
    return {"ok": True}


@app.post("/api/care/circles/{circle_id}/rename")
async def care_rename_circle(circle_id: str, payload: CareNameIn, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    await _care_rpc("care_rename", {"p_user": user["id"], "p_circle": _uuid_or_400(circle_id), "p_name": payload.name[:200]})
    return {"ok": True}


@app.post("/api/care/circles/{circle_id}/code")
async def care_new_code(circle_id: str, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    code = await _care_rpc("care_new_code", {"p_user": user["id"], "p_circle": _uuid_or_400(circle_id)})
    return {"invite_code": code}


@app.post("/api/care/circles/{circle_id}/remove")
async def care_remove_member(circle_id: str, payload: CareMemberIn, request: Request):
    user = await _care_user(request)
    _care_write_guard(user["id"])
    await _care_rpc("care_remove_member", {"p_user": user["id"], "p_circle": _uuid_or_400(circle_id),
                                           "p_member": _uuid_or_400(payload.user_id)})
    return {"ok": True}


@app.post("/api/care/circles/{circle_id}/leave")
async def care_leave_circle(circle_id: str, request: Request):
    user = await _care_user(request)
    await _care_rpc("care_leave", {"p_user": user["id"], "p_circle": _uuid_or_400(circle_id)})
    return {"ok": True}


@app.post("/api/care/circles/{circle_id}/delete")
async def care_delete_circle(circle_id: str, request: Request):
    user = await _care_user(request)
    await _care_rpc("care_delete_circle", {"p_user": user["id"], "p_circle": _uuid_or_400(circle_id)})
    return {"ok": True}


# --- One-tap check-ins: "I'm OK", "I need help", mood, and "I need support now" ---
# Each check-in is saved in the circle (everyone sees it in the app), and the urgent
# ones are emailed to everyone else in the circle right away.
CARE_ALERT_LIMIT = 6            # check-ins per person per 10 minutes
_care_alert_log: dict[str, list[float]] = {}
CARE_STATUSES = {"ok", "help", "mood", "crisis"}
CARE_MOODS = {1: "Really low", 2: "Low", 3: "Okay", 4: "Good", 5: "Great"}


class CareAlertIn(BaseModel):
    status: str
    mood: Optional[int] = None
    note: str = ""
    when: str = ""
    lat: Optional[float] = None
    lng: Optional[float] = None


async def _member_emails(user_ids: list) -> list:
    out = []
    async with httpx.AsyncClient(timeout=8) as client:
        for uid in user_ids:
            try:
                r = await client.get(f"{AUTH_SUPABASE_URL}/auth/v1/admin/users/{uid}", headers=_auth_headers())
                email = (r.json() or {}).get("email") if r.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                email = None
            if email:
                out.append(email)
    return out


def _send_circle_email(to: list, subject: str, body: str):
    if not to or not LEAD_GMAIL_ADDRESS or not (LEAD_GMAIL_APP_PASSWORD or _ses_ok()):
        return 0
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("My Caregiver Circle", LEAD_GMAIL_ADDRESS))
    msg["To"] = formataddr(("My Caregiver Circle", LEAD_GMAIL_ADDRESS))
    msg["Bcc"] = ", ".join(to)
    msg.set_content(body)
    _gmail_send(msg)
    return len(to)


def _care_alert_text(status: str, who: str, circle_name: str, when: str, note: str, mood: Optional[int], place: str):
    at = f" at {when}" if when else ""
    extra = (f"\n\nTheir note: {note}" if note else "") + (f"\n\nTheir location: {place}" if place else "")
    tail = f"\n\nSent from the {circle_name} circle in My Caregiver Circle: {CAREGIVER_URL}"
    if status == "help":
        return (f"🆘 {who} needs help", f"{who} tapped \"I need help\"{at}.{extra}\n\nPlease call or check on them now. "
                f"If it's an emergency, call 911.{tail}")
    if status == "crisis":
        return (f"💜 {who} needs support right now", f"{who} tapped \"I need support now\"{at}. They're having a hard time.{extra}\n\n"
                f"Please reach out to them now: call, text or go see them. They were shown the 988 Suicide & Crisis Lifeline "
                f"(call or text 988, free, 24 hours). If you think they're in danger right now, call 911.{tail}")
    return (f"✅ {who} checked in: I'm OK", f"{who} tapped \"I'm OK\"{at}.{extra}{tail}")


@app.post("/api/care/circles/{circle_id}/alert")
async def care_alert(circle_id: str, payload: CareAlertIn, request: Request):
    user = await _care_user(request)
    cid = _uuid_or_400(circle_id)
    status = payload.status if payload.status in CARE_STATUSES else None
    if not status:
        raise HTTPException(status_code=400, detail="That check-in didn't look right. Please try again.")
    now = time.time()
    hits = [t for t in _care_alert_log.get(user["id"], []) if now - t < 600]
    if len(hits) >= CARE_ALERT_LIMIT:
        raise HTTPException(status_code=429, detail="You've checked in a lot just now. If this is an emergency, call 911.")
    _care_alert_log[user["id"]] = hits + [now]

    circle = await _care_rpc("care_get", {"p_user": user["id"], "p_circle": cid})
    if not circle:
        raise HTTPException(status_code=404, detail="That circle was deleted.")
    me = next((m for m in circle.get("members", []) if m.get("user_id") == user["id"]), {})
    who = (me.get("name") or "Someone in your circle")[:60]
    mood = payload.mood if payload.mood in CARE_MOODS else None
    note = re.sub(r"[<>]", "", payload.note or "").strip()[:300]
    when = re.sub(r"[^0-9A-Za-z:,/ .-]", "", payload.when or "")[:40].strip()
    place = ""
    data = {"status": status, "name": who}
    if mood:
        data["mood"] = mood
    if note:
        data["note"] = note
    if when:
        data["when"] = when
    if payload.lat is not None and payload.lng is not None and -90 <= payload.lat <= 90 and -180 <= payload.lng <= 180:
        data["lat"], data["lng"] = round(payload.lat, 5), round(payload.lng, 5)
        place = f"https://maps.google.com/?q={data['lat']},{data['lng']}"
    saved = await _care_rpc("care_add_checkin", {"p_user": user["id"], "p_circle": cid, "p_data": data})

    notified = 0
    if status in ("ok", "help", "crisis"):
        others = [m["user_id"] for m in circle.get("members", []) if m.get("user_id") and m["user_id"] != user["id"]]
        subject, body = _care_alert_text(status, who, circle["circle"].get("name", "your"), when, note, mood, place)
        try:
            emails = await _member_emails(others)
            notified = await asyncio.to_thread(_send_circle_email, emails, subject, body)
        except Exception as e:  # the check-in is saved even if email fails
            logger.error("Circle alert email not sent: %s", type(e).__name__)
    return {"saved": saved, "notified": notified}


# --- CashCow Mail: campaigns through Amazon SES, with campaign and inbox scanners ---
# All of it lives in mail.py (next to this file). Database: cashcow_mail.sql.
import mail as cashcow_mail

cashcow_mail.register(
    app,
    account_user=lambda auth: account_user(auth),
    auth_headers=_auth_headers,
    supabase_url=AUTH_SUPABASE_URL,
    check_rate_limit=check_rate_limit,
    logger=logger,
    public_api=PUBLIC_API_URL,
    user_premium=lambda uid: _user_premium(uid, "scamshield"),
)


# --- CashCow eCommerce: control dashboard for the Ecwid store (ecom.py, ecom.sql, ecom_zips.json) ---
import ecom as cashcow_ecom

cashcow_ecom.register(app, account_user=lambda auth: account_user(auth), auth_headers=_auth_headers,
                      supabase_url=AUTH_SUPABASE_URL, logger=logger)


# --- SiftFlow: one app, the best AI for each job (siftflow.py; app in the Siftflow repo) ---
import siftflow

siftflow.register(app, account_user=lambda auth: account_user(auth), auth_headers=_auth_headers,
                  supabase_url=AUTH_SUPABASE_URL, logger=logger)


# --- AnswerPro: AI receptionist for any business, by phone and website chat (answerpro.py; app in the AnswerPro repo) ---
import answerpro
from email import policy as _email_policy


async def _answerpro_email(to: str, subject: str, text: str) -> None:
    msg = EmailMessage()
    msg["From"] = cashcow_mail.MAIL_FROM
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    await cashcow_mail.ses_send_raw(msg.as_bytes(policy=_email_policy.SMTP), to)


async def _cashcow_member(user_id: str, app_name: str):
    """Returns the purchase that unlocks this app for the user (its own or All Access), or None."""
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(f"{AUTH_SUPABASE_URL}/rest/v1/cashcow_entitlements", headers=_auth_headers(),
                                    params={"user_id": f"eq.{user_id}", "app": "in.(" + ",".join(unlocks_for(app_name)) + ")",
                                            "select": "*", "order": "updated_at.desc"})
        rows = resp.json() if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return None
    rows = rows if isinstance(rows, list) else []
    rows.sort(key=lambda r: r.get("app") != "business")      # a Business plan wins over All Access
    for row in rows:
        if _still_active(row):
            return {"app": row.get("app"), "plan": row.get("plan")}
    return None


answerpro.register(app, account_user=lambda auth: account_user(auth), auth_headers=_auth_headers,
                   supabase_url=AUTH_SUPABASE_URL, logger=logger, twilio_params=_twilio_params,
                   twilio_auth=lambda: (_twilio_sid_seen.get("sid") or TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
                   send_email=_answerpro_email, member=_cashcow_member)


# --- E-signatures for My Letter Helper agreements (esign.py) ---
import esign as cashcow_esign

cashcow_esign.register(app, account_user=lambda auth: account_user(auth), auth_headers=_auth_headers,
                       supabase_url=AUTH_SUPABASE_URL, logger=logger, send_email=_answerpro_email, member=_cashcow_member)


# --- CashCow Business: the business app for All Access Business (business.py; app in the CashCow-Business repo) ---
import business as cashcow_business

cashcow_business.register(app, account_user=lambda auth: account_user(auth), auth_headers=_auth_headers,
                          supabase_url=AUTH_SUPABASE_URL, logger=logger, send_email=_answerpro_email,
                          member=_cashcow_member)
import business_tools as cashcow_business_tools

cashcow_business_tools.register(app, logger=logger)
import business_nursing as cashcow_business_nursing

cashcow_business_nursing.register(app, logger=logger)
import business_homecare as cashcow_business_homecare

cashcow_business_homecare.register(app, logger=logger)

# Staffing connector: facility portal, nurse sign-up, shift alerts (business_connector.py).
import business_connector as cashcow_business_connector

cashcow_business_connector.register(app, logger=logger)

# Built-in video calls: Daily rooms with DAILY_API_KEY, otherwise free one-on-one calls (business_video.py).
import business_video as cashcow_business_video

cashcow_business_video.register(app, logger=logger)

# AI Staff: one dashboard of AI workers (receptionist, billing, reviews, posts, bookkeeping, morning report) (business_staff.py).
import business_staff as cashcow_business_staff

cashcow_business_staff.register(app, logger=logger, save_entitlement=save_entitlement, still_active=_still_active,
                               auth_headers=_auth_headers, supabase_url=AUTH_SUPABASE_URL)

# All Things Biblical: the Printful shop app inside messengerangelhelper.com (not part of All Access).
import atb as all_things_biblical

all_things_biblical.register(app, send_email=_answerpro_email, logger=logger)


# --- ScamShield "My Data Exposure": has this email shown up in a data breach? ---
# Uses Have I Been Pwned (haveibeenpwned.com, key in HIBP_API_KEY). Premium only:
# ScamShield Premium or CashCow All Access, proven by a signed-in account or by the
# Stripe checkout session saved on the phone of someone who bought without an account.
HIBP_API_KEY = os.getenv("HIBP_API_KEY", "").strip()
_EXPOSURE_LOG: dict = {}
EXPOSURE_LIMIT = 10            # lookups per person per hour
_TAG_RE = re.compile(r"<[^>]+>")


class ExposureIn(BaseModel):
    email: str
    session_id: str = ""


def _exposure_rate(key: str):
    now = time.time()
    hits = [t for t in _EXPOSURE_LOG.get(key, []) if now - t < 3600]
    if len(hits) >= EXPOSURE_LIMIT:
        raise HTTPException(status_code=429, detail="You've run 10 exposure checks this hour. Please try again later.")
    hits.append(now)
    _EXPOSURE_LOG[key] = hits


async def _session_premium(session_id: str, app_name: str) -> bool:
    if not STRIPE_SECRET_KEY or not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", session_id or ""):
        return False
    try:
        session = await asyncio.to_thread(stripe.checkout.Session.retrieve, session_id, expand=["subscription"])
    except stripe.error.StripeError:
        return False
    bought = (session.get("metadata") or {}).get("app")
    if bought not in unlocks_for(app_name):
        return False
    paid = session.get("status") == "complete" and session.get("payment_status") in ("paid", "no_payment_required")
    sub = session.get("subscription")
    if sub and not isinstance(sub, str):
        return paid and sub.get("status") in ("active", "trialing", "past_due")
    return paid


@app.post("/api/data-exposure")
async def data_exposure(payload: ExposureIn, request: Request):
    email = (payload.email or "").strip().lower()
    if not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,190}\.[a-z]{2,24}", email):
        raise HTTPException(status_code=400, detail="Type a full email address, like name@example.com.")
    if not HIBP_API_KEY:
        raise HTTPException(status_code=503, detail="The breach check isn't switched on yet. Please try again later.")

    user = await account_user(request.headers.get("authorization", ""))
    premium = bool(user) and await _user_premium(user["id"], "scamshield")
    if not premium and payload.session_id:
        premium = await _session_premium(payload.session_id, "scamshield")
    if not premium:
        raise HTTPException(status_code=402, detail="The breach check is part of ScamShield Premium and CashCow All Access.")

    ip = request.client.host if request.client else "unknown"
    _exposure_rate(user["id"] if user else f"ip:{ip}")
    own = bool(user) and user.get("email", "").lower() == email

    try:
        async with httpx.AsyncClient(timeout=12) as client:
            resp = await client.get(
                f"https://haveibeenpwned.com/api/v3/breachedaccount/{quote(email)}",
                params={"truncateResponse": "false"},
                headers={"hibp-api-key": HIBP_API_KEY, "user-agent": "CashCow-ScamShield"},
            )
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Couldn't reach the breach database. Try again in a minute.")
    if resp.status_code == 404:
        return {"email": email, "breaches": [], "hidden": 0}
    if resp.status_code == 429:
        raise HTTPException(status_code=429, detail="The breach database is busy. Try again in a minute.")
    if resp.status_code != 200:
        logger.error("HIBP lookup failed: %s", resp.status_code)
        raise HTTPException(status_code=502, detail="The breach check isn't working right now. Try again later.")

    breaches, hidden = [], 0
    for b in resp.json():
        # Sensitive breaches (for example adult sites) are shown only for the account's own email.
        if b.get("IsSensitive") and not own:
            hidden += 1
            continue
        if b.get("IsSpamList"):
            continue
        breaches.append({
            "title": b.get("Title") or b.get("Name", ""),
            "domain": b.get("Domain", ""),
            "date": b.get("BreachDate", ""),
            "data": (b.get("DataClasses") or [])[:12],
            "about": _TAG_RE.sub("", b.get("Description") or "")[:400],
            "verified": bool(b.get("IsVerified")),
        })
    breaches.sort(key=lambda x: x["date"], reverse=True)
    return {"email": email, "breaches": breaches[:60], "hidden": hidden}
