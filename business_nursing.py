"""CashCow Business: nurse staffing module.

Nurse credentials with expiry alerts, facility clients with hourly bill rates, an open-shift board that
nurses claim from the time clock page (only with current credentials), and facility invoices built
from filled shifts. Same server, sign-in and tables as business.py; routes under /api/biz/.
No patient information is stored here.
"""

import asyncio
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

import business as B
import business_tools as T
import staffing_profiles as P

ROLES = ["RN", "LPN", "CNA"]
CREDENTIAL_KINDS = ["RN license", "LPN license", "CNA certificate", "CPR / BLS", "TB test", "Background check", "Drug screen",
                    "Covid / flu vaccine", "ACLS", "Other"]
# What a nurse needs (current, not expired) to claim a shift for each role.
REQUIRED = {
    "RN": ["RN license", "CPR / BLS", "TB test"],
    "LPN": ["LPN license", "CPR / BLS", "TB test"],
    "CNA": ["CNA certificate", "CPR / BLS", "TB test"],
}
ALERT_DAYS = 30


class IndustryRequest(BaseModel):
    industry: str = Field(default="", pattern="^(|nurse_staffing|home_care)$")
    timezone: str = Field(default="", max_length=60)


class CredentialRequest(BaseModel):
    staff_id: str = Field(..., min_length=36, max_length=36)
    kind: str = Field(..., max_length=40)
    number: str = Field(default="", max_length=60)
    state: str = Field(default="", max_length=2)
    expires_on: str = Field(default="", max_length=10)
    verified_on: str = Field(default="", max_length=10)
    verified_how: str = Field(default="", max_length=120)
    photo: str = Field(default="", max_length=T.MAX_PHOTO)


class FacilityRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    address: str = Field(default="", max_length=300)
    zip: str = Field(default="", max_length=10)
    contact_name: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=120)
    phone: str = Field(default="", max_length=30)
    rates: dict = Field(default_factory=dict)
    notes: str = Field(default="", max_length=1000)
    active: bool = True


class OpenShiftRequest(BaseModel):
    facility_id: str = Field(..., min_length=36, max_length=36)
    role: str = Field(..., min_length=1, max_length=40)
    starts_at: str = Field(..., max_length=40)
    ends_at: str = Field(..., max_length=40)
    note: str = Field(default="", max_length=200)
    count: int = Field(default=1, ge=1, le=20)


class AssignRequest(BaseModel):
    staff_id: str = Field(default="", max_length=36)


class InvoiceRequest(BaseModel):
    start: str = Field(..., max_length=10)
    end: str = Field(..., max_length=10)


class StaffingTypeRequest(BaseModel):
    profile: str = Field(..., max_length=20)
    custom_roles: dict = Field(default_factory=dict)


class ClaimRequest(BaseModel):
    staff_id: str = Field(..., min_length=36, max_length=36)
    pin: str = Field(..., pattern=r"^\d{4,6}$")
    shift_id: str = Field(default="", max_length=36)


def _date_or_none(v: str):
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v or "") else None


def credential_gaps(role: str, creds: list, on: date, required: dict | None = None) -> list:
    """Which required credentials are missing or expired on that day (required: the agency's role rules)."""
    gaps = []
    for kind in (required if required is not None else REQUIRED).get(role, []):
        ok = [c for c in creds if c["kind"] == kind and (not c.get("expires_on") or date.fromisoformat(c["expires_on"]) >= on)]
        if not ok:
            gaps.append(kind)
    return gaps


async def _clock_staff(token: str, staff_id: str, pin: str) -> tuple:
    rows = await B._db("GET", f"biz_accounts?clock_token=eq.{token}&select=owner_id") if re.fullmatch(r"[0-9a-f]{32}", token or "") else []
    if not rows:
        raise HTTPException(status_code=404, detail="This clock link isn't valid.")
    owner = rows[0]["owner_id"]
    staff = await B._db("GET", f"biz_staff?id=eq.{staff_id}&owner_id=eq.{owner}&active=eq.true&select=id,name,role,pin_hash")
    if not staff or not secrets.compare_digest(staff[0]["pin_hash"], B.pin_hash(owner, pin)):
        raise HTTPException(status_code=403, detail="That PIN isn't right.")
    return owner, staff[0]


