"""CashCow Business: built-in video calls between a business and its client.

Two ways, picked automatically:
  daily - when DAILY_API_KEY is set (Render), each meeting gets a Daily room (group calls, works on any network).
  p2p   - otherwise, a free one-on-one call straight between the two browsers (WebRTC). This server only passes
          the connection messages along (kept in memory); the audio and video never touch it.
The business makes a meeting in the app and gets a private link; the guest opens the link in any browser.
Routes under /api/biz/. Don't use calls for patient health details unless the business is on a HIPAA plan.
"""

import asyncio
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

import business as B

DAILY_KEY = (os.environ.get("DAILY_API_KEY") or "").strip()
MEETING_HOURS = 24
_rooms: dict = {}          # p2p signaling: token -> {"peers": {peer: last_seen}, "box": {peer: [messages]}}


class MeetingRequest(BaseModel):
    title: str = Field(default="", max_length=120)
    guest_name: str = Field(default="", max_length=120)
    guest_email: str = Field(default="", max_length=120)
    send_invite: bool = False


class SignalIn(BaseModel):
    peer: str = Field(..., pattern=r"^[a-f0-9]{16}$")
    kind: str = Field(..., pattern=r"^(offer|answer|ice|bye|hello)$")
    data: dict | list | str | None = None


async def _daily_room(token: str) -> str:
    exp = int(time.time()) + MEETING_HOURS * 3600
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post("https://api.daily.co/v1/rooms", headers={"Authorization": f"Bearer {DAILY_KEY}"},
                              json={"name": f"cc-{token[:20].lower()}", "privacy": "public",
                                    "properties": {"exp": exp, "enable_chat": True, "enable_screenshare": True, "max_participants": 10}})
    if r.status_code >= 300:
        B._log().error("Daily room failed (%s): %s", r.status_code, r.text[:200])
        raise HTTPException(status_code=502, detail="The video room couldn't be made. Try again.")
    return r.json().get("url", "")


async def _meeting(token: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,40}", token or ""):
        raise HTTPException(status_code=404, detail="This meeting link isn't valid.")
    rows = await B._db("GET", f"biz_meetings?token=eq.{token}&select=*")
    if not rows:
        raise HTTPException(status_code=404, detail="This meeting link isn't valid.")
    m = rows[0]
    if B._ts(m["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="This meeting link has expired. Ask for a new one.")
    return m


def _sweep():
    now = time.time()
    for t in list(_rooms):
        room = _rooms[t]
        for p, seen in list(room["peers"].items()):
            if now - seen > 60:
                room["peers"].pop(p, None)
                room["box"].pop(p, None)
        if not room["peers"]:
            _rooms.pop(t, None)


def register(app, *, logger):
    logger.info("Business video calls: %s", "daily" if DAILY_KEY else "p2p (one-on-one)")

    @app.post("/api/biz/meetings")
    async def biz_new_meeting(req: MeetingRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        acct = await B.account_for(user)
        token = secrets.token_urlsafe(16)
        provider, room = ("daily", await _daily_room(token)) if DAILY_KEY else ("p2p", "")
        email = req.guest_email.strip().lower()
        row = {"owner_id": user["id"], "token": token, "title": req.title.strip() or f"Meeting with {acct.get('business_name') or 'us'}",
               "guest_name": req.guest_name.strip(), "guest_email": email, "provider": provider, "room_url": room,
               "expires_at": (datetime.now(timezone.utc) + timedelta(hours=MEETING_HOURS)).isoformat()}
        await B._db("POST", "biz_meetings", row)
        link = f"{B.APP_URL}/call.html?m={token}"
        if req.send_invite and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            asyncio.create_task(B._ctx["send_email"](email, f"Video call with {acct.get('business_name') or 'us'}",
                f"Hi{(' ' + req.guest_name.strip().split()[0]) if req.guest_name.strip() else ''},\n\n"
                f"{acct.get('business_name') or 'We'} would like to meet with you by video.\n\n"
                f"Join here: {link}\n\nIt opens in your phone or computer's browser. Nothing to download. "
                f"Allow your camera and microphone when asked.\nThis link works for {MEETING_HOURS} hours.\n\n"
                f"{acct.get('business_name') or ''}\n{acct.get('phone') or ''}"))
        return {"link": link, "provider": provider, "invited": bool(req.send_invite and email)}

    @app.get("/api/biz/meet/{token}")
    async def biz_meet_info(token: str, request: Request):
        B._limit(request, 30)
        m = await _meeting(token)
        acct = ((await B._db("GET", f"biz_accounts?owner_id=eq.{m['owner_id']}&select=business_name")) or [{}])[0]
        return {"title": m["title"], "business": acct.get("business_name") or "", "provider": m["provider"],
                "room_url": m["room_url"] if m["provider"] == "daily" else ""}

    # ---- free one-on-one calls: pass connection messages between the two browsers

    @app.post("/api/biz/meet/{token}/signal")
    async def biz_meet_signal(token: str, msg: SignalIn, request: Request):
        B._limit(request, 300)
        m = await _meeting(token) if token not in _rooms else {"provider": "p2p"}
        if m.get("provider") != "p2p":
            raise HTTPException(status_code=400, detail="This meeting uses the video room.")
        _sweep()
        room = _rooms.setdefault(token, {"peers": {}, "box": {}})
        if msg.peer not in room["peers"] and len(room["peers"]) >= 2:
            raise HTTPException(status_code=409, detail="This call already has two people. Free calls are one-on-one.")
        room["peers"][msg.peer] = time.time()
        room["box"].setdefault(msg.peer, [])
        for other in room["peers"]:
            if other != msg.peer and len(room["box"].setdefault(other, [])) < 500:
                room["box"][other].append({"from": msg.peer, "kind": msg.kind, "data": msg.data})
        others = [p for p in room["peers"] if p != msg.peer]
        return {"others": len(others), "first": not others or msg.peer < others[0]}

    @app.get("/api/biz/meet/{token}/signal")
    async def biz_meet_inbox(token: str, peer: str, request: Request):
        B._limit(request, 300)
        if not re.fullmatch(r"[a-f0-9]{16}", peer or ""):
            raise HTTPException(status_code=400, detail="Bad request.")
        room = _rooms.get(token)
        if not room or peer not in room["peers"]:
            return {"messages": [], "others": 0}
        room["peers"][peer] = time.time()
        box, room["box"][peer] = room["box"].get(peer, []), []
        others = [p for p in room["peers"] if p != peer]
        return {"messages": box, "others": len(others), "first": not others or peer < others[0]}
