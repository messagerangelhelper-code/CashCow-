"""CashCow AI Staff: one dashboard where a business "hires" AI workers for office jobs.

Same server, sign-in and biz_ tables as business.py (routes under /api/biz/ai-staff).
Each worker is a job the CashCow apps already do, shown with its real activity:
  receptionist  AnswerPro answers calls and website chat and books appointments (ap_ tables)
  inbox         LeadReplyRadar puts real customers at the top of the inbox (lrr_mail_accounts)
  billing       sends invoices and chases late payments (biz_documents; reminder loop in business.py)
  reviews       asks paid customers for reviews (biz_reviews; biz_accounts.auto_review)
  social        writes a week of posts (biz_posts)
  bookkeeper    reads receipt photos and sorts them for taxes (biz_receipts)
  manager       emails the owner a morning report of what every worker did (biz_ai_report_log)
Hired/paused state lives in biz_ai_staff (billing, manager, social); reviews uses auto_review.
"""

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

import business as B

ANSWERPRO_URL = "https://answerpro.onrender.com"
LRR_URL = "https://leadreplyradar.onrender.com"
REPORT_HOUR = 7            # local time, in the business's own time zone

WORKERS = [
    {"id": "receptionist", "emoji": "📞", "title": "Receptionist", "app": "AnswerPro",
     "job": "Answers your calls and website chat in 6 languages, books appointments and texts you urgent calls."},
    {"id": "inbox", "emoji": "📥", "title": "Inbox assistant", "app": "LeadReplyRadar",
     "job": "Reads your email and puts real customers at the top, so no lead waits."},
    {"id": "billing", "emoji": "🧾", "title": "Billing clerk", "app": "Quotes & invoices",
     "job": "Sends your invoices and politely chases late payments for you (up to 3 reminders)."},
    {"id": "reviews", "emoji": "⭐", "title": "Review manager", "app": "Reviews",
     "job": "Asks every paid customer for a review. Happy ones go to Google; unhappy ones tell you privately."},
    {"id": "social", "emoji": "📣", "title": "Social media writer", "app": "Posts",
     "job": "Writes a week of posts for Facebook, Instagram and more from one sentence about your week."},
    {"id": "bookkeeper", "emoji": "🧮", "title": "Bookkeeper", "app": "Receipts",
     "job": "Reads your receipt photos, sorts them by category and keeps them ready for tax time."},
    {"id": "manager", "emoji": "📋", "title": "Office manager", "app": "Morning report",
     "job": "Emails you every morning at 7 with what your AI staff did yesterday and what needs you."},
]
TOGGLES = {"billing": True, "manager": False, "social": True}      # default when never set


class StaffAction(BaseModel):
    action: str = Field(..., pattern="^(hire|pause)$")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _p(n: int, word: str, many: str = "") -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def _n(rows) -> int:
    return len(rows) if isinstance(rows, list) else 0


async def _states(owner_id: str) -> dict:
    rows = await B._db("GET", f"biz_ai_staff?owner_id=eq.{owner_id}&select=worker,status")
    got = {r["worker"]: r["status"] for r in rows}
    return {w: got.get(w, "on" if on else "off") for w, on in TOGGLES.items()}


