"""CashCow Business tools: review booster, daily checklists, social post maker and receipt scanner.

Same server, tables and sign-in as business.py (routes under /api/biz/). Photos (checklist proof and
receipts) go in the private Supabase storage bucket "business" and are shown with short-lived links.
AI: Claude (BUSINESS_ANTHROPIC_API_KEY, else SIFTFLOW_ANTHROPIC_API_KEY, else ANTHROPIC_API_KEY).
"""

import asyncio
import base64
import json
import os
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import httpx
from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

import business as B

ANTHROPIC_API_KEY = (os.environ.get("BUSINESS_ANTHROPIC_API_KEY") or os.environ.get("SIFTFLOW_ANTHROPIC_API_KEY")
                     or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
FAST_MODEL = (os.environ.get("BUSINESS_CLAUDE_FAST") or "claude-haiku-5-5").strip()
VISION_MODEL = (os.environ.get("BUSINESS_CLAUDE_VISION") or "claude-sonnet-5-5").strip()
BUCKET = "business"
MAX_PHOTO = 6_000_000            # bytes of base64 text

# What the free trial allows before All Access Business.
TRIAL = {"reviews": 5, "checklists": 1, "posts": 1, "receipts": 10}
RECEIPT_CATEGORIES = ["Supplies", "Fuel", "Tools and equipment", "Meals", "Vehicle", "Rent and utilities", "Advertising",
                      "Software and phone", "Insurance", "Fees", "Travel", "Other"]


# ---------------------------------------------------------------- helpers

async def _plan_ok(user: dict, what: str, count_path: str) -> None:
    plan = await B.plan_of(user)
    if plan["business"]:
        return
    worker = {"reviews": "reviews", "posts": "social", "receipts": "bookkeeper"}.get(what)
    if worker:
        import business_staff
        if await business_staff.may_use(user, worker):        # paid for this AI worker on its own
            return
    used = len(await B._db("GET", count_path))
    if used >= TRIAL[what]:
        raise HTTPException(status_code=402, detail="That's the end of the free trial for this tool. Upgrade to All Access Business to keep going.")


async def upload_photo(owner_id: str, data_url: str, folder: str) -> str:
    m = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)", data_url or "")
    if not m or len(data_url) > MAX_PHOTO:
        raise HTTPException(status_code=400, detail="That photo didn't come through. Try a smaller one.")
    raw = base64.b64decode(m.group(2))
    path = f"{owner_id}/{folder}/{uuid.uuid4().hex}.{m.group(1).replace('jpeg', 'jpg')}"
    headers = dict(B._ctx["headers"]())
    headers["Content-Type"] = f"image/{m.group(1)}"
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(f"{B._ctx['url']}/storage/v1/object/{BUCKET}/{path}", content=raw, headers=headers)
    if r.status_code >= 300:
        B._log().error("Business photo upload failed (%s): %s", r.status_code, r.text[:200])
        raise HTTPException(status_code=502, detail="The photo couldn't be saved. Try again.")
    return path


async def signed_urls(paths: list) -> dict:
    paths = [p for p in paths if p]
    if not paths:
        return {}
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(f"{B._ctx['url']}/storage/v1/object/sign/{BUCKET}", json={"expiresIn": 3600, "paths": paths},
                              headers=B._ctx["headers"]())
    if r.status_code >= 300:
        B._log().error("Business photo links failed (%s): %s", r.status_code, r.text[:200])
        return {}
    out = {}
    for item in r.json():
        if item.get("signedURL"):
            out[item["path"]] = f"{B._ctx['url']}/storage/v1{item['signedURL']}"
    return out


