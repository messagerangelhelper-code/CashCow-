"""E-signatures for My Letter Helper agreements (and later the CashCow business app).

Runs inside the CashCow API: /api/sign/ routes and the sign_requests table
(migration in the my-letter-helper repo, supabase/migrations/).
Sending needs Premium (My Letter Helper Premium, All Access or All Access Business).
Each party gets a private signing link; when everyone has signed, all parties get the signed copy.
Each signature keeps the typed name, the drawn signature, the time, the IP address, the device and
a SHA-256 fingerprint of the exact text signed.
"""

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

APP_URL = (os.environ.get("LETTERS_URL") or "https://my-letter-helper.onrender.com").strip().rstrip("/")
MAX_SIGNATURE = 200_000          # bytes of the drawn-signature image (data URL)

_ctx = {}
_hits: dict = {}


def _log():
    return _ctx["logger"]


def _limit(request: Request, per_minute: int = 20) -> None:
    key = request.client.host if request.client else "?"
    now = time.time()
    hits = [t for t in _hits.get(key, []) if now - t < 60]
    if len(hits) >= per_minute:
        raise HTTPException(status_code=429, detail="Too many tries. Please wait a minute.")
    hits.append(now)
    _hits[key] = hits
    if len(_hits) > 5000:
        _hits.clear()


async def _db(method: str, path: str, body=None, prefer: str = "") -> list:
    headers = dict(_ctx["headers"]())
    if prefer:
        headers["Prefer"] = prefer
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.request(method, f"{_ctx['url']}/rest/v1/{path}", json=body, headers=headers)
    if r.status_code >= 300:
        _log().error("E-sign %s %s failed (%s): %s", method, path.split("?")[0], r.status_code, r.text[:200])
        raise HTTPException(status_code=503, detail="Signing isn't reachable right now. Try again soon.")
    try:
        return r.json() if r.content else []
    except ValueError:
        return []


class SignRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    body: str = Field(..., min_length=20, max_length=20000)
    sender_name: str = Field(..., min_length=1, max_length=120)
    signer_name: str = Field(..., min_length=1, max_length=120)
    signer_email: str = Field(..., min_length=5, max_length=120)
    sender_signs: bool = True


class SignAction(BaseModel):
    typed_name: str = Field(..., min_length=2, max_length=120)
    signature: str = Field(..., min_length=50, max_length=MAX_SIGNATURE)
    agree: bool


def _link(token: str) -> str:
    return f"{APP_URL}/sign.html?t={token}"


async def _email(to: str, subject: str, text: str) -> None:
    try:
        await _ctx["send_email"](to, subject, text)
    except Exception as e:
        _log().error("E-sign email not sent: %s", type(e).__name__)


async def _find(token: str) -> tuple:
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,40}", token or ""):
        raise HTTPException(status_code=404, detail="This signing link isn't valid.")
    rows = await _db("GET", f"sign_requests?parties=cs.{quote(json.dumps([{'token': token}]), safe='')}&select=*")
    if not rows:
        raise HTTPException(status_code=404, detail="This signing link isn't valid.")
    req = rows[0]
    idx = next(i for i, p in enumerate(req["parties"]) if p.get("token") == token)
    return req, idx


def _public(req: dict, idx: int) -> dict:
    parties = [{"name": p["name"], "role": p["role"], "signed_at": p.get("signed_at"), "typed_name": p.get("typed_name"),
                "signature": p.get("signature") if p.get("signed_at") else None} for p in req["parties"]]
    return {"title": req["title"], "body": req["body"], "body_hash": req["body_hash"], "status": req["status"],
            "created_at": req["created_at"], "completed_at": req.get("completed_at"), "parties": parties,
            "you": idx, "you_signed": bool(req["parties"][idx].get("signed_at"))}


