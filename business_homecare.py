"""CashCow Business: home care module (non-medical: companion care, personal care, sitters, respite).

Clients with care tasks and a family contact, visits scheduled to caregivers (or posted open for
caregivers to claim on the time clock page), check-in and check-out at the client's home with
location, tasks done and a visit note emailed to the family, and family invoices from visit hours.
Not for Medicare/Medicaid or insurance-billing agencies: no diagnoses or medical records are stored.
"""

import asyncio
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

import business as B

CARE_TASKS = ["Companionship", "Meal preparation", "Light housekeeping", "Laundry", "Bathing help", "Dressing help",
              "Toileting help", "Medication reminders", "Errands and shopping", "Rides to appointments", "Walks and exercise",
              "Respite for family"]
ROLE = "Caregiver"


class ClientRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    address: str = Field(default="", max_length=300)
    phone: str = Field(default="", max_length=30)
    family_name: str = Field(default="", max_length=120)
    family_email: str = Field(default="", max_length=120)
    family_phone: str = Field(default="", max_length=30)
    tasks: list[str] = Field(default_factory=list, max_length=30)
    notes: str = Field(default="", max_length=1000)
    hourly_rate: int = Field(default=0, ge=0, le=100_000)
    preferred_staff_id: str = Field(default="", max_length=36)
    active: bool = True


class VisitRequest(BaseModel):
    client_id: str = Field(..., min_length=36, max_length=36)
    staff_id: str = Field(default="", max_length=36)
    starts_at: str = Field(..., max_length=40)
    ends_at: str = Field(..., max_length=40)
    repeat_weeks: int = Field(default=0, ge=0, le=12)
    note: str = Field(default="", max_length=200)


class FamilyInvoice(BaseModel):
    start: str = Field(..., max_length=10)
    end: str = Field(..., max_length=10)


class VisitAction(BaseModel):
    staff_id: str = Field(..., min_length=36, max_length=36)
    pin: str = Field(..., pattern=r"^\d{4,6}$")
    shift_id: str = Field(default="", max_length=36)
    action: str = Field(default="list", pattern="^(list|in|out)$")
    lat: float | None = None
    lng: float | None = None
    tasks_done: list[int] = Field(default_factory=list, max_length=30)
    note: str = Field(default="", max_length=2000)


def _clean_client(req: ClientRequest, owner_id: str) -> dict:
    tasks = [t.strip()[:80] for t in req.tasks if t.strip()][:30]
    return {"name": req.name.strip(), "address": req.address.strip(), "phone": req.phone.strip(), "family_name": req.family_name.strip(),
            "family_email": req.family_email.strip().lower(), "family_phone": req.family_phone.strip(), "tasks": tasks,
            "notes": req.notes.strip(), "hourly_rate": req.hourly_rate,
            "preferred_staff_id": req.preferred_staff_id if B._uuid_ok(req.preferred_staff_id) else None, "active": req.active}


async def _busy(staff_id: str, a: datetime, b: datetime, skip: str = "") -> bool:
    rows = await B._db("GET", f"biz_shifts?staff_id=eq.{staff_id}&status=eq.filled&starts_at=lt.{quote(b.isoformat(), safe='')}"
                              f"&ends_at=gt.{quote(a.isoformat(), safe='')}&select=id")
    return any(r["id"] != skip for r in rows)


async def _clock_person(token: str, staff_id: str, pin: str) -> tuple:
    rows = await B._db("GET", f"biz_accounts?clock_token=eq.{token}&select=owner_id,business_name,email,timezone") if re.fullmatch(r"[0-9a-f]{32}", token or "") else []
    if not rows:
        raise HTTPException(status_code=404, detail="This clock link isn't valid.")
    acct = rows[0]
    staff = await B._db("GET", f"biz_staff?id=eq.{staff_id}&owner_id=eq.{acct['owner_id']}&active=eq.true&select=id,name,role,pin_hash")
    if not staff or not secrets.compare_digest(staff[0]["pin_hash"], B.pin_hash(acct["owner_id"], pin)):
        raise HTTPException(status_code=403, detail="That PIN isn't right.")
    return acct, staff[0]