async def alert_loop():
    """Once a day: email each agency the credentials that expire within 30 days (or already have)."""
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            soon = (date.today() + timedelta(days=ALERT_DAYS)).isoformat()
            since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
            rows = await B._db("GET", f"biz_credentials?expires_on=lte.{soon}&or=(last_alert_at.is.null,last_alert_at.lt.{quote(since, safe='')})"
                                      "&select=id,owner_id,staff_id,kind,expires_on&limit=500")
            by_owner = {}
            for r in rows:
                by_owner.setdefault(r["owner_id"], []).append(r)
            for owner, creds in by_owner.items():
                acct = (await B._db("GET", f"biz_accounts?owner_id=eq.{owner}&select=email,business_name")) or [{}]
                staff = {s["id"]: s["name"] for s in await B._db("GET", f"biz_staff?owner_id=eq.{owner}&select=id,name")}
                if acct[0].get("email"):
                    lines = [f"- {staff.get(c['staff_id'], '?')}: {c['kind']} {'EXPIRED' if c['expires_on'] < date.today().isoformat() else 'expires'} {c['expires_on']}"
                             for c in sorted(creds, key=lambda c: c["expires_on"])]
                    await B._ctx["send_email"](acct[0]["email"], f"{len(creds)} nurse credential(s) expiring soon",
                                               "These credentials expire within 30 days (or already have). Nurses can't claim shifts "
                                               "while a required one is expired.\n\n" + "\n".join(lines) + f"\n\n{B.APP_URL}")
                ids = ",".join(c["id"] for c in creds)
                await B._db("PATCH", f"biz_credentials?id=in.({ids})", {"last_alert_at": datetime.now(timezone.utc).isoformat()})
        except Exception as e:
            B._log().error("Credential alerts failed: %s", type(e).__name__)


