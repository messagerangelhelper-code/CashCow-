"""CashCow Business: the business app (quotes and invoices first; reviews, staff, checklists and more to follow).

Runs inside the CashCow API (its own /api/biz/ routes and biz_ tables).
App: CashCow-Business repo (folder web/), a Render static site.
Database: biz_accounts, biz_customers, biz_documents (migration in the CashCow-Business repo).

Payments use Stripe Connect: each business connects its own Stripe (Express) account, and its
customers pay invoices straight to that business. CashCow's key is STRIPE_SECRET_KEY.
Optional Render settings:
  BUSINESS_APP_URL      the app's address (default https://cashcow-business.onrender.com)
  BUSINESS_FEE_PERCENT  CashCow's cut of each invoice payment, e.g. 1 for 1% (default 0)
"""

import asyncio
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import httpx
import stripe
from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

APP_URL = (os.environ.get("BUSINESS_APP_URL") or "https://cashcow-business.onrender.com").strip().rstrip("/")
FEE_PERCENT = float(os.environ.get("BUSINESS_FEE_PERCENT") or 0)
TRIAL_DOCS = 3                       # quotes and invoices allowed before a Business plan
TRIAL_STAFF = 2                      # staff on the time clock before a Business plan
BUSINESS_PLANS = {"biz_starter", "biz_pro", "biz_plus"}

_ctx = {}


def _log():
    return _ctx["logger"]


class _DbError(HTTPException):
    def __init__(self):
        super().__init__(status_code=503, detail="The business app's database isn't reachable right now. Try again soon.")


async def _db(method: str, path: str, body=None, prefer: str = "") -> list:
    headers = dict(_ctx["headers"]())
    if prefer:
        headers["Prefer"] = prefer
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.request(method, f"{_ctx['url']}/rest/v1/{path}", json=body, headers=headers)
    if r.status_code >= 300:
        _log().error("Business %s %s failed (%s): %s", method, path.split("?")[0], r.status_code, r.text[:200])
        raise _DbError()
    try:
        return r.json() if r.content else []
    except ValueError:
        return []


