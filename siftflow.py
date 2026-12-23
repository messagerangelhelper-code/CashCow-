"""SiftFlow: sends each job to the AI that does it best, and keeps the credits.

Runs inside the CashCow API for now (same server, its own /api/sf/ routes and sf_ tables).
App: https://siftflow-e7oj.onrender.com (repo messagerangelhelper-code/Siftflow, folder web/).
Database: sf_accounts, sf_jobs, sf_ledger + sf_ensure_account / sf_charge / sf_credit
(migration in the Siftflow repo, supabase/migrations/).

Render settings (cashcow-reviews-api > Environment):
  SIFTFLOW_ANTHROPIC_API_KEY   Claude, SiftFlow's own key (falls back to ANTHROPIC_API_KEY)
  DEEPSEEK_API_KEY    DeepSeek research
  SIFTFLOW_OPENAI_API_KEY   ChatGPT images (falls back to OPENAI_API_KEY)
  STRIPE_SECRET_KEY   credit packs (shared with CashCow)
Optional: SIFTFLOW_CLAUDE_MODEL, SIFTFLOW_DEEPSEEK_MODEL, SIFTFLOW_FREE_CREDITS
"""

import os
import time
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import Header, HTTPException
from pydantic import BaseModel, Field

# SiftFlow's own Claude key when set (so its spending shows separately), else the shared CashCow key.
ANTHROPIC_API_KEY = (os.environ.get("SIFTFLOW_ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
DEEPSEEK_API_KEY = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
OPENAI_API_KEY = (os.environ.get("SIFTFLOW_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
IMAGE_MODEL = (os.environ.get("SIFTFLOW_IMAGE_MODEL") or "gpt-image-2.5-flare").strip()
APP_URL = (os.environ.get("SIFTFLOW_APP_URL") or "https://siftflow-e7oj.onrender.com").strip().rstrip("/")
CLAUDE_MODEL = (os.environ.get("SIFTFLOW_CLAUDE_MODEL") or "claude-sonnet-5-5").strip()
DEEPSEEK_MODEL = (os.environ.get("SIFTFLOW_DEEPSEEK_MODEL") or "deepseek-chat").strip()
FREE_CREDITS = int(os.environ.get("SIFTFLOW_FREE_CREDITS") or 20)

# Credits each job costs the customer (1 credit is about 10 cents).
CREDITS = {"write": 2, "research": 2, "image": 3}

# Credit packs sold through Stripe (one-time payments): key -> (credits, price in cents, label).
PACKS = {
    "starter": (120, 999, "SiftFlow Starter: 120 credits"),
    "creator": (350, 2499, "SiftFlow Creator: 350 credits"),
    "pro": (800, 4999, "SiftFlow Pro: 800 credits"),
    "topup": (100, 1199, "SiftFlow Top-up: 100 credits"),
}
MAX_PROMPT = 4000

_ctx = {}


def _log():
    return _ctx["logger"]


class _DbError(HTTPException):
    def __init__(self):
        super().__init__(status_code=503, detail="SiftFlow's database isn't reachable right now. Try again soon.")


async def rpc(name: str, args: dict):
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{_ctx['url']}/rest/v1/rpc/{name}", json=args, headers=_ctx["headers"]())
    if r.status_code >= 300:
        _log().error("SiftFlow %s failed (%s): %s", name, r.status_code, r.text[:200])
        raise _DbError()
    return r.json()


async def db_insert(table: str, row: dict) -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{_ctx['url']}/rest/v1/{table}", json=row, headers=_ctx["headers"]())
    if r.status_code >= 300:
        _log().error("SiftFlow insert into %s failed (%s): %s", table, r.status_code, r.text[:200])
        raise _DbError()


async def db_update(table: str, row_id: str, values: dict) -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.patch(f"{_ctx['url']}/rest/v1/{table}?id=eq.{row_id}", json=values, headers=_ctx["headers"]())
    if r.status_code >= 300:
        _log().error("SiftFlow update of %s failed (%s): %s", table, r.status_code, r.text[:200])


async def db_select(path: str) -> list:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{_ctx['url']}/rest/v1/{path}", headers=_ctx["headers"]())
    if r.status_code >= 300:
        _log().error("SiftFlow select failed (%s): %s", r.status_code, r.text[:200])
        raise _DbError()
    return r.json()


async def current_user(authorization: str) -> dict:
    user = await _ctx["account_user"](authorization)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    return user


# ---------------------------------------------------------------- the AIs

WRITE_SYSTEM = ("You are SiftFlow's builder and writer. Do what the user asks: write, plan, draft scripts, "
                "or write code. Be clear and practical. Use short headings and lists where they help.")
RESEARCH_SYSTEM = ("You are SiftFlow's researcher. Write a clear research report on the user's question: "
                   "a short summary first, then the key findings with specifics, then open questions. "
                   "You can't browse the web, so say when something may be out of date and never invent sources.")


class AIError(Exception):
    pass


async def ask_claude(prompt: str, user_id: str = "", job_id: str = "") -> tuple[str, float]:
    if not ANTHROPIC_API_KEY:
        raise AIError("Claude isn't set up yet.")
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post("https://api.anthropic.com/v1/messages", json={
            "model": CLAUDE_MODEL, "max_tokens": 4000, "system": WRITE_SYSTEM,
            "messages": [{"role": "user", "content": prompt}],
        }, headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    if r.status_code != 200:
        _log().error("Claude refused (%s): %s", r.status_code, r.text[:300])
        raise AIError("Claude couldn't finish this one.")
    data = r.json()
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    u = data.get("usage", {})
    # Rough cost in cents for the admin numbers (update when prices change).
    cost = (u.get("input_tokens", 0) * 3 + u.get("output_tokens", 0) * 15) / 1_000_000 * 100
    return text, cost


async def ask_deepseek(prompt: str, user_id: str = "", job_id: str = "") -> tuple[str, float]:
    if not DEEPSEEK_API_KEY:
        raise AIError("DeepSeek isn't set up yet.")
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post("https://api.deepseek.com/chat/completions", json={
            "model": DEEPSEEK_MODEL, "max_tokens": 4000,
            "messages": [{"role": "system", "content": RESEARCH_SYSTEM}, {"role": "user", "content": prompt}],
        }, headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"})
    if r.status_code != 200:
        _log().error("DeepSeek refused (%s): %s", r.status_code, r.text[:300])
        raise AIError("DeepSeek couldn't finish this one.")
    data = r.json()
    text = data["choices"][0]["message"]["content"]
    u = data.get("usage", {})
    cost = (u.get("prompt_tokens", 0) * 0.3 + u.get("completion_tokens", 0) * 1.2) / 1_000_000 * 100
    return text, cost


async def ask_image(prompt: str, user_id: str = "", job_id: str = "") -> tuple[str, float]:
    """Makes one image with OpenAI, saves it in SiftFlow's storage and returns its link."""
    import base64
    if not OPENAI_API_KEY:
        raise AIError("Images aren't set up yet.")
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post("https://api.openai.com/v1/images/generations", json={
            "model": IMAGE_MODEL, "prompt": prompt, "size": "1024x1024", "n": 1,
        }, headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"})
        if r.status_code != 200:
            _log().error("OpenAI image refused (%s): %s", r.status_code, r.text[:300])
            if r.status_code == 400 and "safety" in r.text.lower():
                raise AIError("That image request was blocked by the safety rules. Try different wording.")
            raise AIError("ChatGPT couldn't make this image.")
        item = r.json()["data"][0]
        if item.get("b64_json"):
            png = base64.b64decode(item["b64_json"])
        else:
            png = (await client.get(item["url"])).content
        path = f"{user_id}/{job_id}.png"
        headers = {k: v for k, v in _ctx["headers"]().items() if k.lower() != "content-type"}
        up = await client.post(f"{_ctx['url']}/storage/v1/object/siftflow/{path}", content=png,
                               headers={**headers, "Content-Type": "image/png", "x-upsert": "true"})
        if up.status_code >= 300:
            _log().error("SiftFlow image upload failed (%s): %s", up.status_code, up.text[:200])
            raise AIError("The image was made but couldn't be saved.")
    return f"{_ctx['url']}/storage/v1/object/public/siftflow/{path}", 4.2


ROUTES = {"write": ("claude", ask_claude), "research": ("deepseek", ask_deepseek), "image": ("chatgpt", ask_image)}



def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CheckoutRequest(BaseModel):
    pack: str = Field(..., pattern="^(starter|creator|pro|topup)$")


class ClaimRequest(BaseModel):
    session_id: str = Field(..., min_length=10, max_length=200)


class JobRequest(BaseModel):
    kind: str = Field(..., pattern="^(write|research|image)$")
    prompt: str = Field(..., min_length=3, max_length=MAX_PROMPT)


def register(app, *, account_user, auth_headers, supabase_url, logger):
    _ctx.update(account_user=account_user, headers=auth_headers, url=supabase_url, logger=logger)
    logger.info("SiftFlow config: claude key set=%s, deepseek key set=%s, openai key set=%s",
                bool(ANTHROPIC_API_KEY), bool(DEEPSEEK_API_KEY), bool(OPENAI_API_KEY))

    @app.get("/api/sf/me")
    async def sf_me(authorization: str = Header(default="")):
        user = await current_user(authorization)
        credits = await rpc("sf_ensure_account", {"p_user": user["id"], "p_free": FREE_CREDITS})
        packs = {k: {"credits": c, "price": p, "label": l} for k, (c, p, l) in PACKS.items()}
        return {"email": user.get("email", ""), "credits": credits, "prices": CREDITS, "packs": packs}

    @app.post("/api/sf/checkout")
    async def sf_checkout(req: CheckoutRequest, authorization: str = Header(default="")):
        import asyncio
        import stripe
        user = await current_user(authorization)
        credits, price, label = PACKS[req.pack]
        if not stripe.api_key:
            raise HTTPException(status_code=503, detail="Buying credits isn't switched on yet.")
        try:
            session = await asyncio.to_thread(
                stripe.checkout.Session.create,
                mode="payment",
                line_items=[{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": price,
                                                           "product_data": {"name": label}}}],
                customer_email=user.get("email") or None,
                client_reference_id=user["id"],
                metadata={"app": "siftflow", "user_id": user["id"], "credits": str(credits), "pack": req.pack},
                success_url=f"{APP_URL}/?sf_session={{CHECKOUT_SESSION_ID}}",
                cancel_url=f"{APP_URL}/?sf_cancel=1",
            )
        except stripe.error.StripeError as e:
            logger.error("SiftFlow checkout failed: %s", e)
            raise HTTPException(status_code=502, detail="Couldn't start checkout. Please try again.")
        return {"url": session.url}

    @app.post("/api/sf/claim")
    async def sf_claim(req: ClaimRequest, authorization: str = Header(default="")):
        import asyncio
        import stripe
        user = await current_user(authorization)
        try:
            s = await asyncio.to_thread(stripe.checkout.Session.retrieve, req.session_id)
        except stripe.error.StripeError:
            raise HTTPException(status_code=404, detail="We couldn't find that payment.")
        md = s.get("metadata") or {}
        if md.get("app") != "siftflow" or md.get("user_id") != user["id"]:
            raise HTTPException(status_code=403, detail="That payment belongs to a different account.")
        if s.get("payment_status") != "paid":
            raise HTTPException(status_code=402, detail="That payment hasn't gone through yet.")
        added = int(md.get("credits") or 0)
        balance = await rpc("sf_add_purchase", {"p_user": user["id"], "p_amount": added, "p_session": req.session_id})
        if balance == -1:
            credits = await rpc("sf_ensure_account", {"p_user": user["id"], "p_free": FREE_CREDITS})
            return {"credits": credits, "added": 0}
        logger.info("SiftFlow purchase: %s credits for user %s", added, user["id"][:8])
        return {"credits": balance, "added": added}

    @app.post("/api/sf/jobs")
    async def sf_create_job(req: JobRequest, authorization: str = Header(default="")):
        user = await current_user(authorization)
        await rpc("sf_ensure_account", {"p_user": user["id"], "p_free": FREE_CREDITS})
        ai_name, run = ROUTES[req.kind]
        price = CREDITS[req.kind]
        job_id = str(uuid.uuid4())
        prompt = req.prompt.strip()
        await db_insert("sf_jobs", {"id": job_id, "user_id": user["id"], "kind": req.kind, "ai": ai_name,
                                    "prompt": prompt, "credits": price})
        balance = await rpc("sf_charge", {"p_user": user["id"], "p_amount": price, "p_job": job_id, "p_reason": req.kind})
        if balance == -1:
            await db_update("sf_jobs", job_id, {"status": "failed", "error": "not enough credits", "credits": 0,
                                                "finished_at": _now()})
            raise HTTPException(status_code=402, detail=f"You need {price} credits for this. Top up to keep going.")
        started = time.time()
        try:
            text, cost = await run(prompt, user["id"], job_id)
        except (AIError, httpx.HTTPError, KeyError, ValueError, IndexError) as e:
            await rpc("sf_credit", {"p_user": user["id"], "p_amount": price, "p_job": job_id, "p_reason": "refund"})
            msg = str(e) if isinstance(e, AIError) else f"{ai_name.title()} took too long or didn't answer."
            await db_update("sf_jobs", job_id, {"status": "failed", "error": msg[:300], "credits": 0, "finished_at": _now()})
            raise HTTPException(status_code=502, detail=f"{msg} Your credits were given back.")
        await db_update("sf_jobs", job_id, {"status": "done", "result": text, "cost_cents": round(cost, 4),
                                            "finished_at": _now()})
        logger.info("SiftFlow job %s (%s via %s) done in %.1fs", job_id[:8], req.kind, ai_name, time.time() - started)
        return {"id": job_id, "kind": req.kind, "ai": ai_name, "result": text, "credits": balance}

    @app.get("/api/sf/library")
    async def sf_library(authorization: str = Header(default="")):
        user = await current_user(authorization)
        rows = await db_select(f"sf_jobs?user_id=eq.{user['id']}&status=eq.done"
                               "&select=id,kind,ai,prompt,result,created_at&order=created_at.desc&limit=60")
        return {"items": rows}
