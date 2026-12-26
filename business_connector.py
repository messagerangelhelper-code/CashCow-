"""CashCow Business: the staffing connector, for nurse staffing agencies.

  Facility portal  - each facility gets a private link to request shifts and see who's coming.
  Nurse sign-up    - nurses apply through the agency's join link with their license, CPR/BLS and TB photos;
                     the agency approves them, and they get a clock-in PIN by email.
  Shift alerts     - when a shift opens (posted by the agency or requested by a facility), every nurse with the
                     right role, an email on file and current credentials gets a one-tap claim link.
                     First to claim gets it.
Routes under /api/biz/. Same tables and sign-in as business.py. No patient information is stored.
"""

import asyncio
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

import business as B
import business_nursing as N
import business_tools as T
import staffing_profiles as P

MAX_ALERTS = 60          # nurses emailed per shift


class ApplyDoc(BaseModel):
    kind: str = Field(..., max_length=40)
    number: str = Field(default="", max_length=60)
    state: str = Field(default="", max_length=2)
    expires_on: str = Field(default="", max_length=10)
    photo: str = Field(default="", max_length=T.MAX_PHOTO)


class ApplyRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    email: str = Field(..., min_length=5, max_length=120)
    phone: str = Field(default="", max_length=30)
    zip: str = Field(..., pattern=r"^\d{5}$")
    travel_miles: int = Field(default=25, ge=1, le=500)
    role: str = Field(..., min_length=1, max_length=40)
    note: str = Field(default="", max_length=500)
    docs: list[ApplyDoc] = Field(default_factory=list, max_length=6)


class ApproveRequest(BaseModel):
    pin: str = Field(default="", pattern=r"^(|\d{4,6})$")
    hourly_rate: int = Field(default=0, ge=0, le=100_000)


class PortalShiftRequest(BaseModel):
    role: str = Field(..., min_length=1, max_length=40)
    starts_at: str = Field(..., max_length=40)
    ends_at: str = Field(..., max_length=40)
    note: str = Field(default="", max_length=200)
    count: int = Field(default=1, ge=1, le=10)


class AlertClaimRequest(BaseModel):
    shift_id: str = Field(..., min_length=36, max_length=36)
    staff_id: str = Field(..., min_length=36, max_length=36)
    key: str = Field(..., min_length=20, max_length=64)


def _email_ok(e: str) -> bool:
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e or ""))


async def _tz(owner: str):
    from zoneinfo import ZoneInfo
    row = (await B._db("GET", f"biz_accounts?owner_id=eq.{owner}&select=timezone")) or [{}]
    try:
        return ZoneInfo(row[0].get("timezone") or "America/Chicago")
    except Exception:
        return ZoneInfo("America/Chicago")


def _when(ts: str, tz) -> str:
    a = B._ts(ts).astimezone(tz)
    return a.strftime("%a %b %d, %-I:%M %p")


async def _account(owner: str) -> dict:
    return ((await B._db("GET", f"biz_accounts?owner_id=eq.{owner}&select=owner_id,business_name,email,phone,clock_token,join_token")) or [{}])[0]