async def claude(model: str, system: str, content, max_tokens: int = 2000) -> str:
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=503, detail="The AI isn't set up yet.")
    async with httpx.AsyncClient(timeout=90) as client:
        r = await client.post("https://api.anthropic.com/v1/messages", json={
            "model": model, "max_tokens": max_tokens, "system": system, "messages": [{"role": "user", "content": content}],
        }, headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    if r.status_code != 200:
        B._log().error("Business Claude refused (%s): %s", r.status_code, r.text[:300])
        raise HTTPException(status_code=502, detail="The AI couldn't finish that. Try again.")
    return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip()


def _json_from(text: str):
    m = re.search(r"[\[{].*[\]}]", text, re.S)
    try:
        return json.loads(m.group(0)) if m else None
    except ValueError:
        return None


# ---------------------------------------------------------------- review booster

async def send_review_request(owner_id: str, name: str, email: str, customer_id: str = None) -> dict:
    acct = (await B._db("GET", f"biz_accounts?owner_id=eq.{owner_id}&select=*")) or [{}]
    acct = acct[0]
    if not any(acct.get(k) for k in ("google_review_url", "trustpilot_review_url", "yelp_review_url", "facebook_review_url")):
        raise HTTPException(status_code=400, detail="Add at least one review link in My business first.")
    token = secrets.token_urlsafe(18)
    row = {"owner_id": owner_id, "customer_id": customer_id, "name": name, "email": email.lower(), "token": token}
    rows = await B._db("POST", "biz_reviews", row, prefer="return=representation")
    who = acct.get("business_name") or "us"
    await B._ctx["send_email"](email, f"How did we do? - {who}",
                               f"Hi {name or 'there'},\n\nThank you for choosing {who}! Would you take 10 seconds to tell us how we did?\n\n"
                               f"{B.APP_URL}/review.html?t={token}\n\nThank you,\n{who}")
    return rows[0]


async def auto_review_after_paid(doc: dict) -> None:
    """Called when an invoice is paid: sends a review request if the owner turned that on."""
    try:
        acct = (await B._db("GET", f"biz_accounts?owner_id=eq.{doc['owner_id']}&select=auto_review"))
        if acct and acct[0].get("auto_review") and doc.get("customer_email"):
            await send_review_request(doc["owner_id"], doc.get("customer_name") or "", doc["customer_email"], doc.get("customer_id"))
    except Exception as e:
        B._log().info("Auto review request not sent: %s", getattr(e, "detail", type(e).__name__))


class ReviewAsk(BaseModel):
    name: str = Field(default="", max_length=120)
    email: str = Field(..., min_length=5, max_length=120)
    customer_id: str = Field(default="", max_length=36)


class ReviewLinks(BaseModel):
    google_review_url: str = Field(default="", max_length=500)
    yelp_review_url: str = Field(default="", max_length=500)
    facebook_review_url: str = Field(default="", max_length=500)
    trustpilot_review_url: str = Field(default="", max_length=500)
    auto_review: bool = False


class Rating(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    feedback: str = Field(default="", max_length=2000)


# ---------------------------------------------------------------- checklists

class ChecklistRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    items: list[str] = Field(..., min_length=1, max_length=40)
    photo_items: list[int] = Field(default_factory=list, max_length=40)
    active: bool = True


class TickRequest(BaseModel):
    staff_id: str = Field(..., min_length=36, max_length=36)
    pin: str = Field(..., pattern=r"^\d{4,6}$")
    checklist_id: str = Field(..., min_length=36, max_length=36)
    item: int = Field(..., ge=0, le=39)
    done: bool = True
    photo: str = Field(default="", max_length=MAX_PHOTO)


async def run_for(owner_id: str, checklist_id: str, day: str) -> dict:
    rows = await B._db("GET", f"biz_checklist_runs?checklist_id=eq.{checklist_id}&run_date=eq.{day}&select=*")
    if rows:
        return rows[0]
    rows = await B._db("POST", "biz_checklist_runs?on_conflict=checklist_id,run_date",
                       {"owner_id": owner_id, "checklist_id": checklist_id, "run_date": day, "done": {}},
                       prefer="return=representation,resolution=merge-duplicates")
    return rows[0]


# ---------------------------------------------------------------- posts and receipts

class PostRequest(BaseModel):
    topic: str = Field(..., min_length=3, max_length=600)
    platforms: list[str] = Field(default_factory=lambda: ["Facebook", "Instagram"], max_length=5)
    tone: str = Field(default="friendly", max_length=40)
    days: int = Field(default=7, ge=1, le=7)


class ReceiptRequest(BaseModel):
    photo: str = Field(..., min_length=100, max_length=MAX_PHOTO)


class ReceiptFix(BaseModel):
    vendor: str = Field(default="", max_length=120)
    receipt_date: str = Field(default="", max_length=10)
    total: int = Field(default=0, ge=0, le=100_000_000)
    tax: int = Field(default=0, ge=0, le=100_000_000)
    category: str = Field(default="Other", max_length=40)
    note: str = Field(default="", max_length=300)


def register(app, *, logger):
    logger.info("Business tools config: claude=%s", bool(ANTHROPIC_API_KEY))

    # ---- review booster

    @app.post("/api/biz/review-links")
    async def biz_review_links(req: ReviewLinks, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        await B.account_for(user)
        vals = {}
        for k in ("google_review_url", "trustpilot_review_url", "yelp_review_url", "facebook_review_url"):
            v = getattr(req, k).strip()
            if v and not v.startswith("https://"):
                raise HTTPException(status_code=400, detail="Review links must start with https://")
            vals[k] = v
        vals["auto_review"] = req.auto_review
        await B._db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", vals)
        return {"ok": True}

    @app.post("/api/biz/reviews")
    async def biz_ask_review(req: ReviewAsk, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if "@" not in req.email:
            raise HTTPException(status_code=400, detail="Add the customer's email.")
        month = date.today().replace(day=1).isoformat()
        await _plan_ok(user, "reviews", f"biz_reviews?owner_id=eq.{user['id']}&sent_at=gte.{month}&select=id")
        r = await send_review_request(user["id"], req.name.strip(), req.email.strip(), req.customer_id if B._uuid_ok(req.customer_id) else None)
        return {"id": r["id"]}

    @app.get("/api/biz/reviews")
    async def biz_reviews(authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        rows = await B._db("GET", f"biz_reviews?owner_id=eq.{user['id']}&select=id,name,email,rating,feedback,sent_at,rated_at,clicked&order=sent_at.desc&limit=200")
        rated = [r["rating"] for r in rows if r.get("rating")]
        return {"reviews": rows, "sent": len(rows), "answered": len(rated),
                "average": round(sum(rated) / len(rated), 1) if rated else None, "clicked": sum(1 for r in rows if r.get("clicked"))}

    async def _review_by_token(token: str) -> tuple:
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,40}", token or ""):
            raise HTTPException(status_code=404, detail="This link isn't valid.")
        rows = await B._db("GET", f"biz_reviews?token=eq.{token}&select=*")
        if not rows:
            raise HTTPException(status_code=404, detail="This link isn't valid.")
        acct = (await B._db("GET", f"biz_accounts?owner_id=eq.{rows[0]['owner_id']}&select=*")) or [{}]
        return rows[0], acct[0]

    def _links(acct: dict) -> list:
        return [{"name": n, "url": acct[k]} for n, k in (("Google", "google_review_url"), ("Trustpilot", "trustpilot_review_url"), ("Yelp", "yelp_review_url"),
                                                        ("Facebook", "facebook_review_url")) if acct.get(k)]

    @app.get("/api/biz/review/{token}")
    async def biz_review_page(token: str, request: Request):
        B._limit(request)
        rev, acct = await _review_by_token(token)
        return {"business": acct.get("business_name") or "us", "logo_url": acct.get("logo_url") or "", "name": rev.get("name") or "",
                "rating": rev.get("rating"), "links": _links(acct) if (rev.get("rating") or 0) >= 4 else []}

    @app.post("/api/biz/review/{token}")
    async def biz_review_rate(token: str, req: Rating, request: Request):
        B._limit(request, 10)
        rev, acct = await _review_by_token(token)
        await B._db("PATCH", f"biz_reviews?id=eq.{rev['id']}", {"rating": req.rating, "feedback": req.feedback.strip(),
                                                                 "rated_at": datetime.now(timezone.utc).isoformat()})
        if req.rating <= 3 and acct.get("email"):
            asyncio.create_task(B._ctx["send_email"](acct["email"], f"Private feedback: {req.rating} of 5 stars from {rev.get('name') or 'a customer'}",
                                                     f"{rev.get('name') or 'A customer'} ({rev.get('email')}) rated you {req.rating} of 5 and wrote:\n\n"
                                                     f"{req.feedback.strip() or '(no comment)'}\n\nA quick call can often turn this around."))
        return {"links": _links(acct) if req.rating >= 4 else []}

    @app.post("/api/biz/review/{token}/clicked")
    async def biz_review_clicked(token: str, request: Request):
        B._limit(request, 10)
        rev, _ = await _review_by_token(token)
        await B._db("PATCH", f"biz_reviews?id=eq.{rev['id']}", {"clicked": True})
        return {"ok": True}

    # ---- daily checklists

    @app.get("/api/biz/checklists")
    async def biz_checklists(authorization: str = Header(default=""), day: str = ""):
        user = await B.current_user(authorization)
        day = day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or "") else date.today().isoformat()
        lists = await B._db("GET", f"biz_checklists?owner_id=eq.{user['id']}&select=*&order=created_at")
        runs = {r["checklist_id"]: r for r in await B._db("GET", f"biz_checklist_runs?owner_id=eq.{user['id']}&run_date=eq.{day}&select=*")}
        staff = {s["id"]: s["name"] for s in await B._db("GET", f"biz_staff?owner_id=eq.{user['id']}&select=id,name")}
        photos = await signed_urls([v.get("photo") for r in runs.values() for v in (r.get("done") or {}).values()])
        for c in lists:
            done = (runs.get(c["id"]) or {}).get("done") or {}
            c["today"] = {k: {"by": staff.get(v.get("by"), "?"), "at": v.get("at"), "photo": photos.get(v.get("photo"))} for k, v in done.items()}
        return {"day": day, "checklists": lists}

    @app.post("/api/biz/checklists")
    async def biz_add_checklist(req: ChecklistRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        await _plan_ok(user, "checklists", f"biz_checklists?owner_id=eq.{user['id']}&select=id")
        items = [i.strip()[:200] for i in req.items if i.strip()]
        if not items:
            raise HTTPException(status_code=400, detail="Add at least one item.")
        rows = await B._db("POST", "biz_checklists", {"owner_id": user["id"], "name": req.name.strip(), "items": items,
                                                      "photo_items": [i for i in req.photo_items if 0 <= i < len(items)]},
                           prefer="return=representation")
        return {"checklist": rows[0]}

    @app.post("/api/biz/checklists/{cid}")
    async def biz_update_checklist(cid: str, req: ChecklistRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(cid):
            raise HTTPException(status_code=404, detail="Not found.")
        items = [i.strip()[:200] for i in req.items if i.strip()]
        await B._db("PATCH", f"biz_checklists?id=eq.{cid}&owner_id=eq.{user['id']}",
                    {"name": req.name.strip(), "items": items, "active": req.active, "photo_items": [i for i in req.photo_items if 0 <= i < len(items)]})
        return {"ok": True}

    @app.post("/api/biz/clock/{token}/checklists")
    async def biz_clock_checklists(token: str, req: TickRequest, request: Request):
        """Staff tick checklist items from the time clock page (with their PIN). item=-1 isn't allowed; use done=false to untick."""
        B._limit(request, 30)
        rows = await B._db("GET", f"biz_accounts?clock_token=eq.{token}&select=owner_id") if re.fullmatch(r"[0-9a-f]{32}", token or "") else []
        if not rows:
            raise HTTPException(status_code=404, detail="This clock link isn't valid.")
        owner = rows[0]["owner_id"]
        staff = await B._db("GET", f"biz_staff?id=eq.{req.staff_id}&owner_id=eq.{owner}&active=eq.true&select=id,pin_hash")
        if not staff or not secrets.compare_digest(staff[0]["pin_hash"], B.pin_hash(owner, req.pin)):
            raise HTTPException(status_code=403, detail="That PIN isn't right.")
        lists = await B._db("GET", f"biz_checklists?id=eq.{req.checklist_id}&owner_id=eq.{owner}&active=eq.true&select=*")
        if not lists or req.item >= len(lists[0]["items"]):
            raise HTTPException(status_code=404, detail="That checklist isn't there anymore.")
        cl = lists[0]
        run = await run_for(owner, cl["id"], date.today().isoformat())
        done = run.get("done") or {}
        key = str(req.item)
        if req.done:
            entry = {"by": req.staff_id, "at": datetime.now(timezone.utc).isoformat()}
            if req.item in (cl.get("photo_items") or []):
                if not req.photo:
                    raise HTTPException(status_code=400, detail="This item needs a photo.")
                entry["photo"] = await upload_photo(owner, req.photo, "checklists")
            done[key] = entry
        else:
            done.pop(key, None)
        values = {"done": done, "completed_at": datetime.now(timezone.utc).isoformat() if len(done) >= len(cl["items"]) else None}
        await B._db("PATCH", f"biz_checklist_runs?id=eq.{run['id']}", values)
        return {"done": sorted(int(k) for k in done)}

    @app.post("/api/biz/clock/{token}/my-checklists")
    async def biz_clock_my_checklists(token: str, req: B.ClockRequest, request: Request):
        B._limit(request, 20)
        rows = await B._db("GET", f"biz_accounts?clock_token=eq.{token}&select=owner_id") if re.fullmatch(r"[0-9a-f]{32}", token or "") else []
        if not rows:
            raise HTTPException(status_code=404, detail="This clock link isn't valid.")
        owner = rows[0]["owner_id"]
        staff = await B._db("GET", f"biz_staff?id=eq.{req.staff_id}&owner_id=eq.{owner}&active=eq.true&select=id,pin_hash")
        if not staff or not secrets.compare_digest(staff[0]["pin_hash"], B.pin_hash(owner, req.pin)):
            raise HTTPException(status_code=403, detail="That PIN isn't right.")
        lists = await B._db("GET", f"biz_checklists?owner_id=eq.{owner}&active=eq.true&select=id,name,items,photo_items&order=created_at")
        runs = {r["checklist_id"]: r for r in await B._db("GET", f"biz_checklist_runs?owner_id=eq.{owner}&run_date=eq.{date.today().isoformat()}&select=checklist_id,done")}
        for c in lists:
            c["done"] = sorted(int(k) for k in ((runs.get(c["id"]) or {}).get("done") or {}))
        return {"checklists": lists}

    # ---- social post maker

    @app.post("/api/biz/posts")
    async def biz_make_posts(req: PostRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        month = date.today().replace(day=1).isoformat()
        await _plan_ok(user, "posts", f"biz_posts?owner_id=eq.{user['id']}&created_at=gte.{month}&select=id")
        acct = await B.account_for(user)
        platforms = [p for p in req.platforms if p in ("Facebook", "Instagram", "TikTok", "LinkedIn", "X", "Nextdoor", "Google Business")] or ["Facebook"]
        system = ("You write social media posts for small local businesses. Plain, warm, specific; no hype words like 'game-changer'. "
                  "Never invent prices, discounts, awards or facts that weren't given. Answer with ONLY JSON: "
                  '{"posts":[{"day":"Monday","platform":"...","caption":"...","hashtags":["..."],"image_idea":"..."}]}')
        prompt = (f"Business: {acct.get('business_name') or 'a local business'}"
                  + (f", {acct.get('address')}" if acct.get("address") else "")
                  + f"\nWhat to post about this week: {req.topic}\nTone: {req.tone}\nPlatforms: {', '.join(platforms)}\n"
                  f"Write {req.days} posts, one per day starting Monday, rotating the platforms. Captions under 600 characters "
                  "(Instagram/TikTok short with a hook first line). 3 to 6 hashtags each. End most posts with a simple call to action.")
        text = await claude(FAST_MODEL, system, prompt, 3000)
        data = _json_from(text) or {}
        posts = [p for p in (data.get("posts") if isinstance(data, dict) else data) or [] if isinstance(p, dict) and p.get("caption")]
        if not posts:
            raise HTTPException(status_code=502, detail="The AI didn't write the posts. Try again.")
        rows = await B._db("POST", "biz_posts", {"owner_id": user["id"], "topic": req.topic.strip(), "posts": posts}, prefer="return=representation")
        return {"id": rows[0]["id"], "posts": posts}

    @app.get("/api/biz/posts")
    async def biz_posts(authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        return {"batches": await B._db("GET", f"biz_posts?owner_id=eq.{user['id']}&select=*&order=created_at.desc&limit=20")}

    # ---- receipt scanner

    @app.post("/api/biz/receipts")
    async def biz_scan_receipt(req: ReceiptRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        month = date.today().replace(day=1).isoformat()
        await _plan_ok(user, "receipts", f"biz_receipts?owner_id=eq.{user['id']}&created_at=gte.{month}&select=id")
        m = re.fullmatch(r"data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=]+)", req.photo)
        if not m:
            raise HTTPException(status_code=400, detail="That photo didn't come through. Try again.")
        path = await upload_photo(user["id"], req.photo, "receipts")
        system = ("You read receipts. Answer with ONLY JSON: "
                  '{"vendor":"store name","date":"YYYY-MM-DD or empty","total":"12.34","tax":"0.98","category":"one of: '
                  + ", ".join(RECEIPT_CATEGORIES) + '","note":"what was bought, a few words"}. If it is not a receipt, answer {"vendor":""}.')
        found = {}
        try:
            text = await claude(VISION_MODEL, system, [
                {"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}},
                {"type": "text", "text": "Read this receipt."}], 400)
            found = _json_from(text) or {}
        except HTTPException:
            found = {}

        def cents(v):
            try:
                return max(0, int(round(float(str(v).replace("$", "").replace(",", "")) * 100)))
            except (ValueError, TypeError):
                return 0
        d = str(found.get("date") or "")
        row = {"owner_id": user["id"], "photo": path, "vendor": str(found.get("vendor") or "")[:120],
               "receipt_date": d if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) else date.today().isoformat(),
               "total": cents(found.get("total")), "tax": cents(found.get("tax")),
               "category": found.get("category") if found.get("category") in RECEIPT_CATEGORIES else "Other",
               "note": str(found.get("note") or "")[:300], "read_ok": bool(found.get("vendor"))}
        rows = await B._db("POST", "biz_receipts", row, prefer="return=representation")
        return {"receipt": rows[0]}

    @app.get("/api/biz/receipts")
    async def biz_receipts(authorization: str = Header(default=""), month: str = ""):
        user = await B.current_user(authorization)
        if not re.fullmatch(r"\d{4}-\d{2}", month or ""):
            month = date.today().strftime("%Y-%m")
        y, mo = (int(x) for x in month.split("-"))
        first = date(y, mo, 1)
        nxt = date(y + (mo == 12), 1 if mo == 12 else mo + 1, 1)
        rows = await B._db("GET", f"biz_receipts?owner_id=eq.{user['id']}&receipt_date=gte.{first.isoformat()}"
                                  f"&receipt_date=lt.{nxt.isoformat()}&select=*&order=receipt_date.desc")
        links = await signed_urls([r["photo"] for r in rows])
        totals = {}
        for r in rows:
            r["photo_url"] = links.get(r["photo"])
            totals[r["category"]] = totals.get(r["category"], 0) + r["total"]
        return {"month": month, "receipts": rows, "by_category": totals, "total": sum(totals.values()),
                "tax": sum(r["tax"] for r in rows), "categories": RECEIPT_CATEGORIES}

    @app.post("/api/biz/receipts/{rid}")
    async def biz_fix_receipt(rid: str, req: ReceiptFix, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(rid):
            raise HTTPException(status_code=404, detail="Not found.")
        vals = req.model_dump()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", vals["receipt_date"]):
            vals.pop("receipt_date")
        if vals["category"] not in RECEIPT_CATEGORIES:
            vals["category"] = "Other"
        await B._db("PATCH", f"biz_receipts?id=eq.{rid}&owner_id=eq.{user['id']}", vals)
        return {"ok": True}

    @app.post("/api/biz/receipts/{rid}/delete")
    async def biz_delete_receipt(rid: str, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(rid):
            raise HTTPException(status_code=404, detail="Not found.")
        await B._db("DELETE", f"biz_receipts?id=eq.{rid}&owner_id=eq.{user['id']}")
        return {"ok": True}