async def activity(owner_id: str, acct: dict, since: datetime) -> dict:
    """What each worker did since `since`, from the apps' own tables. Each value: {ready, lines, needs}."""
    s = _iso(since)
    out = {}

    # receptionist: AnswerPro
    biz = await B._db("GET", f"ap_businesses?owner_id=eq.{owner_id}&select=id,name,phone_number")
    if biz:
        ids = ",".join(b["id"] for b in biz)
        convs = await B._db("GET", f"ap_conversations?business_id=in.({ids})&created_at=gte.{s}&select=urgent&limit=1000")
        appts = await B._db("GET", f"ap_appointments?business_id=in.({ids})&created_at=gte.{s}&select=id&limit=1000")
        urgent = sum(1 for c in convs if c.get("urgent"))
        out["receptionist"] = {"ready": True, "lines": [_p(_n(convs), "call or chat", "calls and chats") + " answered", _p(_n(appts), "appointment") + " booked"]
                               + ([f"{urgent} marked urgent"] if urgent else []), "needs": []}
    else:
        out["receptionist"] = {"ready": False, "lines": [], "needs": ["Set up AnswerPro (about 5 minutes)."]}

    # inbox: LeadReplyRadar
    box = await B._db("GET", f"lrr_mail_accounts?user_id=eq.{owner_id}&select=email")
    out["inbox"] = ({"ready": True, "lines": [f"Watching {box[0]['email']}"], "needs": []} if box
                    else {"ready": False, "lines": [], "needs": ["Connect your business email in LeadReplyRadar."]})

    # billing: invoices
    sent = await B._db("GET", f"biz_documents?owner_id=eq.{owner_id}&kind=eq.invoice&sent_at=gte.{s}&select=id&limit=1000")
    chased = await B._db("GET", f"biz_documents?owner_id=eq.{owner_id}&last_reminder_at=gte.{s}&select=id&limit=1000")
    paid = await B._db("GET", f"biz_documents?owner_id=eq.{owner_id}&kind=eq.invoice&paid_at=gte.{s}&select=total&limit=1000")
    today = datetime.now(timezone.utc).date().isoformat()
    late = await B._db("GET", f"biz_documents?owner_id=eq.{owner_id}&kind=eq.invoice&status=eq.sent&due_date=lt.{today}"
                              f"&select=total&limit=1000")
    lines = [_p(_n(sent), "invoice") + " sent", _p(_n(chased), "payment reminder") + " sent",
             _p(_n(paid), "invoice") + f" paid ({B.money(sum(int(p.get('total') or 0) for p in paid))})"]
    needs = ([_p(_n(late), "invoice is", "invoices are") + f" past due ({B.money(sum(int(p.get('total') or 0) for p in late))})."] if late else [])
    if not acct.get("stripe_account"):
        needs.append("Connect payouts so customers can pay invoices by card.")
    out["billing"] = {"ready": True, "lines": lines, "needs": needs}

    # reviews
    asked = await B._db("GET", f"biz_reviews?owner_id=eq.{owner_id}&sent_at=gte.{s}&select=id&limit=1000")
    rated = await B._db("GET", f"biz_reviews?owner_id=eq.{owner_id}&rated_at=gte.{s}&select=rating,feedback&limit=1000")
    stars = [int(r["rating"]) for r in rated if r.get("rating")]
    unhappy = sum(1 for x in stars if x <= 3)
    lines = [_p(_n(asked), "review request") + " sent", _p(len(stars), "rating") + " received"
             + (f", average {sum(stars) / len(stars):.1f} ★" if stars else "")]
    needs = [f"{unhappy} unhappy customer{'s' if unhappy != 1 else ''} left private feedback. Reach out today."] if unhappy else []
    ready = bool(acct.get("google_review_url") or acct.get("yelp_review_url") or acct.get("facebook_review_url"))
    if not ready:
        needs.append("Add your Google review link in My business.")
    out["reviews"] = {"ready": ready, "lines": lines, "needs": needs}

    # social
    posts = await B._db("GET", f"biz_posts?owner_id=eq.{owner_id}&created_at=gte.{s}&select=id&limit=1000")
    out["social"] = {"ready": True, "lines": [_p(_n(posts), "batch of posts", "batches of posts") + " written"], "needs": []}

    # bookkeeper
    rc = await B._db("GET", f"biz_receipts?owner_id=eq.{owner_id}&created_at=gte.{s}&select=total&limit=1000")
    out["bookkeeper"] = {"ready": True, "lines": [_p(_n(rc), "receipt") + f" read ({B.money(sum(int(r.get('total') or 0) for r in rc))})"],
                         "needs": []}

    out["manager"] = {"ready": bool(acct.get("email")), "lines": [], "needs": []}
    return out


def _tz(acct: dict):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(acct.get("timezone") or "America/Chicago")
    except Exception:
        return ZoneInfo("America/Chicago")


def report_text(acct: dict, act: dict, states: dict) -> str:
    who = acct.get("business_name") or "your business"
    L = [f"Good morning! Here's what your AI staff did for {who} in the last 24 hours.", ""]
    needs = []
    for w in WORKERS:
        if w["id"] == "manager":
            continue
        a = act.get(w["id"]) or {}
        if w["id"] in states and states[w["id"]] == "paused":
            L.append(f"{w['emoji']} {w['title']}: paused")
        elif a.get("ready"):
            L.append(f"{w['emoji']} {w['title']}: " + "; ".join(a.get("lines") or []))
            needs += a.get("needs") or []
    if needs:
        L += ["", "NEEDS YOU TODAY"] + [f"- {n}" for n in needs]
    L += ["", f"Open your AI Staff: {B.APP_URL}/#staff-ai", "", "Your CashCow AI Staff",
          "(To stop these emails, pause the Office manager in the app.)"]
    return "\n".join(L)


