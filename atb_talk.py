"""
Talking Photo Book: the buyer's own photo on the New Year Memories cover comes to life and talks.

Uses Runway Characters (model gwm1_avatars): an avatar is made from the buyer's photo, Runway renders a short
lip-synced video of it saying the buyer's greeting, and the avatar is deleted right after, so no photo is kept.
The finished video is streamed back through this server once; the book page saves it on the buyer's own device.

Env: RUNWAYML_API_SECRET (Runway Dev key). ATB_TALK_TEST=1 runs one test video at startup and logs the result.
Each paid Talking Photo Book order can make up to MAX_TALKS videos (counted on the Stripe PaymentIntent).
"""
import asyncio
import os
import re
import time
import uuid

import httpx
import stripe
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

RW_KEY = os.environ.get("RUNWAYML_API_SECRET", "").strip()
RW = "https://api.dev.runwayml.com"
MAX_TALKS = 3
VOICES = {"woman": "clara", "woman2": "victoria", "man": "marcus", "man2": "vincent"}
GUIDE_IMAGE = "https://messengerangelhelper.com/allthingsbiblical/book/guide.png"
_jobs: dict = {}  # job id -> {"order", "status", "url", "error", "at"}


def _headers():
    return {"Authorization": f"Bearer {RW_KEY}", "X-Runway-Version": "2024-11-06", "Content-Type": "application/json"}