def _uuid_ok(v: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", v or ""))


async def current_user(authorization: str) -> dict:
    user = await _ctx["account_user"](authorization)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    return user


async def account_for(user: dict) -> dict:
    rows = await _db("GET", f"biz_accounts?owner_id=eq.{user['id']}&select=*")
    if rows:
        return rows[0]
    rows = await _db("POST", "biz_accounts?on_conflict=owner_id", {"owner_id": user["id"], "email": user.get("email", "")},
                     prefer="return=representation,resolution=merge-duplicates")
    return rows[0]


async def plan_of(user: dict) -> dict:
    got = await _ctx["member"](user["id"], "business") if _ctx.get("member") else None
    if got and got.get("plan") in BUSINESS_PLANS:
        return {"business": True, "plan": got["plan"]}
    return {"business": False, "plan": (got or {}).get("plan") or ""}


_hits: dict = {}


def _limit(request: Request, per_minute: int = 30) -> None:
    import time
    key = request.client.host if request.client else "?"
    now = time.time()
    hits = [t for t in _hits.get(key, []) if now - t < 60]
    if len(hits) >= per_minute:
        raise HTTPException(status_code=429, detail="Too many tries. Please wait a minute.")
    hits.append(now)
    _hits[key] = hits
    if len(_hits) > 5000:
        _hits.clear()


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def totals(items: list, tax_rate: float) -> tuple:
    sub = sum(int(round(float(i.get("qty") or 0) * int(i.get("price") or 0))) for i in items)
    tax = int(round(sub * (tax_rate or 0) / 100))
    return sub, tax, sub + tax


# ---------------------------------------------------------------- requests

class Item(BaseModel):
    desc: str = Field(..., min_length=1, max_length=300)
    qty: float = Field(default=1, gt=0, le=100000)
    price: int = Field(default=0, ge=0, le=100_000_000)      # cents


class DocRequest(BaseModel):
    kind: str = Field(..., pattern="^(quote|invoice)$")
    customer_name: str = Field(..., min_length=1, max_length=120)
    customer_email: str = Field(default="", max_length=120)
    customer_phone: str = Field(default="", max_length=30)
    customer_address: str = Field(default="", max_length=300)
    items: list[Item] = Field(..., min_length=1, max_length=50)
    tax_rate: float = Field(default=0, ge=0, le=30)
    notes: str = Field(default="", max_length=2000)
    due_days: int = Field(default=14, ge=0, le=120)


class ProfileRequest(BaseModel):
    business_name: str = Field(default="", max_length=120)
    phone: str = Field(default="", max_length=30)
    address: str = Field(default="", max_length=300)
    logo_url: str = Field(default="", max_length=500)
    payment_note: str = Field(default="", max_length=500)


class CustomerRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    email: str = Field(default="", max_length=120)
    phone: str = Field(default="", max_length=30)
    address: str = Field(default="", max_length=300)
    notes: str = Field(default="", max_length=2000)


async def save_customer(owner_id: str, name: str, email: str, phone: str, address: str, source: str) -> str:
    """Adds the customer to the shared list (or finds them by email or phone). Returns their id."""
    for field, value in (("email", email.lower()), ("phone", phone)):
        if value:
            rows = await _db("GET", f"biz_customers?owner_id=eq.{owner_id}&{field}=eq.{quote(value, safe='')}&select=id&limit=1")
            if rows:
                return rows[0]["id"]
    rows = await _db("POST", "biz_customers", {"owner_id": owner_id, "name": name, "email": email.lower(), "phone": phone,
                                               "address": address, "source": source}, prefer="return=representation")
    return rows[0]["id"]


async def send_doc_email(acct: dict, doc: dict, reminder: bool = False) -> None:
    to = doc.get("customer_email")
    if not to:
        raise HTTPException(status_code=400, detail="Add the customer's email first.")
    who = acct.get("business_name") or "Your service provider"
    kind = "quote" if doc["kind"] == "quote" else "invoice"
    link = f"{APP_URL}/doc.html?t={doc['public_token']}"
    lines = [f"Hi {doc.get('customer_name') or 'there'},", ""]
    if reminder:
        lines.append(f"A friendly reminder: invoice {doc['number']} from {who} for {money(doc['total'])} is due.")
    elif kind == "quote":
        lines.append(f"{who} sent you quote {doc['number']} for {money(doc['total'])}. You can review and accept it here:")
    else:
        lines.append(f"{who} sent you invoice {doc['number']} for {money(doc['total'])}"
                     + (f", due {doc['due_date']}" if doc.get("due_date") else "") + ". You can view and pay it here:")
    lines += ["", link, "", f"Thank you,", who]
    if acct.get("phone"):
        lines.append(acct["phone"])
    subject = (f"Reminder: invoice {doc['number']} from {who}" if reminder
               else f"{'Quote' if kind == 'quote' else 'Invoice'} {doc['number']} from {who}")
    await _ctx["send_email"](to, subject, "\n".join(lines))


async def reminder_loop():
    """Once an hour: email a reminder for invoices 3+ days past due (at most 3 reminders, 3 days apart)."""
    while True:
        await asyncio.sleep(3600)
        try:
            today = date.today().isoformat()
            rows = await _db("GET", f"biz_documents?kind=eq.invoice&status=eq.sent&due_date=lt.{today}&reminders=lt.3&select=*&limit=50")
            try:
                import business_staff
                paused = await business_staff.billing_paused_owners()      # Billing clerk paused in AI Staff
            except Exception:
                paused = set()
            for doc in rows:
                if doc["owner_id"] in paused:
                    continue
                last = doc.get("last_reminder_at")
                if last and datetime.now(timezone.utc) - datetime.fromisoformat(last.replace("Z", "+00:00")) < timedelta(days=3):
                    continue
                if date.fromisoformat(doc["due_date"]) > date.today() - timedelta(days=3):
                    continue
                acct = (await _db("GET", f"biz_accounts?owner_id=eq.{doc['owner_id']}&select=*")) or [{}]
                try:
                    await send_doc_email(acct[0], doc, reminder=True)
                    await _db("PATCH", f"biz_documents?id=eq.{doc['id']}", {"reminders": (doc.get("reminders") or 0) + 1,
                                                                          "last_reminder_at": datetime.now(timezone.utc).isoformat()})
                except Exception as e:
                    _log().error("Business reminder failed: %s", type(e).__name__)
        except Exception as e:
            _log().error("Business reminder loop: %s", type(e).__name__)


class StaffRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    phone: str = Field(default="", max_length=30)
    email: str = Field(default="", max_length=120)
    zip: str = Field(default="", max_length=10)
    travel_miles: int = Field(default=25, ge=1, le=500)
    role: str = Field(default="", max_length=60)
    pin: str = Field(default="", pattern=r"^(|\d{4,6})$")
    hourly_rate: int = Field(default=0, ge=0, le=100_000)
    active: bool = True


class ShiftRequest(BaseModel):
    staff_id: str = Field(..., min_length=36, max_length=36)
    starts_at: str = Field(..., max_length=40)
    ends_at: str = Field(..., max_length=40)
    note: str = Field(default="", max_length=200)


class PunchFix(BaseModel):
    in_at: str = Field(..., max_length=40)
    out_at: str = Field(default="", max_length=40)


class ClockRequest(BaseModel):
    staff_id: str = Field(..., min_length=36, max_length=36)
    pin: str = Field(..., pattern=r"^\d{4,6}$")
    action: str = Field(default="status", pattern="^(status|in|out)$")
    lat: float | None = None
    lng: float | None = None


def pin_hash(owner_id: str, pin: str) -> str:
    import hashlib
    return hashlib.sha256(f"cashcow-clock:{owner_id}:{pin}".encode()).hexdigest()


def _ts(v: str) -> datetime:
    t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("time needs a time zone")
    return t


def _hours(punch: dict) -> float:
    if not punch.get("out_at"):
        return 0.0
    return max(0.0, (_ts(punch["out_at"]) - _ts(punch["in_at"])).total_seconds() / 3600)


def public_view(doc: dict, acct: dict) -> dict:
    keep = ("kind", "number", "status", "customer_name", "customer_address", "items", "tax_rate", "subtotal", "tax", "total",
            "notes", "due_date", "created_at", "paid_at", "accepted_at")
    out = {k: doc.get(k) for k in keep}
    out["business"] = {k: acct.get(k) for k in ("business_name", "phone", "address", "logo_url", "payment_note")}
    out["business"]["email"] = acct.get("email")
    out["can_pay"] = doc["kind"] == "invoice" and doc["status"] in ("sent", "draft") and bool(acct.get("charges_enabled"))
    return out


def register(app, *, account_user, auth_headers, supabase_url, logger, send_email, member, rate_limit=None):
    _ctx.update(account_user=account_user, headers=auth_headers, url=supabase_url, logger=logger,
                send_email=send_email, member=member)
    logger.info("Business app config: stripe=%s fee=%s%%", bool(stripe.api_key), FEE_PERCENT)

    on_event = getattr(app, "on_event", None)
    if on_event:
        @on_event("startup")
        async def _biz_start():
            asyncio.create_task(reminder_loop())

    # ---- the owner

    @app.get("/api/biz/me")
    async def biz_me(authorization: str = Header(default="")):
        user = await current_user(authorization)
        acct = await account_for(user)
        if acct.get("stripe_account") and not acct.get("charges_enabled"):
            try:
                a = await asyncio.to_thread(stripe.Account.retrieve, acct["stripe_account"])
                if a.get("charges_enabled"):
                    await _db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", {"charges_enabled": True})
                    acct["charges_enabled"] = True
            except stripe.error.StripeError as e:
                logger.error("Business Stripe account check failed: %s", type(e).__name__)
        plan = await plan_of(user)
        count = len(await _db("GET", f"biz_documents?owner_id=eq.{user['id']}&select=id&limit=100"))
        return {"email": user.get("email", ""), "account": {k: v for k, v in acct.items() if k not in ("stripe_account", "clock_token")},
                "connected": bool(acct.get("stripe_account")), "plan": plan, "docs_used": count,
                "trial_left": None if plan["business"] else max(0, TRIAL_DOCS - count), "trial_staff": TRIAL_STAFF}

    @app.post("/api/biz/profile")
    async def biz_profile(req: ProfileRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        await account_for(user)
        logo = req.logo_url.strip()
        if logo and not logo.startswith("https://"):
            raise HTTPException(status_code=400, detail="The logo link must start with https://")
        rows = await _db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", {
            "business_name": req.business_name.strip(), "phone": req.phone.strip(), "address": req.address.strip(),
            "logo_url": logo, "payment_note": req.payment_note.strip()}, prefer="return=representation")
        return {"account": {k: v for k, v in rows[0].items() if k != "stripe_account"}}

    @app.post("/api/biz/connect")
    async def biz_connect(authorization: str = Header(default="")):
        """Starts (or continues) connecting the owner's own Stripe account, so customers pay them directly."""
        user = await current_user(authorization)
        if not stripe.api_key:
            raise HTTPException(status_code=503, detail="Payments aren't set up yet.")
        acct = await account_for(user)
        try:
            sid = acct.get("stripe_account")
            if not sid:
                a = await asyncio.to_thread(stripe.Account.create, type="express", country="US", email=user.get("email") or None,
                                            capabilities={"card_payments": {"requested": True}, "transfers": {"requested": True}},
                                            business_profile={"name": acct.get("business_name") or None},
                                            metadata={"cashcow_user": user["id"]})
                sid = a["id"]
                await _db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", {"stripe_account": sid})
            link = await asyncio.to_thread(stripe.AccountLink.create, account=sid, type="account_onboarding",
                                           refresh_url=f"{APP_URL}/?connect=retry", return_url=f"{APP_URL}/?connect=done")
        except stripe.error.StripeError as e:
            logger.error("Business Connect failed: %s", getattr(e, "user_message", None) or type(e).__name__)
            raise HTTPException(status_code=502, detail="Stripe couldn't start the connection. Try again in a minute.")
        return {"url": link["url"]}

    @app.post("/api/biz/stripe-dashboard")
    async def biz_stripe_dashboard(authorization: str = Header(default="")):
        user = await current_user(authorization)
        acct = await account_for(user)
        if not acct.get("stripe_account"):
            raise HTTPException(status_code=400, detail="Connect your payouts first.")
        try:
            link = await asyncio.to_thread(stripe.Account.create_login_link, acct["stripe_account"])
        except stripe.error.StripeError:
            raise HTTPException(status_code=502, detail="Stripe couldn't open your payouts page. Finish connecting first.")
        return {"url": link["url"]}

    # ---- customers (shared by every tool in the app)

    @app.get("/api/biz/customers")
    async def biz_customers(authorization: str = Header(default="")):
        user = await current_user(authorization)
        return {"customers": await _db("GET", f"biz_customers?owner_id=eq.{user['id']}&select=*&order=name.asc&limit=1000")}

    @app.post("/api/biz/customers")
    async def biz_add_customer(req: CustomerRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        cid = await save_customer(user["id"], req.name.strip(), req.email.strip(), req.phone.strip(), req.address.strip(), "owner")
        if req.notes.strip():
            await _db("PATCH", f"biz_customers?id=eq.{cid}", {"notes": req.notes.strip()})
        return {"id": cid}

    @app.post("/api/biz/customers/import-answerpro")
    async def biz_import_answerpro(authorization: str = Header(default="")):
        """Copies the people AnswerPro talked to into the customer list."""
        user = await current_user(authorization)
        biz = await _db("GET", f"ap_businesses?owner_id=eq.{user['id']}&select=id")
        if not biz:
            return {"added": 0}
        convs = await _db("GET", f"ap_conversations?business_id=eq.{biz[0]['id']}&select=caller_name,caller_phone,caller_email&limit=500")
        before = len(await _db("GET", f"biz_customers?owner_id=eq.{user['id']}&select=id&limit=5000"))
        for c in convs:
            if (c.get("caller_phone") or c.get("caller_email")) and c.get("caller_name"):
                await save_customer(user["id"], c["caller_name"], c.get("caller_email") or "", c.get("caller_phone") or "", "", "answerpro")
        after = len(await _db("GET", f"biz_customers?owner_id=eq.{user['id']}&select=id&limit=5000"))
        return {"added": after - before}

    # ---- quotes and invoices

    @app.get("/api/biz/documents")
    async def biz_documents(authorization: str = Header(default="")):
        user = await current_user(authorization)
        return {"documents": await _db("GET", f"biz_documents?owner_id=eq.{user['id']}&select=*&order=created_at.desc&limit=300")}

    async def _next_number(owner_id: str, kind: str) -> str:
        rows = await _db("GET", f"biz_documents?owner_id=eq.{owner_id}&kind=eq.{kind}&select=id&limit=10000")
        return f"{'Q' if kind == 'quote' else 'INV'}-{1001 + len(rows)}"

    @app.post("/api/biz/documents")
    async def biz_create_document(req: DocRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        plan = await plan_of(user)
        if not plan["business"]:
            import business_staff
            if await business_staff.may_use(user, "billing"):        # paid for the AI Billing clerk
                plan = {"business": True}
        if not plan["business"]:
            used = len(await _db("GET", f"biz_documents?owner_id=eq.{user['id']}&select=id&limit=100"))
            if used >= TRIAL_DOCS:
                raise HTTPException(status_code=402, detail="Your free quotes and invoices are used up. Upgrade to All Access Business to keep going.")
        items = [i.model_dump() for i in req.items]
        sub, tax, total = totals(items, req.tax_rate)
        cid = await save_customer(user["id"], req.customer_name.strip(), req.customer_email.strip(), req.customer_phone.strip(),
                                  req.customer_address.strip(), "invoice")
        row = {"owner_id": user["id"], "customer_id": cid, "kind": req.kind, "number": await _next_number(user["id"], req.kind),
               "customer_name": req.customer_name.strip(), "customer_email": req.customer_email.strip().lower(),
               "customer_phone": req.customer_phone.strip(), "customer_address": req.customer_address.strip(),
               "items": items, "tax_rate": req.tax_rate, "subtotal": sub, "tax": tax, "total": total, "notes": req.notes.strip(),
               "due_date": (date.today() + timedelta(days=req.due_days)).isoformat() if req.kind == "invoice" else None,
               "public_token": secrets.token_urlsafe(18), "status": "draft"}
        rows = await _db("POST", "biz_documents", row, prefer="return=representation")
        return {"document": rows[0]}

    async def _own_doc(user: dict, did: str) -> dict:
        if not _uuid_ok(did):
            raise HTTPException(status_code=404, detail="Not found.")
        rows = await _db("GET", f"biz_documents?id=eq.{did}&owner_id=eq.{user['id']}&select=*")
        if not rows:
            raise HTTPException(status_code=404, detail="Not found.")
        return rows[0]

    @app.post("/api/biz/documents/{did}/send")
    async def biz_send(did: str, authorization: str = Header(default="")):
        user = await current_user(authorization)
        doc = await _own_doc(user, did)
        if doc["status"] in ("paid", "void"):
            raise HTTPException(status_code=400, detail="This one is already closed.")
        acct = await account_for(user)
        await send_doc_email(acct, doc)
        if doc["status"] == "draft":
            await _db("PATCH", f"biz_documents?id=eq.{did}", {"status": "sent", "sent_at": datetime.now(timezone.utc).isoformat()})
        return {"ok": True, "link": f"{APP_URL}/doc.html?t={doc['public_token']}"}

    @app.post("/api/biz/documents/{did}/status")
    async def biz_set_status(did: str, request: Request, authorization: str = Header(default="")):
        """Owner marks an invoice paid (cash, check, Zelle) or voids a quote or invoice."""
        user = await current_user(authorization)
        doc = await _own_doc(user, did)
        body = await request.json()
        status = body.get("status")
        if status not in ("paid", "void", "sent"):
            raise HTTPException(status_code=400, detail="Unknown status.")
        values = {"status": status}
        if status == "paid":
            values["paid_at"] = datetime.now(timezone.utc).isoformat()
            values["paid_how"] = str(body.get("how") or "marked paid")[:40]
        await _db("PATCH", f"biz_documents?id=eq.{doc['id']}", values)
        if status == "paid" and doc["kind"] == "invoice":
            import business_tools
            asyncio.create_task(business_tools.auto_review_after_paid(doc))
        return {"ok": True}

    @app.post("/api/biz/documents/{did}/invoice")
    async def biz_quote_to_invoice(did: str, authorization: str = Header(default="")):
        user = await current_user(authorization)
        q = await _own_doc(user, did)
        if q["kind"] != "quote":
            raise HTTPException(status_code=400, detail="Only quotes can become invoices.")
        row = {k: q[k] for k in ("owner_id", "customer_id", "customer_name", "customer_email", "customer_phone", "customer_address",
                                 "items", "tax_rate", "subtotal", "tax", "total", "notes")}
        row.update(kind="invoice", number=await _next_number(user["id"], "invoice"), status="draft",
                   due_date=(date.today() + timedelta(days=14)).isoformat(), public_token=secrets.token_urlsafe(18), from_quote=q["id"])
        rows = await _db("POST", "biz_documents", row, prefer="return=representation")
        return {"document": rows[0]}

    # ---- staff scheduler and time clock

    async def _own_staff(user: dict, sid: str) -> dict:
        if not _uuid_ok(sid):
            raise HTTPException(status_code=404, detail="Not found.")
        rows = await _db("GET", f"biz_staff?id=eq.{sid}&owner_id=eq.{user['id']}&select=*")
        if not rows:
            raise HTTPException(status_code=404, detail="Not found.")
        return rows[0]

    @app.get("/api/biz/staff")
    async def biz_staff(authorization: str = Header(default="")):
        user = await current_user(authorization)
        acct = await account_for(user)
        rows = await _db("GET", f"biz_staff?owner_id=eq.{user['id']}&select=id,name,phone,email,zip,travel_miles,role,hourly_rate,active&order=name.asc")
        open_rows = await _db("GET", f"biz_punches?owner_id=eq.{user['id']}&out_at=is.null&select=staff_id,in_at")
        on = {r["staff_id"]: r["in_at"] for r in open_rows}
        for r in rows:
            r["clocked_in_at"] = on.get(r["id"])
        return {"staff": rows, "clock_url": f"{APP_URL}/clock.html?k={acct.get('clock_token', '')}"}

    @app.post("/api/biz/staff")
    async def biz_add_staff(req: StaffRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        if not req.pin:
            raise HTTPException(status_code=400, detail="Give them a 4 to 6 digit PIN for clocking in.")
        plan = await plan_of(user)
        if not plan["business"]:
            count = len(await _db("GET", f"biz_staff?owner_id=eq.{user['id']}&active=eq.true&select=id"))
            if count >= TRIAL_STAFF:
                raise HTTPException(status_code=402, detail=f"The free trial includes {TRIAL_STAFF} staff. Upgrade to All Access Business for your whole team.")
        import staffing_profiles as SP
        rows = await _db("POST", "biz_staff", {"owner_id": user["id"], "name": req.name.strip(), "phone": req.phone.strip(), "email": req.email.strip().lower(), "role": req.role.strip(),
                                               "pin_hash": pin_hash(user["id"], req.pin), "hourly_rate": req.hourly_rate,
                                               "travel_miles": req.travel_miles, **(await SP.zip_fields(req.zip))},
                         prefer="return=representation")
        return {"id": rows[0]["id"]}

    @app.post("/api/biz/staff/{sid}")
    async def biz_update_staff(sid: str, req: StaffRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        await _own_staff(user, sid)
        import staffing_profiles as SP
        values = {"name": req.name.strip(), "phone": req.phone.strip(), "email": req.email.strip().lower(), "role": req.role.strip(),
                  "hourly_rate": req.hourly_rate, "active": req.active, "travel_miles": req.travel_miles, **(await SP.zip_fields(req.zip))}
        if req.pin:
            values["pin_hash"] = pin_hash(user["id"], req.pin)
        await _db("PATCH", f"biz_staff?id=eq.{sid}", values)
        return {"ok": True}

    @app.get("/api/biz/shifts")
    async def biz_shifts(start: str, authorization: str = Header(default=""), days: int = 7):
        user = await current_user(authorization)
        try:
            a = _ts(start)
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad start time.")
        b = a + timedelta(days=max(1, min(days, 31)))
        rows = await _db("GET", f"biz_shifts?owner_id=eq.{user['id']}&status=neq.cancelled&starts_at=gte.{quote(a.isoformat(), safe='')}"
                                f"&starts_at=lt.{quote(b.isoformat(), safe='')}&select=*&order=starts_at")
        return {"shifts": rows}

    @app.post("/api/biz/shifts")
    async def biz_add_shift(req: ShiftRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        await _own_staff(user, req.staff_id)
        try:
            a, b = _ts(req.starts_at), _ts(req.ends_at)
        except ValueError:
            raise HTTPException(status_code=400, detail="Pick a start and end time.")
        if b <= a or b - a > timedelta(hours=24):
            raise HTTPException(status_code=400, detail="The shift must end after it starts (24 hours at most).")
        rows = await _db("POST", "biz_shifts", {"owner_id": user["id"], "staff_id": req.staff_id, "starts_at": a.isoformat(),
                                                "ends_at": b.isoformat(), "note": req.note.strip()}, prefer="return=representation")
        return {"shift": rows[0]}

    @app.post("/api/biz/shifts/{shid}/delete")
    async def biz_delete_shift(shid: str, authorization: str = Header(default="")):
        user = await current_user(authorization)
        if not _uuid_ok(shid):
            raise HTTPException(status_code=404, detail="Not found.")
        await _db("DELETE", f"biz_shifts?id=eq.{shid}&owner_id=eq.{user['id']}")
        return {"ok": True}

    @app.get("/api/biz/timesheet")
    async def biz_timesheet(start: str, authorization: str = Header(default=""), days: int = 7):
        user = await current_user(authorization)
        try:
            a = _ts(start)
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad start time.")
        b = a + timedelta(days=max(1, min(days, 31)))
        punches = await _db("GET", f"biz_punches?owner_id=eq.{user['id']}&in_at=gte.{quote(a.isoformat(), safe='')}"
                                   f"&in_at=lt.{quote(b.isoformat(), safe='')}&select=*&order=in_at")
        staff = {r["id"]: r for r in await _db("GET", f"biz_staff?owner_id=eq.{user['id']}&select=id,name,hourly_rate")}
        totals = {}
        for p in punches:
            t = totals.setdefault(p["staff_id"], {"staff_id": p["staff_id"], "name": staff.get(p["staff_id"], {}).get("name", "?"), "hours": 0.0, "pay": 0})
            t["hours"] += _hours(p)
        for t in totals.values():
            t["hours"] = round(t["hours"], 2)
            t["pay"] = int(round(t["hours"] * (staff.get(t["staff_id"], {}).get("hourly_rate") or 0)))
        return {"punches": punches, "totals": sorted(totals.values(), key=lambda t: t["name"])}

    @app.post("/api/biz/punches/{pid}")
    async def biz_fix_punch(pid: str, req: PunchFix, authorization: str = Header(default="")):
        user = await current_user(authorization)
        if not _uuid_ok(pid):
            raise HTTPException(status_code=404, detail="Not found.")
        try:
            a = _ts(req.in_at)
            b = _ts(req.out_at) if req.out_at else None
        except ValueError:
            raise HTTPException(status_code=400, detail="Pick the times.")
        if b and b <= a:
            raise HTTPException(status_code=400, detail="Clock-out must be after clock-in.")
        await _db("PATCH", f"biz_punches?id=eq.{pid}&owner_id=eq.{user['id']}",
                  {"in_at": a.isoformat(), "out_at": b.isoformat() if b else None, "edited": True})
        return {"ok": True}

    # The time clock page (any phone or a tablet at the shop), opened with the business's secret clock link.
    async def _clock_account(token: str) -> dict:
        if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
            raise HTTPException(status_code=404, detail="This clock link isn't valid.")
        rows = await _db("GET", f"biz_accounts?clock_token=eq.{token}&select=owner_id,business_name")
        if not rows:
            raise HTTPException(status_code=404, detail="This clock link isn't valid.")
        return rows[0]

    @app.get("/api/biz/clock/{token}")
    async def biz_clock_page(token: str, request: Request):
        _limit(request)
        acct = await _clock_account(token)
        staff = await _db("GET", f"biz_staff?owner_id=eq.{acct['owner_id']}&active=eq.true&select=id,name&order=name.asc")
        return {"business": acct.get("business_name") or "Time clock", "staff": [{"id": r["id"], "name": r["name"]} for r in staff]}

    @app.post("/api/biz/clock/{token}")
    async def biz_clock(token: str, req: ClockRequest, request: Request):
        _limit(request, 12)
        acct = await _clock_account(token)
        owner = acct["owner_id"]
        rows = await _db("GET", f"biz_staff?id=eq.{req.staff_id}&owner_id=eq.{owner}&active=eq.true&select=id,name,pin_hash")
        if not rows or not secrets.compare_digest(rows[0]["pin_hash"], pin_hash(owner, req.pin)):
            raise HTTPException(status_code=403, detail="That PIN isn't right.")
        person = rows[0]
        now = datetime.now(timezone.utc)
        open_p = await _db("GET", f"biz_punches?staff_id=eq.{person['id']}&out_at=is.null&select=*&order=in_at.desc&limit=1")
        loc = lambda: (req.lat, req.lng) if req.lat is not None and req.lng is not None and -90 <= req.lat <= 90 and -180 <= req.lng <= 180 else (None, None)
        if req.action == "in" and not open_p:
            lat, lng = loc()
            await _db("POST", "biz_punches", {"owner_id": owner, "staff_id": person["id"], "in_at": now.isoformat(), "in_lat": lat, "in_lng": lng})
            open_p = [{"in_at": now.isoformat()}]
        elif req.action == "out" and open_p:
            lat, lng = loc()
            await _db("PATCH", f"biz_punches?id=eq.{open_p[0]['id']}", {"out_at": now.isoformat(), "out_lat": lat, "out_lng": lng})
            open_p = []
        week = now - timedelta(days=now.weekday())
        week = week.replace(hour=0, minute=0, second=0, microsecond=0)
        mine = await _db("GET", f"biz_punches?staff_id=eq.{person['id']}&in_at=gte.{quote(week.isoformat(), safe='')}&select=in_at,out_at")
        hours = sum(_hours(p) for p in mine)
        if open_p:
            hours += (now - _ts(open_p[0]["in_at"])).total_seconds() / 3600
        shifts = await _db("GET", f"biz_shifts?staff_id=eq.{person['id']}&status=eq.filled&ends_at=gte.{quote(now.isoformat(), safe='')}"
                                  "&select=starts_at,ends_at,note&order=starts_at&limit=10")
        return {"name": person["name"], "clocked_in_at": open_p[0]["in_at"] if open_p else None,
                "hours_this_week": round(hours, 2), "shifts": shifts}

    # ---- the customer's side (public, by the document's secret link)

    async def _doc_by_token(token: str) -> tuple:
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,40}", token or ""):
            raise HTTPException(status_code=404, detail="This link isn't valid.")
        rows = await _db("GET", f"biz_documents?public_token=eq.{token}&select=*")
        if not rows:
            raise HTTPException(status_code=404, detail="This link isn't valid.")
        acct = (await _db("GET", f"biz_accounts?owner_id=eq.{rows[0]['owner_id']}&select=*")) or [{}]
        return rows[0], acct[0]

    @app.get("/api/biz/public/{token}")
    async def biz_public(token: str, request: Request, session: str = ""):
        _limit(request)
        doc, acct = await _doc_by_token(token)
        if session and doc["status"] != "paid" and doc.get("stripe_session") == session and acct.get("stripe_account"):
            try:
                s = await asyncio.to_thread(stripe.checkout.Session.retrieve, session, stripe_account=acct["stripe_account"])
                if s.get("payment_status") == "paid":
                    now = datetime.now(timezone.utc).isoformat()
                    await _db("PATCH", f"biz_documents?id=eq.{doc['id']}", {"status": "paid", "paid_at": now, "paid_how": "card"})
                    doc.update(status="paid", paid_at=now)
                    import business_tools
                    asyncio.create_task(business_tools.auto_review_after_paid(doc))
                    if acct.get("email"):
                        asyncio.create_task(_ctx["send_email"](acct["email"], f"Paid: invoice {doc['number']} ({money(doc['total'])})",
                                                               f"{doc['customer_name']} paid invoice {doc['number']} for {money(doc['total'])} by card.\n\n{APP_URL}"))
            except stripe.error.StripeError as e:
                logger.error("Business payment check failed: %s", type(e).__name__)
        return public_view(doc, acct)

    @app.post("/api/biz/public/{token}/accept")
    async def biz_accept(token: str, request: Request):
        _limit(request)
        doc, acct = await _doc_by_token(token)
        if doc["kind"] != "quote" or doc["status"] in ("accepted", "void"):
            raise HTTPException(status_code=400, detail="This quote can't be accepted.")
        now = datetime.now(timezone.utc).isoformat()
        await _db("PATCH", f"biz_documents?id=eq.{doc['id']}", {"status": "accepted", "accepted_at": now})
        if acct.get("email"):
            asyncio.create_task(_ctx["send_email"](acct["email"], f"Accepted: quote {doc['number']} ({money(doc['total'])})",
                                                   f"{doc['customer_name']} accepted quote {doc['number']} for {money(doc['total'])}.\n\n"
                                                   f"Turn it into an invoice in your business app: {APP_URL}"))
        return {"ok": True}

    @app.post("/api/biz/public/{token}/pay")
    async def biz_pay(token: str, request: Request):
        _limit(request)
        doc, acct = await _doc_by_token(token)
        if doc["kind"] != "invoice" or doc["status"] in ("paid", "void"):
            raise HTTPException(status_code=400, detail="This invoice can't be paid online.")
        if not (acct.get("stripe_account") and acct.get("charges_enabled")):
            raise HTTPException(status_code=400, detail="This business doesn't take card payments online yet.")
        params = {
            "mode": "payment",
            "line_items": [{"price_data": {"currency": "usd", "unit_amount": doc["total"],
                                           "product_data": {"name": f"Invoice {doc['number']} from {acct.get('business_name') or 'your provider'}"}},
                            "quantity": 1}],
            "customer_email": doc.get("customer_email") or None,
            "success_url": f"{APP_URL}/doc.html?t={token}&session={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{APP_URL}/doc.html?t={token}",
            "metadata": {"biz_document": doc["id"]},
        }
        if FEE_PERCENT > 0:
            params["payment_intent_data"] = {"application_fee_amount": int(doc["total"] * FEE_PERCENT / 100)}
        try:
            s = await asyncio.to_thread(lambda: stripe.checkout.Session.create(stripe_account=acct["stripe_account"], **params))
        except stripe.error.StripeError as e:
            logger.error("Business checkout failed: %s", getattr(e, "user_message", None) or type(e).__name__)
            raise HTTPException(status_code=502, detail="Card payment couldn't start. Please try again.")
        await _db("PATCH", f"biz_documents?id=eq.{doc['id']}", {"stripe_session": s["id"]})
        return {"url": s["url"]}