async def alert_nurses(owner: str, shifts: list) -> int:
    """Emails each qualified nurse a claim link for these open shifts. Returns how many nurses were emailed."""
    rules = await P.rules_for(owner)
    shifts = [s for s in shifts if s.get("status") == "open" and s.get("role") in rules["roles"]]
    if not shifts:
        return 0
    acct = await _account(owner)
    tz = await _tz(owner)
    facs = {f["id"]: f for f in await B._db("GET", f"biz_facilities?owner_id=eq.{owner}&select=id,name,address,lat,lng")}
    roles = {s["role"] for s in shifts}
    staff = [p for p in await B._db("GET", f"biz_staff?owner_id=eq.{owner}&active=eq.true&email=neq.&select=id,name,email,role,alert_key,lat,lng,travel_miles")
             if p.get("role") in roles]
    if not staff:
        return 0
    ids = ",".join(s["id"] for s in staff)
    creds = await B._db("GET", f"biz_credentials?owner_id=eq.{owner}&staff_id=in.({ids})&select=staff_id,kind,expires_on")
    sent = 0
    for person in staff[:MAX_ALERTS]:
        mine = [c for c in creds if c["staff_id"] == person["id"]]
        def away(s):
            f = facs.get(s.get("facility_id")) or {}
            if None in (f.get("lat"), f.get("lng"), person.get("lat"), person.get("lng")):
                return None                     # no ZIP on one side: don't leave them out
            return P.miles(person["lat"], person["lng"], f["lat"], f["lng"])
        fit = []
        for s in shifts:
            if s["role"] != person["role"] or N.credential_gaps(s["role"], mine, B._ts(s["starts_at"]).date(), rules["roles"]):
                continue
            d = away(s)
            if d is not None and d > (person.get("travel_miles") or 25):
                continue
            fit.append({**s, "_miles": d})
        if not fit:
            continue
        key = person.get("alert_key")
        if not key:
            key = secrets.token_hex(16)
            await B._db("PATCH", f"biz_staff?id=eq.{person['id']}", {"alert_key": key})
        lines = []
        for s in fit[:10]:
            f = facs.get(s.get("facility_id")) or {}
            link = f"{B.APP_URL}/clock.html?claim={s['id']}&s={person['id']}&key={key}"
            lines.append(f"{s['role']} at {f.get('name', 'a ' + rules['words']['place'])}" + (f" ({round(s['_miles'])} miles from you)" if s.get("_miles") is not None else "") + f"\n{_when(s['starts_at'], tz)} to {B._ts(s['ends_at']).astimezone(tz).strftime('%-I:%M %p')}"
                         + (f"\n{s['note']}" if s.get("note") else "") + f"\nTake this shift: {link}")
        first = person["name"].split()[0]
        try:
            await B._ctx["send_email"](person["email"], f"Open {fit[0]['role']} shift{'s' if len(fit) > 1 else ''} from {acct.get('business_name') or 'your agency'}",
                                       f"Hi {first},\n\nA shift you qualify for just opened. The first {rules['words']['worker']} to tap the link gets it.\n\n"
                                       + "\n\n".join(lines) + f"\n\n{acct.get('business_name') or ''}\n"
                                       "You're getting this because you work with this agency. Reply to ask them to stop shift alerts.")
            sent += 1
        except Exception as e:
            B._log().error("Shift alert email failed: %s", type(e).__name__)
    shift_ids = ",".join(s["id"] for s in shifts)
    await B._db("PATCH", f"biz_shifts?id=in.({shift_ids})", {"alerted_at": datetime.now(timezone.utc).isoformat()})
    return sent


async def _open_shifts(owner: str, facility_id: str, role: str, starts_at: str, ends_at: str, note: str, count: int, by: str) -> list:
    try:
        a, b = B._ts(starts_at), B._ts(ends_at)
    except ValueError:
        raise HTTPException(status_code=400, detail="Pick the start and end.")
    if b <= a or b - a > timedelta(hours=24):
        raise HTTPException(status_code=400, detail="The shift must end after it starts (24 hours at most).")
    if a < datetime.now(timezone.utc) - timedelta(hours=1):
        raise HTTPException(status_code=400, detail="That time has already passed.")
    rows = [{"owner_id": owner, "facility_id": facility_id, "role": role, "starts_at": a.isoformat(), "ends_at": b.isoformat(),
             "note": note.strip(), "status": "open", "staff_id": None, "requested_by": by} for _ in range(count)]
    return await B._db("POST", "biz_shifts", rows, prefer="return=representation")