def register(app, *, logger):

    @app.get("/api/biz/homecare")
    async def biz_homecare(authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        clients = await B._db("GET", f"biz_care_clients?owner_id=eq.{user['id']}&select=*&order=name")
        now = datetime.now(timezone.utc)
        visits = await B._db("GET", f"biz_shifts?owner_id=eq.{user['id']}&client_id=not.is.null&status=neq.cancelled"
                                    f"&starts_at=gte.{quote((now - timedelta(hours=12)).isoformat(), safe='')}"
                                    f"&starts_at=lt.{quote((now + timedelta(days=14)).isoformat(), safe='')}&select=*&order=starts_at")
        logs = await B._db("GET", f"biz_visits?owner_id=eq.{user['id']}&in_at=gte.{quote((now - timedelta(days=14)).isoformat(), safe='')}"
                                  "&select=*&order=in_at.desc&limit=200")
        done = {l["shift_id"]: l for l in logs}
        for v in visits:
            log = done.get(v["id"])
            v["checked_in_at"] = log["in_at"] if log else None
            v["checked_out_at"] = log["out_at"] if log else None
        return {"clients": clients, "visits": visits, "logs": logs, "tasks": CARE_TASKS}

    @app.post("/api/biz/care-clients")
    async def biz_add_client(req: ClientRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        rows = await B._db("POST", "biz_care_clients", {"owner_id": user["id"], **_clean_client(req, user["id"])}, prefer="return=representation")
        if req.family_email.strip():
            await B.save_customer(user["id"], req.family_name.strip() or f"Family of {req.name.strip()}", req.family_email.strip(),
                                  req.family_phone.strip(), "", "homecare")
        return {"client": rows[0]}

    @app.post("/api/biz/care-clients/{cid}")
    async def biz_update_client(cid: str, req: ClientRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(cid):
            raise HTTPException(status_code=404, detail="Not found.")
        await B._db("PATCH", f"biz_care_clients?id=eq.{cid}&owner_id=eq.{user['id']}", _clean_client(req, user["id"]))
        return {"ok": True}

    @app.post("/api/biz/visits")
    async def biz_add_visits(req: VisitRequest, authorization: str = Header(default="")):
        """Schedules a visit (repeating weekly if asked), to a caregiver or open for caregivers to claim."""
        user = await B.current_user(authorization)
        client = await B._db("GET", f"biz_care_clients?id=eq.{req.client_id}&owner_id=eq.{user['id']}&select=id")
        if not client:
            raise HTTPException(status_code=404, detail="Pick a client.")
        if req.staff_id:
            staff = await B._db("GET", f"biz_staff?id=eq.{req.staff_id}&owner_id=eq.{user['id']}&active=eq.true&select=id")
            if not staff:
                raise HTTPException(status_code=404, detail="Pick a caregiver.")
        try:
            a, b = B._ts(req.starts_at), B._ts(req.ends_at)
        except ValueError:
            raise HTTPException(status_code=400, detail="Pick the start and end.")
        if b <= a or b - a > timedelta(hours=24):
            raise HTTPException(status_code=400, detail="The visit must end after it starts (24 hours at most).")
        rows, clashes = [], 0
        for w in range(req.repeat_weeks + 1):
            sa, sb = a + timedelta(weeks=w), b + timedelta(weeks=w)
            staff_id = req.staff_id or None
            if staff_id and await _busy(staff_id, sa, sb):
                staff_id, clashes = None, clashes + 1
            rows.append({"owner_id": user["id"], "client_id": req.client_id, "staff_id": staff_id, "role": ROLE,
                         "starts_at": sa.isoformat(), "ends_at": sb.isoformat(), "note": req.note.strip(),
                         "status": "filled" if staff_id else "open"})
        await B._db("POST", "biz_shifts", rows)
        return {"scheduled": len(rows), "left_open_because_busy": clashes}

    @app.get("/api/biz/visits/match")
    async def biz_match(shift_id: str, authorization: str = Header(default="")):
        """Caregivers free for this visit: the client's preferred caregiver first, then whoever has visited them, then everyone free."""
        user = await B.current_user(authorization)
        if not B._uuid_ok(shift_id):
            raise HTTPException(status_code=404, detail="Not found.")
        shift = await B._db("GET", f"biz_shifts?id=eq.{shift_id}&owner_id=eq.{user['id']}&select=*")
        if not shift:
            raise HTTPException(status_code=404, detail="Not found.")
        s = shift[0]
        client = (await B._db("GET", f"biz_care_clients?id=eq.{s['client_id']}&select=preferred_staff_id")) or [{}]
        past = {v["staff_id"] for v in await B._db("GET", f"biz_visits?client_id=eq.{s['client_id']}&select=staff_id&limit=200")}
        staff = await B._db("GET", f"biz_staff?owner_id=eq.{user['id']}&active=eq.true&select=id,name,role")
        a, b = B._ts(s["starts_at"]), B._ts(s["ends_at"])
        out = []
        for p in staff:
            free = not await _busy(p["id"], a, b, skip=shift_id)
            score = (0 if p["id"] == client[0].get("preferred_staff_id") else 1 if p["id"] in past else 2)
            out.append({"id": p["id"], "name": p["name"], "role": p.get("role") or "", "free": free,
                        "why": "Preferred" if score == 0 else "Has visited before" if score == 1 else ""})
        out.sort(key=lambda x: (not x["free"], 0 if x["why"] == "Preferred" else 1 if x["why"] else 2, x["name"]))
        return {"caregivers": out}

    @app.post("/api/biz/care-clients/{cid}/invoice")
    async def biz_bill_family(cid: str, req: FamilyInvoice, authorization: str = Header(default="")):
        """Draft invoice to the family from checked-out, unbilled visits in the date range (actual visit hours)."""
        user = await B.current_user(authorization)
        if not B._uuid_ok(cid) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", req.start) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", req.end):
            raise HTTPException(status_code=400, detail="Pick the dates.")
        client = await B._db("GET", f"biz_care_clients?id=eq.{cid}&owner_id=eq.{user['id']}&select=*")
        if not client:
            raise HTTPException(status_code=404, detail="Not found.")
        c = client[0]
        end = (date.fromisoformat(req.end) + timedelta(days=1)).isoformat()
        logs = await B._db("GET", f"biz_visits?client_id=eq.{cid}&billed=eq.false&out_at=not.is.null&in_at=gte.{req.start}&in_at=lt.{end}"
                                  "&select=*&order=in_at")
        if not logs:
            raise HTTPException(status_code=400, detail="No finished, unbilled visits for this client in those dates.")
        staff = {s["id"]: s["name"] for s in await B._db("GET", f"biz_staff?owner_id=eq.{user['id']}&select=id,name")}
        items = []
        for l in logs:
            hours = round((B._ts(l["out_at"]) - B._ts(l["in_at"])).total_seconds() / 3600, 2)
            items.append({"desc": f"Care visit · {staff.get(l['staff_id'], 'Caregiver')} · {B._ts(l['in_at']).strftime('%b %d')}",
                          "qty": hours, "price": int(c.get("hourly_rate") or 0)})
        sub, tax, total = B.totals(items, 0)
        payer = c.get("family_name") or f"Family of {c['name']}"
        cust = await B.save_customer(user["id"], payer, c.get("family_email") or "", c.get("family_phone") or "", "", "homecare")
        existing = await B._db("GET", f"biz_documents?owner_id=eq.{user['id']}&kind=eq.invoice&select=id&limit=10000")
        rows = await B._db("POST", "biz_documents", {
            "owner_id": user["id"], "customer_id": cust, "kind": "invoice", "number": f"INV-{1001 + len(existing)}", "status": "draft",
            "customer_name": payer, "customer_email": c.get("family_email") or "", "customer_phone": c.get("family_phone") or "",
            "customer_address": "", "items": items, "tax_rate": 0, "subtotal": sub, "tax": tax, "total": total,
            "notes": f"Care for {c['name']}, {req.start} to {req.end}. Hours are from caregiver check-in and check-out.",
            "due_date": (date.today() + timedelta(days=14)).isoformat(), "public_token": secrets.token_urlsafe(18)}, prefer="return=representation")
        await B._db("PATCH", f"biz_visits?id=in.({','.join(l['id'] for l in logs)})", {"billed": True})
        return {"document": rows[0], "visits": len(logs)}

    # ---- caregivers, from the time clock page (with their PIN)

    @app.post("/api/biz/clock/{token}/visits")
    async def biz_clock_visits(token: str, req: VisitAction, request: Request):
        B._limit(request, 20)
        acct, person = await _clock_person(token, req.staff_id, req.pin)
        owner = acct["owner_id"]
        now = datetime.now(timezone.utc)
        if req.action in ("in", "out"):
            if not B._uuid_ok(req.shift_id):
                raise HTTPException(status_code=404, detail="Pick the visit.")
            shift = await B._db("GET", f"biz_shifts?id=eq.{req.shift_id}&owner_id=eq.{owner}&staff_id=eq.{person['id']}&select=*")
            if not shift or not shift[0].get("client_id"):
                raise HTTPException(status_code=404, detail="That visit isn't yours.")
            s = shift[0]
            log = await B._db("GET", f"biz_visits?shift_id=eq.{s['id']}&select=*")
            ok_loc = req.lat is not None and req.lng is not None and -90 <= req.lat <= 90 and -180 <= req.lng <= 180
            if req.action == "in":
                if log:
                    raise HTTPException(status_code=400, detail="You already checked in to this visit.")
                if B._ts(s["starts_at"]) - now > timedelta(hours=2):
                    raise HTTPException(status_code=400, detail="It's too early to check in to this visit.")
                await B._db("POST", "biz_visits", {"owner_id": owner, "shift_id": s["id"], "client_id": s["client_id"], "staff_id": person["id"],
                                                   "in_at": now.isoformat(), "in_lat": req.lat if ok_loc else None, "in_lng": req.lng if ok_loc else None})
            else:
                if not log or log[0].get("out_at"):
                    raise HTTPException(status_code=400, detail="Check in first.")
                client = (await B._db("GET", f"biz_care_clients?id=eq.{s['client_id']}&select=*")) or [{}]
                c = client[0]
                tasks = c.get("tasks") or []
                done = [tasks[i] for i in sorted(set(req.tasks_done)) if 0 <= i < len(tasks)]
                await B._db("PATCH", f"biz_visits?id=eq.{log[0]['id']}", {"out_at": now.isoformat(), "out_lat": req.lat if ok_loc else None,
                                                                         "out_lng": req.lng if ok_loc else None, "tasks_done": done, "note": req.note.strip()})
                if c.get("family_email"):
                    from zoneinfo import ZoneInfo
                    try:
                        tz = ZoneInfo(acct.get("timezone") or "America/Chicago")
                    except Exception:
                        tz = ZoneInfo("America/Chicago")
                    tz_note = ""
                    start = B._ts(log[0]["in_at"]).astimezone(tz)
                    now = now.astimezone(tz)
                    lines = [f"Hi {c.get('family_name') or 'there'},", "",
                             f"{person['name']} visited {c['name']} today from {start.strftime('%-I:%M %p')} to {now.strftime('%-I:%M %p')}.", ""]
                    if done:
                        lines += ["Done today:"] + [f"- {t}" for t in done] + [""]
                    if req.note.strip():
                        lines += [f"Note from {person['name']}: {req.note.strip()}", ""]
                    lines += [f"Thank you,", acct.get("business_name") or "Your care team"]
                    asyncio.create_task(B._ctx["send_email"](c["family_email"], f"Visit update for {c['name']}", "\n".join(lines)))
                    await B._db("PATCH", f"biz_visits?id=eq.{log[0]['id']}", {"family_notified": True})
        # The caregiver's visits from earlier today through the next 7 days.
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=14)
        shifts = await B._db("GET", f"biz_shifts?owner_id=eq.{owner}&staff_id=eq.{person['id']}&client_id=not.is.null&status=eq.filled"
                                    f"&ends_at=gte.{quote(start.isoformat(), safe='')}&starts_at=lt.{quote((now + timedelta(days=7)).isoformat(), safe='')}"
                                    "&select=id,client_id,starts_at,ends_at,note&order=starts_at")
        clients = {c["id"]: c for c in await B._db("GET", f"biz_care_clients?owner_id=eq.{owner}&select=id,name,address,phone,tasks,notes")}
        logs = {l["shift_id"]: l for l in await B._db("GET", f"biz_visits?staff_id=eq.{person['id']}&in_at=gte.{quote((start - timedelta(days=1)).isoformat(), safe='')}&select=shift_id,in_at,out_at")}
        out = []
        for s in shifts:
            c = clients.get(s["client_id"]) or {}
            log = logs.get(s["id"]) or {}
            if log.get("out_at") and B._ts(log["out_at"]) < now - timedelta(hours=6):
                continue
            out.append({**s, "client": c.get("name", ""), "address": c.get("address", ""), "phone": c.get("phone", ""),
                        "tasks": c.get("tasks") or [], "client_notes": c.get("notes", ""),
                        "checked_in_at": log.get("in_at"), "checked_out_at": log.get("out_at")})
        return {"visits": out}