def register(app, *, account_user, auth_headers, supabase_url, logger, send_email, member):
    _ctx.update(account_user=account_user, headers=auth_headers, url=supabase_url, logger=logger, send_email=send_email, member=member)

    @app.post("/api/sign/requests")
    async def sign_create(req: SignRequest, request: Request, authorization: str = Header(default="")):
        _limit(request, 10)
        user = await account_user(authorization)
        if not user:
            raise HTTPException(status_code=401, detail="Sign in to your CashCow account first.")
        if not await member(user["id"], "letterhelper"):
            raise HTTPException(status_code=402, detail="Sending for e-signature is a Premium feature.")
        if "@" not in req.signer_email:
            raise HTTPException(status_code=400, detail="Add the other person's email.")
        parties = []
        if req.sender_signs:
            parties.append({"role": "sender", "name": req.sender_name.strip(), "email": user.get("email", ""), "token": secrets.token_urlsafe(18)})
        parties.append({"role": "signer", "name": req.signer_name.strip(), "email": req.signer_email.strip().lower(), "token": secrets.token_urlsafe(18)})
        row = {"owner_id": user["id"], "title": req.title.strip(), "body": req.body, "status": "sent", "parties": parties,
               "body_hash": hashlib.sha256(req.body.encode()).hexdigest()}
        rows = await _db("POST", "sign_requests", row, prefer="return=representation")
        signer = parties[-1]
        asyncio.create_task(_email(signer["email"], f"Please sign: {row['title']} from {req.sender_name.strip()}",
                                   f"Hi {signer['name']},\n\n{req.sender_name.strip()} sent you \"{row['title']}\" to read and sign on your phone or computer:\n\n"
                                   f"{_link(signer['token'])}\n\nIt takes about a minute. You'll get a signed copy by email when everyone has signed.\n\nMy Letter Helper"))
        return {"id": rows[0]["id"], "your_link": _link(parties[0]["token"]) if req.sender_signs else None, "their_link": _link(signer["token"])}

    @app.get("/api/sign/requests")
    async def sign_list(authorization: str = Header(default="")):
        user = await account_user(authorization)
        if not user:
            raise HTTPException(status_code=401, detail="Sign in first.")
        rows = await _db("GET", f"sign_requests?owner_id=eq.{user['id']}&select=id,title,status,created_at,completed_at,parties&order=created_at.desc&limit=100")
        for r in rows:
            r["parties"] = [{"name": p["name"], "role": p["role"], "signed_at": p.get("signed_at"),
                             "link": _link(p["token"]) if p["role"] == "sender" else None} for p in r["parties"]]
        return {"requests": rows}

    @app.get("/api/sign/doc/{token}")
    async def sign_view(token: str, request: Request):
        _limit(request, 40)
        req, idx = await _find(token)
        return _public(req, idx)

    @app.post("/api/sign/doc/{token}")
    async def sign_now(token: str, body: SignAction, request: Request):
        _limit(request, 10)
        if not body.agree:
            raise HTTPException(status_code=400, detail="Tick the box to agree to sign electronically.")
        if not re.fullmatch(r"data:image/png;base64,[A-Za-z0-9+/=]+", body.signature):
            raise HTTPException(status_code=400, detail="Draw your signature first.")
        req, idx = await _find(token)
        if req["status"] == "cancelled":
            raise HTTPException(status_code=400, detail="This was cancelled by the sender.")
        if req["parties"][idx].get("signed_at"):
            return _public(req, idx)
        parties = req["parties"]
        parties[idx].update(signed_at=datetime.now(timezone.utc).isoformat(), typed_name=body.typed_name.strip(), signature=body.signature,
                            ip=request.headers.get("x-forwarded-for", request.client.host if request.client else "").split(",")[0].strip(),
                            device=request.headers.get("user-agent", "")[:200])
        values = {"parties": parties}
        done = all(p.get("signed_at") for p in parties)
        if done:
            values.update(status="completed", completed_at=datetime.now(timezone.utc).isoformat())
        await _db("PATCH", f"sign_requests?id=eq.{req['id']}", values)
        req.update(values)
        if done:
            for p in parties:
                if p.get("email"):
                    asyncio.create_task(_email(p["email"], f"Signed by everyone: {req['title']}",
                                               f"Hi {p['name']},\n\n\"{req['title']}\" has been signed by everyone. Your signed copy (you can print it or save it as a PDF):\n\n"
                                               f"{_link(p['token'])}\n\nMy Letter Helper"))
        else:
            owner = next((p for p in parties if p["role"] == "sender"), None)
            if owner and owner.get("email") and parties[idx]["role"] == "signer":
                asyncio.create_task(_email(owner["email"], f"{parties[idx]['name']} signed: {req['title']}",
                                           f"{parties[idx]['name']} signed \"{req['title']}\". Add your signature to finish it:\n\n{_link(owner['token'])}"))
        return _public(req, idx)