def register(app, *, logger):
    logger.info("Business staffing connector: on")

    # ---------- agency (signed in)

    @app.get("/api/biz/connector")
    async def biz_connector(authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        acct = await B.account_for(user)
        token = acct.get("join_token")
        if not token:
            token = secrets.token_urlsafe(12)
            await B._db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", {"join_token": token})
        apps = await B._db("GET", f"biz_applicants?owner_id=eq.{user['id']}&status=eq.new&select=*&order=created_at.desc&limit=100")
        links = await T.signed_urls([d.get("photo") for a in apps for d in (a.get("docs") or [])])
        for a in apps:
            for d in a.get("docs") or []:
                d["photo_url"] = links.get(d.get("photo"))
        facs = await B._db("GET", f"biz_facilities?owner_id=eq.{user['id']}&active=eq.true&select=id,name,portal_token&order=name")
        return {"join_url": f"{B.APP_URL}/join.html?a={token}", "applicants": apps,
                "facilities": [{"id": f["id"], "name": f["name"], "portal_url": f"{B.APP_URL}/facility.html?f={f['portal_token']}" if f.get("portal_token") else ""} for f in facs]}

    @app.post("/api/biz/facilities/{fid}/portal")
    async def biz_facility_portal(fid: str, authorization: str = Header(default="")):
        """Makes (or replaces) the facility's private request link. Replacing it turns the old link off."""
        user = await B.current_user(authorization)
        if not B._uuid_ok(fid):
            raise HTTPException(status_code=404, detail="Not found.")
        token = secrets.token_urlsafe(16)
        rows = await B._db("PATCH", f"biz_facilities?id=eq.{fid}&owner_id=eq.{user['id']}", {"portal_token": token}, prefer="return=representation")
        if not rows:
            raise HTTPException(status_code=404, detail="Not found.")
        return {"portal_url": f"{B.APP_URL}/facility.html?f={token}"}

    @app.post("/api/biz/applicants/{aid}/approve")
    async def biz_approve(aid: str, req: ApproveRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(aid):
            raise HTTPException(status_code=404, detail="Not found.")
        rows = await B._db("GET", f"biz_applicants?id=eq.{aid}&owner_id=eq.{user['id']}&status=eq.new&select=*")
        if not rows:
            raise HTTPException(status_code=404, detail="That application isn't waiting anymore.")
        ap = rows[0]
        plan = await B.plan_of(user)
        if not plan["business"]:
            count = len(await B._db("GET", f"biz_staff?owner_id=eq.{user['id']}&active=eq.true&select=id"))
            if count >= B.TRIAL_STAFF:
                raise HTTPException(status_code=402, detail=f"The free trial includes {B.TRIAL_STAFF} staff. Upgrade to All Access Business to add more nurses.")
        pin = req.pin or f"{secrets.randbelow(9000) + 1000}"
        staff = await B._db("POST", "biz_staff", {"owner_id": user["id"], "name": ap["name"], "phone": ap["phone"], "email": ap["email"],
                                                  "role": ap["role"], "pin_hash": B.pin_hash(user["id"], pin), "hourly_rate": req.hourly_rate,
                                                  "alert_key": secrets.token_hex(16), "travel_miles": ap.get("travel_miles") or 25,
                                                  **(await P.zip_fields(ap.get("zip") or ""))}, prefer="return=representation")
        sid = staff[0]["id"]
        creds = [{"owner_id": user["id"], "staff_id": sid, "kind": d.get("kind"), "number": d.get("number") or "", "state": d.get("state") or "",
                  "expires_on": N._date_or_none(d.get("expires_on") or ""), "photo": d.get("photo") or None, "verified_on": None,
                  "verified_how": ""} for d in (ap.get("docs") or []) if d.get("kind") in (await P.rules_for(user["id"]))["kinds"]]
        if creds:
            await B._db("POST", "biz_credentials", creds)
        await B._db("PATCH", f"biz_applicants?id=eq.{aid}", {"status": "approved", "staff_id": sid})
        acct = await B.account_for(user)
        if ap.get("email"):
            asyncio.create_task(B._ctx["send_email"](ap["email"], f"You're approved at {acct.get('business_name') or 'the agency'}",
                f"Hi {ap['name'].split()[0]},\n\nWelcome aboard! You can now pick up shifts.\n\n"
                f"Your clock-in PIN: {pin}\nYour time clock: {B.APP_URL}/clock.html?k={acct.get('clock_token', '')}\n\n"
                "Save that link on your phone's home screen. Use it to clock in and out, and to see open shifts.\n"
                "When a shift you qualify for opens, we'll email you a link: tap it to take the shift.\n\n"
                f"{acct.get('business_name') or ''}"))
        return {"ok": True, "staff_id": sid, "pin": pin}

    @app.post("/api/biz/applicants/{aid}/decline")
    async def biz_decline(aid: str, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(aid):
            raise HTTPException(status_code=404, detail="Not found.")
        await B._db("PATCH", f"biz_applicants?id=eq.{aid}&owner_id=eq.{user['id']}", {"status": "declined"})
        return {"ok": True}

    @app.post("/api/biz/shifts/alert")
    async def biz_alert_open(authorization: str = Header(default="")):
        """Sends alerts for the agency's open shifts in the next 14 days that haven't been sent yet."""
        user = await B.current_user(authorization)
        now = datetime.now(timezone.utc)
        rows = await B._db("GET", f"biz_shifts?owner_id=eq.{user['id']}&status=eq.open&alerted_at=is.null"
                                  f"&starts_at=gte.{quote(now.isoformat(), safe='')}&starts_at=lt.{quote((now + timedelta(days=14)).isoformat(), safe='')}"
                                  "&select=*&limit=50")
        return {"shifts": len(rows), "nurses": await alert_nurses(user["id"], rows)}

    # ---------- nurses applying (public join link)

    async def _join_owner(token: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,40}", token or ""):
            raise HTTPException(status_code=404, detail="This link isn't valid.")
        rows = await B._db("GET", f"biz_accounts?join_token=eq.{token}&select=owner_id,business_name,email")
        if not rows:
            raise HTTPException(status_code=404, detail="This link isn't valid anymore. Ask the agency for a new one.")
        return rows[0]

    @app.get("/api/biz/join/{token}")
    async def biz_join_info(token: str, request: Request):
        B._limit(request, 30)
        acct = await _join_owner(token)
        rules = await P.rules_for(acct["owner_id"])
        return {"agency": acct.get("business_name") or "Our agency", "roles": list(rules["roles"]), "required": rules["roles"], "words": rules["words"]}

    @app.post("/api/biz/join/{token}")
    async def biz_join_apply(token: str, req: ApplyRequest, request: Request):
        B._limit(request, 5)
        acct = await _join_owner(token)
        owner = acct["owner_id"]
        rules = await P.rules_for(owner)
        if req.role not in rules["roles"]:
            raise HTTPException(status_code=400, detail="Pick your job.")
        email = req.email.strip().lower()
        if not _email_ok(email):
            raise HTTPException(status_code=400, detail="Check your email address.")
        dup = await B._db("GET", f"biz_applicants?owner_id=eq.{owner}&email=eq.{quote(email, safe='')}&status=eq.new&select=id")
        if dup:
            raise HTTPException(status_code=409, detail="You already applied. The agency will email you once they review it.")
        docs = []
        for d in req.docs:
            if d.kind not in rules["kinds"]:
                continue
            row = {"kind": d.kind, "number": d.number.strip(), "state": d.state.strip().upper(), "expires_on": N._date_or_none(d.expires_on) or ""}
            if d.photo:
                row["photo"] = await T.upload_photo(owner, d.photo, "applicants")
            docs.append(row)
        await B._db("POST", "biz_applicants", {"owner_id": owner, "name": req.name.strip(), "email": email, "phone": req.phone.strip(),
                                               "zip": req.zip, "travel_miles": req.travel_miles,
                                               "role": req.role, "docs": docs, "note": req.note.strip()})
        if acct.get("email"):
            asyncio.create_task(B._ctx["send_email"](acct["email"], f"New {rules['words']['worker']} application: {req.name.strip()} ({req.role})",
                f"{req.name.strip()} applied as a {req.role}.\nEmail: {email}\nPhone: {req.phone.strip() or '-'}\n"
                f"Lives in ZIP {req.zip}, will travel up to {req.travel_miles} miles\n"
                f"Documents: {', '.join(d['kind'] for d in docs) or 'none'}\n\n"
                "Check their documents (for nurses, look up the license with the state board of nursing), then approve them in the Staffing tab:\n"
                f"{B.APP_URL}"))
        return {"ok": True}

    # ---------- facilities (public portal link)

    async def _portal(token: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,40}", token or ""):
            raise HTTPException(status_code=404, detail="This link isn't valid.")
        rows = await B._db("GET", f"biz_facilities?portal_token=eq.{token}&active=eq.true&select=id,owner_id,name,contact_name")
        if not rows:
            raise HTTPException(status_code=404, detail="This link isn't valid anymore. Ask your staffing agency for a new one.")
        return rows[0]

    @app.get("/api/biz/portal/{token}")
    async def biz_portal(token: str, request: Request):
        B._limit(request, 40)
        fac = await _portal(token)
        acct = await _account(fac["owner_id"])
        tz = await _tz(fac["owner_id"])
        since = datetime.now(timezone.utc) - timedelta(days=1)
        rows = await B._db("GET", f"biz_shifts?facility_id=eq.{fac['id']}&status=neq.cancelled&starts_at=gte.{quote(since.isoformat(), safe='')}"
                                  "&select=id,role,starts_at,ends_at,note,status,staff_id,requested_by&order=starts_at&limit=200")
        ids = ",".join({r["staff_id"] for r in rows if r.get("staff_id")})
        names = {s["id"]: s["name"] for s in await B._db("GET", f"biz_staff?id=in.({ids})&select=id,name")} if ids else {}
        shifts = []
        for r in rows:
            n = names.get(r.get("staff_id")) or ""
            parts = n.split()
            shifts.append({"id": r["id"], "role": r["role"], "starts_at": r["starts_at"], "ends_at": r["ends_at"], "note": r.get("note") or "",
                           "status": r["status"], "nurse": (parts[0] + (f" {parts[-1][0]}." if len(parts) > 1 else "")) if parts else ""})
        rules = await P.rules_for(fac["owner_id"])
        return {"facility": fac["name"], "agency": acct.get("business_name") or "Your staffing agency", "agency_phone": acct.get("phone") or "",
                "timezone": str(tz), "shifts": shifts, "roles": list(rules["roles"]), "words": rules["words"]}

    @app.post("/api/biz/portal/{token}/request")
    async def biz_portal_request(token: str, req: PortalShiftRequest, request: Request):
        B._limit(request, 10)
        fac = await _portal(token)
        owner = fac["owner_id"]
        if req.role not in (await P.rules_for(owner))["roles"]:
            raise HTTPException(status_code=400, detail="Pick a job title.")
        rows = await _open_shifts(owner, fac["id"], req.role, req.starts_at, req.ends_at, req.note, req.count, "facility")
        acct = await _account(owner)
        tz = await _tz(owner)
        nurses = await alert_nurses(owner, rows)
        if acct.get("email"):
            asyncio.create_task(B._ctx["send_email"](acct["email"], f"{fac['name']} requested {req.count} {req.role} shift{'s' if req.count > 1 else ''}",
                f"{fac['name']} requested {req.count} {req.role} for {_when(rows[0]['starts_at'], tz)}."
                + (f"\nNote: {req.note.strip()}" if req.note.strip() else "") +
                f"\n\nWe emailed {nurses} qualified {(await P.rules_for(owner))['words']['worker' if nurses == 1 else 'workers']}. The shift is on your board as open until someone claims it.\n\n{B.APP_URL}"))
        return {"ok": True, "requested": len(rows), "nurses_alerted": nurses}

    @app.post("/api/biz/portal/{token}/shifts/{shid}/cancel")
    async def biz_portal_cancel(token: str, shid: str, request: Request):
        B._limit(request, 10)
        fac = await _portal(token)
        if not B._uuid_ok(shid):
            raise HTTPException(status_code=404, detail="Not found.")
        rows = await B._db("PATCH", f"biz_shifts?id=eq.{shid}&facility_id=eq.{fac['id']}&status=eq.open", {"status": "cancelled"}, prefer="return=representation")
        if not rows:
            raise HTTPException(status_code=409, detail="A nurse already took this shift. Call your agency to change it.")
        acct = await _account(fac["owner_id"])
        if acct.get("email"):
            tz = await _tz(fac["owner_id"])
            asyncio.create_task(B._ctx["send_email"](acct["email"], f"{fac['name']} cancelled an open shift",
                                                     f"{fac['name']} cancelled the open {rows[0]['role']} shift on {_when(rows[0]['starts_at'], tz)}.\n\n{B.APP_URL}"))
        return {"ok": True}

    # ---------- one-tap claim from an alert email

    @app.post("/api/biz/alert-claim")
    async def biz_alert_claim(req: AlertClaimRequest, request: Request):
        B._limit(request, 10)
        staff = await B._db("GET", f"biz_staff?id=eq.{req.staff_id}&active=eq.true&select=id,owner_id,name,role,alert_key")
        if not staff or not staff[0].get("alert_key") or not secrets.compare_digest(staff[0]["alert_key"], req.key):
            raise HTTPException(status_code=403, detail="This link isn't valid. Open your time clock to see open shifts.")
        person, owner = staff[0], staff[0]["owner_id"]
        shift = await B._db("GET", f"biz_shifts?id=eq.{req.shift_id}&owner_id=eq.{owner}&select=*")
        if not shift or shift[0]["status"] != "open":
            raise HTTPException(status_code=409, detail="Someone already took that shift. Watch your email for the next one.")
        if shift[0]["role"] != person.get("role"):
            raise HTTPException(status_code=400, detail=f"This shift is for: {shift[0]['role']}.")
        creds = await B._db("GET", f"biz_credentials?staff_id=eq.{person['id']}&select=kind,expires_on")
        gaps = N.credential_gaps(shift[0]["role"], creds, B._ts(shift[0]["starts_at"]).date(), (await P.rules_for(owner))["roles"])
        if gaps:
            raise HTTPException(status_code=400, detail="You can't take this shift yet. Missing or expired: " + ", ".join(gaps) + ". Send your agency the update.")
        rows = await B._db("PATCH", f"biz_shifts?id=eq.{req.shift_id}&status=eq.open",
                           {"staff_id": person["id"], "status": "filled", "claimed_at": datetime.now(timezone.utc).isoformat()}, prefer="return=representation")
        if not rows:
            raise HTTPException(status_code=409, detail="Someone already took that shift. Watch your email for the next one.")
        tz = await _tz(owner)
        fac = (await B._db("GET", f"biz_facilities?id=eq.{rows[0]['facility_id']}&select=name,address,email")) if rows[0].get("facility_id") else []
        fac = fac[0] if fac else {}
        when = _when(rows[0]["starts_at"], tz)
        acct = await _account(owner)
        if acct.get("email"):
            asyncio.create_task(B._ctx["send_email"](acct["email"], f"Shift claimed: {person['name']} at {fac.get('name', '')}",
                                                     f"{person['name']} ({rows[0]['role']}) claimed the {fac.get('name', '')} shift starting {when}.\n\n{B.APP_URL}"))
        return {"ok": True, "facility": fac.get("name", ""), "address": fac.get("address", ""), "when": when, "role": rows[0]["role"]}