def register(app, *, logger):
    on_event = getattr(app, "on_event", None)
    if on_event:
        @on_event("startup")
        async def _nursing_start():
            asyncio.create_task(alert_loop())

    @app.post("/api/biz/industry")
    async def biz_industry(req: IndustryRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        await B.account_for(user)
        values = {"industry": req.industry}
        if req.timezone:
            from zoneinfo import ZoneInfo
            try:
                ZoneInfo(req.timezone)
                values["timezone"] = req.timezone
            except Exception:
                raise HTTPException(status_code=400, detail="Pick a time zone from the list.")
        await B._db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", values)
        return {"ok": True}

    @app.get("/api/biz/staffing")
    async def biz_staffing(authorization: str = Header(default="")):
        """Everything the Staffing tab shows: credentials, facilities and the lists to pick from."""
        user = await B.current_user(authorization)
        creds = await B._db("GET", f"biz_credentials?owner_id=eq.{user['id']}&select=*&order=expires_on.asc.nullslast")
        links = await T.signed_urls([c.get("photo") for c in creds])
        today = date.today()
        for c in creds:
            c["photo_url"] = links.get(c.get("photo"))
            exp = date.fromisoformat(c["expires_on"]) if c.get("expires_on") else None
            c["state_of"] = "expired" if exp and exp < today else "soon" if exp and exp <= today + timedelta(days=ALERT_DAYS) else "ok"
        rules = await P.rules_for(user["id"])
        staff = await B._db("GET", f"biz_staff?owner_id=eq.{user['id']}&active=eq.true&select=id,name,role")
        ready = {}
        for s in staff:
            mine = [c for c in creds if c["staff_id"] == s["id"]]
            ready[s["id"]] = credential_gaps(s.get("role") or "", mine, today, rules["roles"]) if s.get("role") in rules["roles"] else []
        facilities = await B._db("GET", f"biz_facilities?owner_id=eq.{user['id']}&select=*&order=name")
        return {"credentials": creds, "facilities": facilities, "gaps": ready, "roles": list(rules["roles"]), "kinds": rules["kinds"],
                "required": rules["roles"], "profile": rules["profile"], "words": rules["words"], "custom": rules["custom"], "profiles": P.choices()}

    @app.post("/api/biz/staffing-type")
    async def biz_staffing_type(req: StaffingTypeRequest, authorization: str = Header(default="")):
        """The agency's staffing type (nurses, security, labor...) and its own job titles and documents."""
        user = await B.current_user(authorization)
        await B.account_for(user)
        if req.profile not in P.PROFILES:
            raise HTTPException(status_code=400, detail="Pick a type of staffing.")
        custom = P.clean_custom(req.custom_roles)
        if req.profile == "custom" and not custom:
            raise HTTPException(status_code=400, detail="Add at least one job title for Custom.")
        await B._db("PATCH", f"biz_accounts?owner_id=eq.{user['id']}", {"staffing_profile": req.profile, "custom_roles": custom})
        return P.build(req.profile, custom)

    @app.post("/api/biz/credentials")
    async def biz_add_credential(req: CredentialRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if req.kind not in (await P.rules_for(user["id"]))["kinds"]:
            raise HTTPException(status_code=400, detail="Pick the type of credential.")
        staff = await B._db("GET", f"biz_staff?id=eq.{req.staff_id}&owner_id=eq.{user['id']}&select=id")
        if not staff:
            raise HTTPException(status_code=404, detail="Not found.")
        row = {"owner_id": user["id"], "staff_id": req.staff_id, "kind": req.kind, "number": req.number.strip(),
               "state": req.state.strip().upper(), "expires_on": _date_or_none(req.expires_on), "verified_on": _date_or_none(req.verified_on),
               "verified_how": req.verified_how.strip()}
        if req.photo:
            row["photo"] = await T.upload_photo(user["id"], req.photo, "credentials")
        rows = await B._db("POST", "biz_credentials", row, prefer="return=representation")
        return {"credential": rows[0]}

    @app.post("/api/biz/credentials/{cid}/delete")
    async def biz_delete_credential(cid: str, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(cid):
            raise HTTPException(status_code=404, detail="Not found.")
        await B._db("DELETE", f"biz_credentials?id=eq.{cid}&owner_id=eq.{user['id']}")
        return {"ok": True}

    def _clean_rates(rates: dict, roles) -> dict:
        out = {}
        for r in roles:
            try:
                v = int(rates.get(r) or 0)
            except (TypeError, ValueError):
                v = 0
            if 0 < v <= 100_000:
                out[r] = v
        return out

    @app.post("/api/biz/facilities")
    async def biz_add_facility(req: FacilityRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        rows = await B._db("POST", "biz_facilities", {"owner_id": user["id"], "name": req.name.strip(), "address": req.address.strip(),
                                                      **(await P.zip_fields(req.zip or P.zip_from(req.address))),
                                                      "contact_name": req.contact_name.strip(), "email": req.email.strip().lower(),
                                                      "phone": req.phone.strip(), "rates": _clean_rates(req.rates, (await P.rules_for(user["id"]))["roles"]), "notes": req.notes.strip()},
                           prefer="return=representation")
        return {"facility": rows[0]}

    @app.post("/api/biz/facilities/{fid}")
    async def biz_update_facility(fid: str, req: FacilityRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(fid):
            raise HTTPException(status_code=404, detail="Not found.")
        await B._db("PATCH", f"biz_facilities?id=eq.{fid}&owner_id=eq.{user['id']}", {
            "name": req.name.strip(), "address": req.address.strip(), **(await P.zip_fields(req.zip or P.zip_from(req.address))),
            "contact_name": req.contact_name.strip(),
            "email": req.email.strip().lower(), "phone": req.phone.strip(), "rates": _clean_rates(req.rates, (await P.rules_for(user["id"]))["roles"]),
            "notes": req.notes.strip(), "active": req.active})
        return {"ok": True}

    @app.post("/api/biz/open-shifts")
    async def biz_post_open_shift(req: OpenShiftRequest, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        fac = await B._db("GET", f"biz_facilities?id=eq.{req.facility_id}&owner_id=eq.{user['id']}&select=id")
        if not fac:
            raise HTTPException(status_code=404, detail="Pick a facility.")
        if req.role not in (await P.rules_for(user["id"]))["roles"]:
            raise HTTPException(status_code=400, detail="Pick a job title.")
        try:
            a, b = B._ts(req.starts_at), B._ts(req.ends_at)
        except ValueError:
            raise HTTPException(status_code=400, detail="Pick the start and end.")
        if b <= a or b - a > timedelta(hours=24):
            raise HTTPException(status_code=400, detail="The shift must end after it starts (24 hours at most).")
        rows = [{"owner_id": user["id"], "facility_id": req.facility_id, "role": req.role, "starts_at": a.isoformat(),
                 "ends_at": b.isoformat(), "note": req.note.strip(), "status": "open", "staff_id": None} for _ in range(req.count)]
        saved = await B._db("POST", "biz_shifts", rows, prefer="return=representation")
        import business_connector as C
        asyncio.create_task(C.alert_nurses(user["id"], saved))     # email qualified nurses a claim link
        return {"posted": req.count}

    @app.get("/api/biz/open-shifts")
    async def biz_shift_board(authorization: str = Header(default=""), start: str = "", days: int = 14):
        user = await B.current_user(authorization)
        try:
            a = B._ts(start) if start else datetime.now(timezone.utc) - timedelta(hours=12)
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad start time.")
        b = a + timedelta(days=max(1, min(days, 31)))
        rows = await B._db("GET", f"biz_shifts?owner_id=eq.{user['id']}&facility_id=not.is.null&status=neq.cancelled"
                                  f"&starts_at=gte.{quote(a.isoformat(), safe='')}&starts_at=lt.{quote(b.isoformat(), safe='')}&select=*&order=starts_at")
        return {"shifts": rows}

    @app.post("/api/biz/shifts/{shid}/assign")
    async def biz_assign(shid: str, req: AssignRequest, authorization: str = Header(default="")):
        """Owner fills an open shift with a nurse (credentials are checked), or reopens it (staff_id empty)."""
        user = await B.current_user(authorization)
        if not B._uuid_ok(shid):
            raise HTTPException(status_code=404, detail="Not found.")
        shift = await B._db("GET", f"biz_shifts?id=eq.{shid}&owner_id=eq.{user['id']}&select=*")
        if not shift:
            raise HTTPException(status_code=404, detail="Not found.")
        if not req.staff_id:
            await B._db("PATCH", f"biz_shifts?id=eq.{shid}", {"staff_id": None, "status": "open", "claimed_at": None})
            return {"ok": True}
        staff = await B._db("GET", f"biz_staff?id=eq.{req.staff_id}&owner_id=eq.{user['id']}&select=id,role")
        if not staff:
            raise HTTPException(status_code=404, detail="Not found.")
        creds = await B._db("GET", f"biz_credentials?staff_id=eq.{req.staff_id}&select=kind,expires_on")
        gaps = credential_gaps(shift[0]["role"], creds, B._ts(shift[0]["starts_at"]).date(), (await P.rules_for(user["id"]))["roles"])
        if gaps:
            raise HTTPException(status_code=400, detail="Missing or expired: " + ", ".join(gaps))
        await B._db("PATCH", f"biz_shifts?id=eq.{shid}", {"staff_id": req.staff_id, "status": "filled", "claimed_at": datetime.now(timezone.utc).isoformat()})
        return {"ok": True}

    @app.post("/api/biz/shifts/{shid}/cancel")
    async def biz_cancel_shift(shid: str, authorization: str = Header(default="")):
        user = await B.current_user(authorization)
        if not B._uuid_ok(shid):
            raise HTTPException(status_code=404, detail="Not found.")
        await B._db("PATCH", f"biz_shifts?id=eq.{shid}&owner_id=eq.{user['id']}", {"status": "cancelled"})
        return {"ok": True}

    @app.post("/api/biz/facilities/{fid}/invoice")
    async def biz_bill_facility(fid: str, req: InvoiceRequest, authorization: str = Header(default="")):
        """Makes a draft invoice for the facility from its filled, unbilled shifts in the date range."""
        user = await B.current_user(authorization)
        if not B._uuid_ok(fid) or not _date_or_none(req.start) or not _date_or_none(req.end):
            raise HTTPException(status_code=400, detail="Pick the dates.")
        fac = await B._db("GET", f"biz_facilities?id=eq.{fid}&owner_id=eq.{user['id']}&select=*")
        if not fac:
            raise HTTPException(status_code=404, detail="Not found.")
        fac = fac[0]
        end = (date.fromisoformat(req.end) + timedelta(days=1)).isoformat()
        shifts = await B._db("GET", f"biz_shifts?owner_id=eq.{user['id']}&facility_id=eq.{fid}&status=eq.filled&billed=eq.false"
                                    f"&starts_at=gte.{req.start}&starts_at=lt.{end}&select=*&order=starts_at")
        if not shifts:
            raise HTTPException(status_code=400, detail="No filled, unbilled shifts for this facility in those dates.")
        staff = {s["id"]: s["name"] for s in await B._db("GET", f"biz_staff?owner_id=eq.{user['id']}&select=id,name")}
        items = []
        for s in shifts:
            a, b = B._ts(s["starts_at"]), B._ts(s["ends_at"])
            hours = round((b - a).total_seconds() / 3600, 2)
            rate = int((fac.get("rates") or {}).get(s["role"]) or 0)
            items.append({"desc": f"{s['role']} · {staff.get(s['staff_id'], 'Nurse')} · {a.strftime('%b %d')} shift", "qty": hours, "price": rate})
        sub, tax, total = B.totals(items, 0)
        cid = await B.save_customer(user["id"], fac["name"], fac.get("email") or "", fac.get("phone") or "", fac.get("address") or "", "facility")
        existing = await B._db("GET", f"biz_documents?owner_id=eq.{user['id']}&kind=eq.invoice&select=id&limit=10000")
        number = f"INV-{1001 + len(existing)}"
        rows = await B._db("POST", "biz_documents", {
            "owner_id": user["id"], "customer_id": cid, "kind": "invoice", "number": number, "status": "draft",
            "customer_name": fac["name"], "customer_email": fac.get("email") or "", "customer_phone": fac.get("phone") or "",
            "customer_address": fac.get("address") or "", "items": items, "tax_rate": 0, "subtotal": sub, "tax": tax, "total": total,
            "notes": f"Staffing services {req.start} to {req.end}. Hours are scheduled shift hours.",
            "due_date": (date.today() + timedelta(days=30)).isoformat(), "public_token": secrets.token_urlsafe(18)}, prefer="return=representation")
        ids = ",".join(s["id"] for s in shifts)
        await B._db("PATCH", f"biz_shifts?id=in.({ids})", {"billed": True})
        return {"document": rows[0], "shifts": len(shifts)}

    # ---- nurses, from the time clock page (with their PIN)

    @app.post("/api/biz/clock/{token}/open-shifts")
    async def biz_clock_open_shifts(token: str, req: ClaimRequest, request: Request):
        B._limit(request, 20)
        owner, person = await _clock_staff(token, req.staff_id, req.pin)
        now = datetime.now(timezone.utc)
        role = person.get("role") or ""
        rows = await B._db("GET", f"biz_shifts?owner_id=eq.{owner}&status=eq.open&role=eq.{quote(role, safe='')}"
                                  f"&starts_at=gte.{quote(now.isoformat(), safe='')}&select=id,facility_id,client_id,role,starts_at,ends_at,note&order=starts_at&limit=50")
        facs = {f["id"]: f for f in await B._db("GET", f"biz_facilities?owner_id=eq.{owner}&select=id,name,address")}
        clients = {c["id"]: c for c in await B._db("GET", f"biz_care_clients?owner_id=eq.{owner}&select=id,name,address")}
        creds = await B._db("GET", f"biz_credentials?staff_id=eq.{person['id']}&select=kind,expires_on")
        rules = (await P.rules_for(owner))["roles"]
        for r in rows:
            f = facs.get(r["facility_id"]) or {}
            r["facility"] = f.get("name", "")
            r["address"] = f.get("address", "")
            if r.get("client_id"):
                c = clients.get(r["client_id"]) or {}
                first = (c.get("name") or "Client").split()[0]
                city = (c.get("address") or "").split(",")[-2].strip() if (c.get("address") or "").count(",") >= 2 else ""
                r["facility"] = f"Home visit · {first}"      # full address shows after claiming
                r["address"] = city
            r["missing"] = credential_gaps(r["role"], creds, B._ts(r["starts_at"]).date(), rules)
        return {"role": role, "shifts": rows}

    @app.post("/api/biz/clock/{token}/claim")
    async def biz_clock_claim(token: str, req: ClaimRequest, request: Request):
        B._limit(request, 10)
        owner, person = await _clock_staff(token, req.staff_id, req.pin)
        if not B._uuid_ok(req.shift_id):
            raise HTTPException(status_code=404, detail="That shift isn't there anymore.")
        shift = await B._db("GET", f"biz_shifts?id=eq.{req.shift_id}&owner_id=eq.{owner}&select=*")
        if not shift or shift[0]["status"] != "open":
            raise HTTPException(status_code=409, detail="Someone already took that shift.")
        if shift[0]["role"] != (person.get("role") or ""):
            raise HTTPException(status_code=400, detail=f"This shift is for: {shift[0]['role']}.")
        creds = await B._db("GET", f"biz_credentials?staff_id=eq.{person['id']}&select=kind,expires_on")
        gaps = credential_gaps(shift[0]["role"], creds, B._ts(shift[0]["starts_at"]).date(), (await P.rules_for(owner))["roles"])
        if gaps:
            raise HTTPException(status_code=400, detail="You can't take this shift yet. Missing or expired: " + ", ".join(gaps) + ". Send your office the update.")
        # Claim only if still open (first one wins).
        rows = await B._db("PATCH", f"biz_shifts?id=eq.{req.shift_id}&status=eq.open",
                           {"staff_id": person["id"], "status": "filled", "claimed_at": datetime.now(timezone.utc).isoformat()},
                           prefer="return=representation")
        if not rows:
            raise HTTPException(status_code=409, detail="Someone already took that shift.")
        acct = (await B._db("GET", f"biz_accounts?owner_id=eq.{owner}&select=email")) or [{}]
        if acct[0].get("email"):
            fac = (await B._db("GET", f"biz_facilities?id=eq.{rows[0]['facility_id']}&select=name")) if rows[0].get("facility_id") else []
            fac = fac or [{"name": "a home visit"}]
            from zoneinfo import ZoneInfo
            tzrow = (await B._db("GET", f"biz_accounts?owner_id=eq.{owner}&select=timezone")) or [{}]
            try:
                tz = ZoneInfo(tzrow[0].get("timezone") or "America/Chicago")
            except Exception:
                tz = ZoneInfo("America/Chicago")
            when = B._ts(rows[0]["starts_at"]).astimezone(tz).strftime("%b %d, %-I:%M %p")
            asyncio.create_task(B._ctx["send_email"](acct[0]["email"], f"Shift claimed: {person['name']} at {fac[0].get('name', '')}",
                                                     f"{person['name']} ({rows[0]['role']}) claimed the {fac[0].get('name', '')} shift starting {when}.\n\n{B.APP_URL}"))
        return {"ok": True}