async def _rw(method: str, path: str, **kw):
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.request(method, RW + path, headers=_headers(), **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"Runway {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else {}


async def make_talking_video(image: str, text: str, voice: str, name: str) -> str:
    """Photo (https URL or data URI) + words -> URL of a short talking video (the URL expires, so fetch it soon)."""
    av = await _rw("POST", "/v1/avatars", json={
        "name": (name or "New Year Memories")[:40],
        "personality": "A warm, joyful person sharing their New Year memories with family and friends.",
        "referenceImage": image,
        "voice": {"type": "runway-live-preset", "presetId": voice},
        "imageProcessing": "optimize",
    })
    aid = av["id"]
    try:
        for _ in range(100):  # the photo is prepared first, usually well under a minute
            a = await _rw("GET", f"/v1/avatars/{aid}")
            if a.get("status") == "READY":
                break
            if a.get("status") == "FAILED":
                raise ValueError(a.get("failureReason") or "That photo couldn't be used.")
            await asyncio.sleep(4)
        else:
            raise RuntimeError("timed out preparing the photo")
        task = await _rw("POST", "/v1/avatar_videos", json={
            "model": "gwm1_avatars",
            "avatar": {"type": "custom", "avatarId": aid},
            "speech": {"type": "text", "text": text, "voice": {"type": "preset", "presetId": voice}},
        })
        for _ in range(150):
            t = await _rw("GET", f"/v1/tasks/{task['id']}")
            if t.get("status") == "SUCCEEDED":
                return t["output"][0]
            if t.get("status") in ("FAILED", "CANCELLED"):
                raise RuntimeError(t.get("failure") or "the video failed")
            await asyncio.sleep(4)
        raise RuntimeError("timed out making the video")
    finally:
        try:  # never keep the buyer's photo at Runway
            await _rw("DELETE", f"/v1/avatars/{aid}")
        except Exception:
            pass


class TalkRequest(BaseModel):
    order: str = Field(..., max_length=260)
    image: str = Field(..., max_length=7_200_000)
    voice: str = Field("woman", max_length=10)
    text: str = Field(..., min_length=1, max_length=300)


def register_talk(app, *, logger, granted):
    async def _order(order: str):
        if not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", order or ""):
            raise HTTPException(status_code=404, detail="Book not found.")
        try:
            s = await asyncio.to_thread(stripe.checkout.Session.retrieve, order, expand=["payment_intent"])
        except stripe.error.StripeError:
            raise HTTPException(status_code=404, detail="Book not found.")
        meta = s.get("metadata") or {}
        if meta.get("app") != "atb" or s.get("payment_status") != "paid" or "ny-book-photo" not in granted(meta):
            raise HTTPException(status_code=403, detail="Talking photos come with the Talking Photo Book.")
        pi = s.get("payment_intent") or {}
        used = int(((pi.get("metadata") or {}).get("talks") or 0))
        return pi, used

    async def _set_used(pi, n):
        if pi.get("id"):
            await asyncio.to_thread(stripe.PaymentIntent.modify, pi["id"], metadata={"talks": str(max(0, n))})

    @app.get("/api/atb/talk/left")
    async def talk_left(order: str):
        pi, used = await _order(order)
        return {"ok": True, "left": max(0, MAX_TALKS - used), "ready": bool(RW_KEY)}

    @app.post("/api/atb/talk/start")
    async def talk_start(req: TalkRequest):
        if not RW_KEY:
            raise HTTPException(status_code=503, detail="Talking photos aren't switched on yet.")
        if not re.match(r"^data:image/(jpeg|png|webp);base64,", req.image):
            raise HTTPException(status_code=400, detail="Please choose a photo.")
        if len(req.image) > 6_900_000:
            raise HTTPException(status_code=400, detail="That photo is too large. Try a smaller one.")
        voice = VOICES.get(req.voice, "clara")
        text = re.sub(r"\s+", " ", req.text).strip()
        if any(j["order"] == req.order and j["status"] == "working" for j in _jobs.values()):
            raise HTTPException(status_code=409, detail="Your talking photo is already being made.")
        pi, used = await _order(req.order)
        if used >= MAX_TALKS:
            raise HTTPException(status_code=403, detail=f"You've made all {MAX_TALKS} talking photos for this book.")
        await _set_used(pi, used + 1)
        job = uuid.uuid4().hex
        _jobs[job] = {"order": req.order, "status": "working", "url": "", "error": "", "at": time.time()}
        for k in [k for k, j in _jobs.items() if time.time() - j["at"] > 7200]:
            _jobs.pop(k, None)

        async def run():
            try:
                _jobs[job]["url"] = await make_talking_video(req.image, text, voice, "My New Year Memories")
                _jobs[job]["status"] = "done"
                logger.info("Talking photo made for an order")
            except Exception as e:
                logger.error("Talking photo failed: %s", e)
                _jobs[job]["status"] = "failed"
                _jobs[job]["error"] = (str(e)[:200] if isinstance(e, ValueError)
                                       else "We couldn't make the video this time. Please try again.")
                try:
                    await _set_used(pi, used)  # a failed try doesn't count
                except Exception:
                    pass
        asyncio.create_task(run())
        return {"ok": True, "job": job}

    @app.get("/api/atb/talk/status")
    async def talk_status(job: str):
        j = _jobs.get(job)
        if not j:
            raise HTTPException(status_code=404, detail="That video isn't here anymore. Please make it again.")
        return {"status": j["status"], "error": j["error"]}

    @app.get("/api/atb/talk/video")
    async def talk_video(job: str):
        j = _jobs.get(job)
        if not j or j["status"] != "done":
            raise HTTPException(status_code=404, detail="Video not ready.")
        client = httpx.AsyncClient(timeout=120, follow_redirects=True)
        r = await client.send(client.build_request("GET", j["url"]), stream=True)
        if r.status_code >= 400:
            await r.aclose()
            await client.aclose()
            raise HTTPException(status_code=502, detail="Couldn't fetch the video. Please make it again.")

        async def body():
            try:
                async for chunk in r.aiter_bytes():
                    yield chunk
            finally:
                await r.aclose()
                await client.aclose()
        return StreamingResponse(body(), media_type=r.headers.get("content-type", "video/mp4"))

    @app.on_event("startup")
    async def _talk_test():
        logger.info("Talking photos: %s", "on" if RW_KEY else "off (no RUNWAYML_API_SECRET)")
        if RW_KEY and os.environ.get("ATB_TALK_TEST", "").strip() == "1":
            async def test():
                try:
                    url = await make_talking_video(GUIDE_IMAGE, "Happy New Year! Welcome to your New Year Memories book.",
                                                   "clara", "Guide test")
                    logger.info("Talking photo test: OK %s", url[:80])
                except Exception as e:
                    logger.error("Talking photo test failed: %s", e)
            asyncio.create_task(test())