async def report_loop():
    """Every 10 minutes: send the morning report to businesses with the Office manager on, once a day after 7 AM local."""
    while True:
        await asyncio.sleep(600)
        try:
            rows = await B._db("GET", "biz_ai_staff?worker=eq.manager&status=eq.on&select=owner_id&limit=500")
            for r in rows:
                owner = r["owner_id"]
                acct = ((await B._db("GET", f"biz_accounts?owner_id=eq.{owner}&select=*")) or [{}])[0]
                if not acct.get("email"):
                    continue
                now = datetime.now(_tz(acct))
                if now.hour < REPORT_HOUR:
                    continue
                claim = await B._db("POST", "biz_ai_report_log?on_conflict=owner_id,day",
                                    {"owner_id": owner, "day": now.date().isoformat()},
                                    prefer="return=representation,resolution=ignore-duplicates")
                if not claim:
                    continue
                try:
                    act = await activity(owner, acct, datetime.now(timezone.utc) - timedelta(hours=24))
                    states = await _states(owner)
                    await B._ctx["send_email"](acct["email"], f"☀️ Your AI staff report for {now.strftime('%A, %B %-d')}",
                                               report_text(acct, act, states))
                except Exception as e:
                    B._log().error("AI staff report failed: %s", type(e).__name__)
                    await B._db("DELETE", f"biz_ai_report_log?owner_id=eq.{owner}&day=eq.{now.date().isoformat()}")
        except Exception as e:
            B._log().error("AI staff report loop: %s", type(e).__name__)


async def billing_paused_owners() -> set:
    rows = await B._db("GET", "biz_ai_staff?worker=eq.billing&status=eq.paused&select=owner_id&limit=5000")
    return {r["owner_id"] for r in rows}


def register(app, *, logger):
    on_event = getattr(app, "on_event", None)
    if on_event:
        @on_event("startup")
        async def _staff_start():
            asyncio.create_task(report_loop())

    @app.get("/api/biz/ai-staff")
    async def ai_staff(authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        acct = await B.account_for(user)
        plan = await B.plan_of(user)
        act = await activity(user["id"], acct, datetime.now(timezone.utc) - timedelta(days=7))
        states = await _states(user["id"])
        states["reviews"] = "on" if acct.get("auto_review") else "off"
        workers = []
        for w in WORKERS:
            a = act.get(w["id"]) or {}
            if w["id"] in ("receptionist", "inbox"):
                status = "on" if a.get("ready") else "setup"
                link = ANSWERPRO_URL if w["id"] == "receptionist" else LRR_URL
            else:
                status, link = states.get(w["id"], "on"), ""
            workers.append({**w, "status": status, "ready": bool(a.get("ready")), "link": link,
                            "toggle": w["id"] in ("billing", "reviews", "manager"),
                            "tab": {"billing": "docs", "reviews": "reviews", "social": "posts", "bookkeeper": "receipts"}.get(w["id"], ""),
                            "lines": a.get("lines") or [], "needs": a.get("needs") or []})
        working = sum(1 for w in workers if w["status"] == "on")
        return {"workers": workers, "working": working, "business": plan["business"],
                "report_email": acct.get("email", ""), "needs": [n for w in workers for n in w["needs"]]}

    @app.post("/api/biz/ai-staff/{worker}")
    async def ai_staff_set(worker: str, req: StaffAction, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        acct = await B.account_for(user)
        status = "on" if req.action == "hire" else "paused"
        if worker == "reviews":
            if status == "on" and not (acct.get("google_review_url") or acct.get("yelp_review_url") or acct.get("facebook_review_url")):
                raise HTTPException(status_code=400, detail="Add your Google review link in My business first, so happy customers know where to go.")
            await B._db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", {"auto_review": status == "on"})
        elif worker in TOGGLES:
            if worker == "manager" and status == "on" and not acct.get("email"):
                raise HTTPException(status_code=400, detail="Your account needs an email address for the morning report.")
            await B._db("POST", "biz_ai_staff?on_conflict=owner_id,worker",
                        {"owner_id": user["id"], "worker": worker, "status": status,
                         "updated_at": datetime.now(timezone.utc).isoformat()},
                        prefer="resolution=merge-duplicates")
        else:
            raise HTTPException(status_code=400, detail="That worker is managed in its own app.")
        return {"ok": True, "status": status}

    @app.post("/api/biz/ai-staff-report/test")
    async def ai_staff_report_test(request: Request, authorization: str = Header(default="")):
        """Sends the morning report to the owner right now, so they can see what it looks like."""
        B._limit(request, 3)
        user = await B.current_user(authorization)
        acct = await B.account_for(user)
        if not acct.get("email"):
            raise HTTPException(status_code=400, detail="Your account needs an email address.")
        act = await activity(user["id"], acct, datetime.now(timezone.utc) - timedelta(hours=24))
        await B._ctx["send_email"](acct["email"], "☀️ Your AI staff report (sample)", report_text(acct, act, await _states(user["id"])))
        return {"ok": True, "to": acct["email"]}

    logger.info("AI Staff ready: %d workers", len(WORKERS))
