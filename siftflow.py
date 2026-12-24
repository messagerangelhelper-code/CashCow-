"""SiftFlow: sends each job to the AI that does it best, and keeps the credits.

Runs inside the CashCow API for now (same server, its own /api/sf/ routes and sf_ tables).
App: https://siftflow-e7oj.onrender.com (repo messagerangelhelper-code/Siftflow, folder web/).
Database: sf_accounts, sf_jobs, sf_ledger + sf_ensure_account / sf_charge / sf_credit
(migration in the Siftflow repo, supabase/migrations/).

Render settings (cashcow-reviews-api > Environment):
  SIFTFLOW_ANTHROPIC_API_KEY   Claude, SiftFlow's own key (falls back to ANTHROPIC_API_KEY)
  DEEPSEEK_API_KEY    DeepSeek research
  SIFTFLOW_OPENAI_API_KEY   ChatGPT images (falls back to OPENAI_API_KEY)
  SIFTFLOW_ELEVENLABS_API_KEY   ElevenLabs voiceovers
  SIFTFLOW_HEYGEN_API_KEY   HeyGen avatar videos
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
ELEVENLABS_API_KEY = (os.environ.get("SIFTFLOW_ELEVENLABS_API_KEY") or os.environ.get("ELEVENLABS_API_KEY") or "").strip()
ELEVENLABS_MODEL = (os.environ.get("SIFTFLOW_ELEVENLABS_MODEL") or "eleven_multilingual_v2").strip()
HEYGEN_API_KEY = (os.environ.get("SIFTFLOW_HEYGEN_API_KEY") or os.environ.get("HEYGEN_API_KEY") or "").strip()
# SiftFlow's own Stripe key (e.g. a test key while testing); falls back to the CashCow key.
SIFTFLOW_STRIPE_KEY = (os.environ.get("SIFTFLOW_STRIPE_KEY") or "").strip()
APP_URL = (os.environ.get("SIFTFLOW_APP_URL") or "https://siftflow-e7oj.onrender.com").strip().rstrip("/")
CLAUDE_MODEL = (os.environ.get("SIFTFLOW_CLAUDE_MODEL") or "claude-sonnet-5-5").strip()
DEEPSEEK_MODEL = (os.environ.get("SIFTFLOW_DEEPSEEK_MODEL") or "deepseek-chat").strip()
FREE_CREDITS = int(os.environ.get("SIFTFLOW_FREE_CREDITS") or 20)

# Credits each job costs the customer (1 credit is about 10 cents).
CREDITS = {"write": 2, "research": 2, "image": 3, "voice": 5, "video": 50}
# Voice and video are priced per started minute of script (about 900 characters a minute).
PER_MINUTE = {"voice", "video"}
CHARS_PER_MINUTE = 900
MAX_VIDEO_CHARS = 1800   # about 2 minutes, to keep video costs in check


def job_price(kind: str, text: str) -> int:
    if kind in PER_MINUTE:
        minutes = max(1, -(-len(text) // CHARS_PER_MINUTE))
        return CREDITS[kind] * minutes
    return CREDITS[kind]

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


async def save_file(path: str, data: bytes, mime: str) -> str:
    headers = {k: v for k, v in _ctx["headers"]().items() if k.lower() != "content-type"}
    async with httpx.AsyncClient(timeout=120) as client:
        up = await client.post(f"{_ctx['url']}/storage/v1/object/siftflow/{path}", content=data,
                               headers={**headers, "Content-Type": mime, "x-upsert": "true"})
    if up.status_code >= 300:
        _log().error("SiftFlow file upload failed (%s): %s", up.status_code, up.text[:200])
        raise AIError("The result was made but couldn't be saved.")
    return f"{_ctx['url']}/storage/v1/object/public/siftflow/{path}"


async def ask_voice(prompt: str, user_id: str = "", job_id: str = "", voice_id: str = "") -> tuple[str, float]:
    """Reads the script aloud with ElevenLabs and saves the MP3."""
    if not ELEVENLABS_API_KEY:
        raise AIError("Voiceovers aren't set up yet.")
    voice_id = voice_id or "21m00Tcm4TlvDq8ikWAM"
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}?output_format=mp3_44100_128",
                              json={"text": prompt, "model_id": ELEVENLABS_MODEL},
                              headers={"xi-api-key": ELEVENLABS_API_KEY, "Content-Type": "application/json"})
    if r.status_code != 200:
        _log().error("ElevenLabs refused (%s): %s", r.status_code, r.text[:300])
        raise AIError("ElevenLabs couldn't make this voiceover.")
    url = await save_file(f"{user_id}/{job_id}.mp3", r.content, "audio/mpeg")
    return url, len(prompt) * 0.03   # rough cents


def _hg_list(payload, keys):
    """Finds the list inside a HeyGen answer, whatever the API version calls it."""
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
    return []


def _first(d: dict, *names):
    for n in names:
        if d.get(n):
            return d[n]
    return None


async def start_video(prompt: str, avatar_id: str, voice_id: str) -> str:
    """Asks HeyGen to start an avatar video (API v3, then v2). Returns HeyGen's video id."""
    if not HEYGEN_API_KEY:
        raise AIError("Avatar videos aren't set up yet.")
    if not avatar_id:
        raise AIError("Pick an avatar first.")
    hdr = {"X-Api-Key": HEYGEN_API_KEY, "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        body = {"type": "avatar", "avatar_id": avatar_id, "script": prompt, "resolution": "720p", "aspect_ratio": "16:9"}
        if voice_id:
            body["voice_id"] = voice_id
        r = await client.post("https://api.heygen.com/v3/videos", json=body, headers=hdr)
        vid = None
        try:
            vid = _first((r.json() or {}).get("data") or {}, "video_id", "id")
        except ValueError:
            pass
        if r.status_code < 300 and vid:
            return f"v3:{vid}"
        _log().error("HeyGen v3 refused (%s): %s", r.status_code, r.text[:300])
        if r.status_code in (400, 402, 403) and "balance" in r.text.lower():
            raise AIError("HeyGen's API balance is empty. Add funds on the HeyGen Platform.")
        r = await client.post("https://api.heygen.com/v2/video/generate", json={
            "video_inputs": [{
                "character": {"type": "avatar", "avatar_id": avatar_id, "avatar_style": "normal"},
                "voice": {"type": "text", "input_text": prompt, "voice_id": voice_id},
            }],
            "dimension": {"width": 1280, "height": 720},
        }, headers=hdr)
    try:
        vid = ((r.json() or {}).get("data") or {}).get("video_id")
    except ValueError:
        vid = None
    if r.status_code != 200 or not vid:
        _log().error("HeyGen v2 refused (%s): %s", r.status_code, r.text[:300])
        raise AIError("HeyGen couldn't start this video.")
    return vid


async def check_video(video_id: str) -> dict:
    """Returns {"status": ..., "video_url": ..., "error": ...} for a HeyGen video."""
    hdr = {"X-Api-Key": HEYGEN_API_KEY}
    async with httpx.AsyncClient(timeout=30) as client:
        if video_id.startswith("v3:"):
            r = await client.get(f"https://api.heygen.com/v3/videos/{video_id[3:]}", headers=hdr)
        else:
            r = await client.get(f"https://api.heygen.com/v1/video_status.get?video_id={video_id}", headers=hdr)
    if r.status_code != 200:
        _log().error("HeyGen status check failed (%s): %s", r.status_code, r.text[:200])
        return {}
    d = (r.json() or {}).get("data") or {}
    return {"status": (d.get("status") or "").lower(),
            "video_url": _first(d, "video_url", "url", "output_url", "download_url"),
            "error": d.get("error") or d.get("failure_message")}


ROUTES = {"write": ("claude", ask_claude), "research": ("deepseek", ask_deepseek), "image": ("chatgpt", ask_image),
          "voice": ("elevenlabs", ask_voice), "video": ("heygen", None)}

_OPTIONS_CACHE = {"at": 0.0, "data": None}



def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CheckoutRequest(BaseModel):
    pack: str = Field(..., pattern="^(starter|creator|pro|topup)$")


class ClaimRequest(BaseModel):
    session_id: str = Field(..., min_length=10, max_length=200)


class JobRequest(BaseModel):
    kind: str = Field(..., pattern="^(write|research|image|voice|video)$")
    prompt: str = Field(..., min_length=3, max_length=MAX_PROMPT)
    voice_id: str = Field(default="", pattern="^[A-Za-z0-9_-]{0,80}$")
    avatar_id: str = Field(default="", pattern="^[A-Za-z0-9_.-]{0,120}$")


def register(app, *, account_user, auth_headers, supabase_url, logger):
    _ctx.update(account_user=account_user, headers=auth_headers, url=supabase_url, logger=logger)
    logger.info("SiftFlow config: claude=%s deepseek=%s openai=%s elevenlabs=%s heygen=%s",
                bool(ANTHROPIC_API_KEY), bool(DEEPSEEK_API_KEY), bool(OPENAI_API_KEY),
                bool(ELEVENLABS_API_KEY), bool(HEYGEN_API_KEY))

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
        key = SIFTFLOW_STRIPE_KEY or stripe.api_key
        if not key:
            raise HTTPException(status_code=503, detail="Buying credits isn't switched on yet.")
        try:
            session = await asyncio.to_thread(
                stripe.checkout.Session.create,
                api_key=key,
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
            s = await asyncio.to_thread(stripe.checkout.Session.retrieve, req.session_id,
                                        api_key=SIFTFLOW_STRIPE_KEY or stripe.api_key)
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
        prompt = req.prompt.strip()
        if req.kind == "video" and len(prompt) > MAX_VIDEO_CHARS:
            raise HTTPException(status_code=400, detail=f"Keep video scripts under {MAX_VIDEO_CHARS} characters (about 2 minutes).")
        price = job_price(req.kind, prompt)
        job_id = str(uuid.uuid4())
        await db_insert("sf_jobs", {"id": job_id, "user_id": user["id"], "kind": req.kind, "ai": ai_name,
                                    "prompt": prompt, "credits": price})
        balance = await rpc("sf_charge", {"p_user": user["id"], "p_amount": price, "p_job": job_id, "p_reason": req.kind})
        if balance == -1:
            await db_update("sf_jobs", job_id, {"status": "failed", "error": "not enough credits", "credits": 0,
                                                "finished_at": _now()})
            raise HTTPException(status_code=402, detail=f"You need {price} credits for this. Top up to keep going.")
        started = time.time()
        if req.kind == "video":
            try:
                vid = await start_video(prompt, req.avatar_id, req.voice_id)
            except (AIError, httpx.HTTPError, ValueError) as e:
                await rpc("sf_credit", {"p_user": user["id"], "p_amount": price, "p_job": job_id, "p_reason": "refund"})
                msg = str(e) if isinstance(e, AIError) else "HeyGen didn't answer."
                await db_update("sf_jobs", job_id, {"status": "failed", "error": msg[:300], "credits": 0, "finished_at": _now()})
                raise HTTPException(status_code=502, detail=f"{msg} Your credits were given back.")
            await db_update("sf_jobs", job_id, {"external_id": vid})
            return {"id": job_id, "kind": "video", "ai": ai_name, "status": "running", "result": None, "credits": balance}
        try:
            if req.kind == "voice":
                text, cost = await ask_voice(prompt, user["id"], job_id, req.voice_id)
            else:
                text, cost = await run(prompt, user["id"], job_id)
        except (AIError, httpx.HTTPError, KeyError, ValueError, IndexError) as e:
            await rpc("sf_credit", {"p_user": user["id"], "p_amount": price, "p_job": job_id, "p_reason": "refund"})
            msg = str(e) if isinstance(e, AIError) else f"{ai_name.title()} took too long or didn't answer."
            await db_update("sf_jobs", job_id, {"status": "failed", "error": msg[:300], "credits": 0, "finished_at": _now()})
            raise HTTPException(status_code=502, detail=f"{msg} Your credits were given back.")
        await db_update("sf_jobs", job_id, {"status": "done", "result": text, "cost_cents": round(cost, 4),
                                            "finished_at": _now()})
        logger.info("SiftFlow job %s (%s via %s) done in %.1fs", job_id[:8], req.kind, ai_name, time.time() - started)
        return {"id": job_id, "kind": req.kind, "ai": ai_name, "status": "done", "result": text, "credits": balance}

    @app.get("/api/sf/jobs/{job_id}")
    async def sf_job(job_id: str, authorization: str = Header(default="")):
        """A job's state. For a running video, checks HeyGen and saves the finished video."""
        user = await current_user(authorization)
        try:
            uuid.UUID(job_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="Not found.")
        rows = await db_select(f"sf_jobs?id=eq.{job_id}&user_id=eq.{user['id']}"
                               "&select=id,kind,ai,prompt,status,result,error,credits,external_id,created_at")
        if not rows:
            raise HTTPException(status_code=404, detail="Not found.")
        job = rows[0]
        if job["status"] == "running" and job["kind"] == "video" and job.get("external_id"):
            st = await check_video(job["external_id"])
            status = st.get("status")
            if status == "completed" and st.get("video_url"):
                try:
                    async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
                        mp4 = (await client.get(st["video_url"])).content
                    url = await save_file(f"{user['id']}/{job_id}.mp4", mp4, "video/mp4")
                except (AIError, httpx.HTTPError):
                    url = st["video_url"]   # HeyGen's own link (expires after a while)
                await db_update("sf_jobs", job_id, {"status": "done", "result": url, "finished_at": _now(),
                                                    "cost_cents": round(job["credits"] * 3.3, 4)})
                job.update(status="done", result=url)
            elif status == "failed":
                err = st.get("error") or {}
                msg = (err.get("message") if isinstance(err, dict) else str(err)) or "HeyGen couldn't make this video."
                await rpc("sf_credit", {"p_user": user["id"], "p_amount": job["credits"], "p_job": job_id, "p_reason": "refund"})
                await db_update("sf_jobs", job_id, {"status": "failed", "error": msg[:300], "credits": 0, "finished_at": _now()})
                job.update(status="failed", error=f"{msg} Your credits were given back.")
        job.pop("external_id", None)
        return job

    @app.get("/api/sf/options")
    async def sf_options(authorization: str = Header(default="")):
        """Voices and avatars to pick from (cached for an hour)."""
        await current_user(authorization)
        if _OPTIONS_CACHE["data"] and time.time() - _OPTIONS_CACHE["at"] < 3600:
            return _OPTIONS_CACHE["data"]
        out = {"voices": [], "avatars": [], "heygen_voices": []}
        async with httpx.AsyncClient(timeout=30) as client:
            if ELEVENLABS_API_KEY:
                try:
                    r = await client.get("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": ELEVENLABS_API_KEY})
                    if r.status_code != 200:
                        logger.error("SiftFlow ElevenLabs voices %s: %s", r.status_code, r.text[:200])
                    for v in ((r.json().get("voices") if r.status_code == 200 else None) or [])[:60]:
                        labels = v.get("labels") or {}
                        out["voices"].append({"id": v.get("voice_id"), "name": v.get("name"),
                                              "info": " · ".join(x for x in [labels.get("gender"), labels.get("accent")] if x)})
                except (httpx.HTTPError, ValueError):
                    logger.error("SiftFlow couldn't list ElevenLabs voices")
            if HEYGEN_API_KEY:
                hdr = {"X-Api-Key": HEYGEN_API_KEY}
                try:
                    for url in ("https://api.heygen.com/v3/avatars", "https://api.heygen.com/v2/avatars"):
                        r = await client.get(url, headers=hdr)
                        items = _hg_list(r.json(), ("avatars", "items", "data", "looks")) if r.status_code == 200 else []
                        if items:
                            break
                        logger.error("SiftFlow HeyGen avatars (%s) %s: %s", url.split("/")[3], r.status_code, r.text[:200])
                    for a in items[:80]:
                        aid = _first(a, "avatar_id", "id", "look_id")
                        if aid:
                            out["avatars"].append({"id": aid, "name": _first(a, "avatar_name", "name") or aid,
                                                   "image": _first(a, "preview_image_url", "image_url", "preview_image", "thumbnail_url")})
                    for url in ("https://api.heygen.com/v3/voices", "https://api.heygen.com/v2/voices"):
                        r = await client.get(url, headers=hdr)
                        items = _hg_list(r.json(), ("voices", "items", "data", "list")) if r.status_code == 200 else []
                        if items:
                            break
                        logger.error("SiftFlow HeyGen voices (%s) %s: %s", url.split("/")[3], r.status_code, r.text[:200])
                    english = [v for v in items if "english" in str(v.get("language") or v.get("locale") or "en").lower()
                               or str(v.get("locale") or "").lower().startswith("en")]
                    for v in (english or items)[:80]:
                        vid = _first(v, "voice_id", "id")
                        if vid:
                            out["heygen_voices"].append({"id": vid, "name": _first(v, "name", "display_name") or vid,
                                                         "info": v.get("gender") or ""})
                except (httpx.HTTPError, ValueError):
                    logger.error("SiftFlow couldn't list HeyGen avatars/voices")
        if ELEVENLABS_API_KEY and not out["voices"]:
            # The key can't list voices (no "Voices: Read" permission): offer ElevenLabs' standard voices.
            out["voices"] = [{"id": i, "name": n, "info": g} for i, n, g in (
                ("21m00Tcm4TlvDq8ikWAM", "Rachel", "female · calm"), ("EXAVITQu4vr4xnSDxMaL", "Bella", "female · soft"),
                ("pNInz6obpgDQGcFmaJgB", "Adam", "male · deep"), ("ErXwobaYiN019PkySvjV", "Antoni", "male · warm"),
                ("TxGEqnHWrfWFTfGW9XjX", "Josh", "male · young"))]
        logger.info("SiftFlow options: %s voices, %s avatars, %s HeyGen voices",
                    len(out["voices"]), len(out["avatars"]), len(out["heygen_voices"]))
        if out["voices"] and out["avatars"]:
            _OPTIONS_CACHE.update(at=time.time(), data=out)
        return out

    @app.get("/api/sf/library")
    async def sf_library(authorization: str = Header(default="")):
        user = await current_user(authorization)
        rows = await db_select(f"sf_jobs?user_id=eq.{user['id']}&status=in.(done,running)"
                               "&select=id,kind,ai,prompt,result,status,created_at&order=created_at.desc&limit=60")
        return {"items": rows}
