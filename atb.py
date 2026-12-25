"""All Things Biblical: the shop app inside messengerangelhelper.com (separate from CashCow and All Access).

Products come straight from the Printful store that PRINTFUL_API_TOKEN belongs to, with the retail
prices set in Printful. Customers pay through Stripe Checkout (same Stripe account, its own products).
Once a payment completes, the order goes to Printful, which prints it and ships it to the customer.
A paid order is sent to Printful once only: the Stripe session ID is the Printful order's external ID,
and the PaymentIntent is tagged with the Printful order number.

Settings (Render environment variables):
  PRINTFUL_API_TOKEN     store-level token from developers.printful.com (required)
  ATB_SHIPPING_CENTS     flat shipping charged to the customer, default 599 ($5.99)
  ATB_FREE_SHIP_CENTS    free shipping at or above this subtotal, default 7500 ($75); 0 turns it off
  ATB_AUTO_CONFIRM       "1" (default) sends orders straight to production; "0" leaves them as drafts in Printful
  ATB_OWNER_EMAIL        where new-order emails go, default messagerangelhelper@proton.me
"""

import asyncio
import json
import os
import re
import time

import httpx
import stripe
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

PRINTFUL_TOKEN = os.environ.get("PRINTFUL_API_TOKEN", "").strip()
SHIPPING_CENTS = int(os.environ.get("ATB_SHIPPING_CENTS", "599") or 599)
FREE_SHIP_CENTS = int(os.environ.get("ATB_FREE_SHIP_CENTS", "7500") or 0)
AUTO_CONFIRM = os.environ.get("ATB_AUTO_CONFIRM", "1").strip() != "0"
OWNER_EMAIL = os.environ.get("ATB_OWNER_EMAIL", "messagerangelhelper@proton.me").strip()
ATB_FILES_KEY = os.environ.get("ATB_FILES_KEY", "").strip()   # unlocks the encrypted ringtone files in atb_files/
SITE = "https://messengerangelhelper.com/allthingsbiblical/"
FILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "atb_files")

# Ringtones for sale. Files live encrypted in atb_files/ as <id>.mp3.enc (Android) and <id>.m4r.enc (iPhone).
TONES = [
    {"id": "well-done", "name": "Well Done, Good and Faithful Servant", "text": "Spoken scripture · Matthew 25:21",
     "price": 199, "preview": "https://messengerangelhelper.com/allthingsbiblical/previews/well-done.mp3"},
]
TONE_BY_ID = {t["id"]: t for t in TONES}
MIME = {"mp3": "audio/mpeg", "m4r": "audio/x-m4r"}


def _read_tone(tone_id: str, fmt: str) -> bytes:
    import hashlib, hmac
    blob = open(os.path.join(FILES_DIR, f"{tone_id}.{fmt}.enc"), "rb").read()
    key = bytes.fromhex(ATB_FILES_KEY)
    nonce, tag, body = blob[:16], blob[16:48], blob[48:]
    if not hmac.compare_digest(tag, hmac.new(key, nonce + body, hashlib.sha256).digest()):
        raise RuntimeError("ringtone file key doesn't match")
    out = bytearray()
    for i in range(0, len(body), 32):
        ks = hashlib.sha256(key + nonce + i.to_bytes(8, "big")).digest()
        out += bytes(a ^ b for a, b in zip(body[i:i + 32], ks))
    return bytes(out)


def _tones_on_sale() -> list:
    if not ATB_FILES_KEY:
        return []
    return [t for t in TONES if os.path.exists(os.path.join(FILES_DIR, f"{t['id']}.mp3.enc"))]
API = "https://api.printful.com"
PUBLIC_API = os.environ.get("PUBLIC_API_URL", "https://cashcow-reviews-api.onrender.com").rstrip("/")

_cache = {"at": 0.0, "data": None}
_lock = asyncio.Lock()
_done: set = set()


class Item(BaseModel):
    kind: str = Field(..., pattern=r"^(clothing|tone)$")
    id: str = Field(..., max_length=40)
    size: str = Field(default="", max_length=80)
    qty: int = Field(default=1, ge=1, le=20)


class CheckoutIn(BaseModel):
    items: list[Item] = Field(..., min_length=1, max_length=30)


class ConfirmIn(BaseModel):
    session_id: str = Field(..., max_length=250)


async def _pf(method: str, path: str, **kw):
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.request(method, API + path, headers={"Authorization": f"Bearer {PRINTFUL_TOKEN}"}, **kw)
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400:
        msg = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else body.get("result")
        raise RuntimeError(f"Printful {r.status_code}: {msg or r.text[:200]}")
    return body.get("result")


def _cents(price) -> int:
    try:
        return int(round(float(price) * 100))
    except (TypeError, ValueError):
        return 0


def _label(product_name: str, variant: dict) -> str:
    name = variant.get("name") or ""
    if product_name and name.startswith(product_name):
        name = name[len(product_name):].lstrip(" /-")
    return name or variant.get("size") or "One size"


async def load_products(force: bool = False) -> dict:
    """Printful store products, shaped for the shop app. Cached for 5 minutes."""
    if not force and _cache["data"] is not None and time.time() - _cache["at"] < 300:
        return _cache["data"]
    clothing, variants = [], {}
    listing = (await _pf("GET", "/store/products", params={"limit": 100}) or []) if PRINTFUL_TOKEN else []
    for p in listing:
        if p.get("is_ignored"):
            continue
        detail = await _pf("GET", f"/store/products/{p['id']}") or {}
        sp, svs = detail.get("sync_product") or {}, detail.get("sync_variants") or []
        name = sp.get("name") or p.get("name") or "Item"
        rows = []
        for v in svs:
            if v.get("is_ignored") or v.get("availability_status") in ("discontinued", "out_of_stock"):
                continue
            price = _cents(v.get("retail_price"))
            if price <= 0:
                continue
            rows.append((_label(name, v), price, v))
        if not rows:
            continue
        low = min(r[1] for r in rows)
        sizes = []
        for label, price, v in rows:
            shown = label if price == low else f"{label} (+${(price - low) / 100:.2f})"
            sizes.append(shown)
            variants[(str(p["id"]), shown)] = {"variant": v["id"], "price": price, "name": f"{name} ({label})"}
        image = sp.get("thumbnail_url") or p.get("thumbnail_url") or ""
        for v in svs:  # a mockup of the design beats the blank thumbnail
            for f in v.get("files") or []:
                if f.get("type") == "preview" and f.get("preview_url"):
                    image = f["preview_url"]
                    break
            else:
                continue
            break
        clothing.append({"id": str(p["id"]), "name": name, "text": "Printed for you and shipped to your door.",
                         "image": image, "price": low, "sizes": sizes if len(sizes) > 1 else None,
                         "art": name, "sub": ""})
        if len(sizes) == 1:
            variants[(str(p["id"]), "")] = variants[(str(p["id"]), sizes[0])]
    data = {"clothing": clothing, "tones": _tones_on_sale(), "_variants": variants}
    _cache.update(at=time.time(), data=data)
    return data


def _dl(session_id: str, tone: str, fmt: str) -> str:
    from urllib.parse import quote
    return f"{PUBLIC_API}/api/atb/download?session_id={quote(session_id)}&tone={tone}&fmt={fmt}"


async def submit_order(session_id: str, send_email, logger) -> str:
    """Sends a paid Stripe session's order to Printful once. Returns the Printful order ID ('' if not ready)."""
    async with _lock:
        if session_id in _done:
            return "done"
        s = await asyncio.to_thread(stripe.checkout.Session.retrieve, session_id, expand=["payment_intent"])
        meta = s.get("metadata") or {}
        if meta.get("app") != "atb" or s.get("payment_status") != "paid":
            return ""
        pi = s.get("payment_intent") or {}
        if (pi.get("metadata") or {}).get("printful_order"):
            _done.add(session_id)
            return pi["metadata"]["printful_order"]
        items = json.loads(meta.get("items") or "[]")
        tones = [t for t in (meta.get("tones") or "").split(",") if t in TONE_BY_ID]
        details = s.get("collected_information") or {}
        ship = (details.get("shipping_details") or s.get("shipping_details") or {})
        addr = ship.get("address") or {}
        cust = s.get("customer_details") or {}
        recipient = {"name": ship.get("name") or cust.get("name") or "Customer", "address1": addr.get("line1") or "",
                     "address2": addr.get("line2") or "", "city": addr.get("city") or "", "state_code": addr.get("state") or "",
                     "country_code": addr.get("country") or "US", "zip": addr.get("postal_code") or "",
                     "email": cust.get("email") or "", "phone": cust.get("phone") or ""}
        if tones and recipient["email"]:
            links = "\n".join(f"{TONE_BY_ID[t]['name']}\n  iPhone: {_dl(session_id, t, 'm4r')}\n  Android: {_dl(session_id, t, 'mp3')}" for t in tones)
            try:
                await send_email(recipient["email"], "Your All Things Biblical ringtone",
                                 f"Thank you for your purchase! Download your ringtone here:\n\n{links}\n\n"
                                 "iPhone: open the M4R link on a computer with iTunes or Finder, or use GarageBand on your phone.\n"
                                 "Android: tap the MP3 link, then choose it in Settings > Sound > Ringtone.\n\n"
                                 "God bless you!\nMessager Angel Helper")
            except Exception as e:
                logger.error("All Things Biblical: ringtone email not sent: %s", e)
        order = {"external_id": session_id[-32:], "shipping": "STANDARD", "recipient": recipient,
                 "items": [{"sync_variant_id": int(i["v"]), "quantity": int(i["q"])} for i in items]}
        try:
            if not items:
                pf_id = "ringtones-only"
            else:
                result = await _pf("POST", "/orders", params={"confirm": "true" if AUTO_CONFIRM else "false"}, json=order)
                pf_id = str((result or {}).get("id") or "")
        except RuntimeError as e:
            if "external" in str(e).lower() and "exist" in str(e).lower():
                pf_id = "existing"
            else:
                logger.error("All Things Biblical: Printful order failed for %s…: %s", session_id[:14], e)
                try:
                    await send_email(OWNER_EMAIL, "All Things Biblical: order needs your attention",
                                     f"A customer paid, but Printful refused the order.\n\nReason: {e}\n"
                                     f"Customer: {recipient['name']} {recipient['email']}\nStripe session: {session_id}\n\n"
                                     "Open Printful and place it by hand, or refund it in Stripe.")
                except Exception:
                    pass
                return ""
        if pi.get("id"):
            try:
                await asyncio.to_thread(stripe.PaymentIntent.modify, pi["id"], metadata={"printful_order": pf_id})
            except stripe.error.StripeError as e:
                logger.error("All Things Biblical: couldn't tag payment %s: %s", pi.get("id"), e)
        _done.add(session_id)
        lines = "\n".join([f"- {i.get('n', 'Item')} x{i['q']}" for i in items] + [f"- Ringtone: {TONE_BY_ID[t]['name']}" for t in tones])
        total = (s.get("amount_total") or 0) / 100
        try:
            await send_email(OWNER_EMAIL, f"All Things Biblical: new order (${total:.2f})",
                             f"New order from {recipient['name']} ({recipient['email']}).\n\n{lines}\n\nPaid: ${total:.2f}\n"
                             + (f"Ships to: {recipient['address1']}, {recipient['city']}, {recipient['state_code']} {recipient['zip']}\n" if items else "") +
                             f"Printful order: {pf_id}" + ("" if AUTO_CONFIRM else " (draft: confirm it in Printful)"))
        except Exception as e:
            logger.error("All Things Biblical: order email not sent: %s", e)
        logger.info("All Things Biblical: order %s… sent to Printful as %s", session_id[:14], pf_id)
        return pf_id


async def sweep(send_email, logger):
    """Every 2 minutes, sends any paid shop order that hasn't reached Printful yet (if the buyer closed the page early)."""
    await asyncio.sleep(60)
    while True:
        try:
            since = int(time.time()) - 3 * 86400
            sessions = await asyncio.to_thread(stripe.checkout.Session.list, limit=50, created={"gte": since}, status="complete")
            for s in sessions.get("data", []):
                if (s.get("metadata") or {}).get("app") == "atb" and s["id"] not in _done and s.get("payment_status") == "paid":
                    await submit_order(s["id"], send_email, logger)
        except Exception as e:
            logger.error("All Things Biblical sweep: %s", e)
        await asyncio.sleep(120)


def register(app, *, send_email, logger):
    logger.info("All Things Biblical config: printful=%s ringtones=%s auto_confirm=%s shipping=%s",
                bool(PRINTFUL_TOKEN), len(_tones_on_sale()), AUTO_CONFIRM, SHIPPING_CENTS)
    if not PRINTFUL_TOKEN and not ATB_FILES_KEY:
        return

    @app.on_event("startup")
    async def _start_atb_sweep():
        if stripe.api_key:
            asyncio.create_task(sweep(send_email, logger))

    @app.get("/api/atb/products")
    async def atb_products():
        try:
            data = await load_products()
        except Exception as e:
            logger.error("All Things Biblical products: %s", e)
            raise HTTPException(status_code=503, detail="The store is resting for a moment. Please try again soon.")
        return {"clothing": data["clothing"], "tones": data["tones"]}

    @app.post("/api/atb/checkout")
    async def atb_checkout(payload: CheckoutIn, request: Request):
        if not stripe.api_key:
            raise HTTPException(status_code=503, detail="Checkout isn't switched on yet.")
        data = await load_products()
        line_items, saved, subtotal, tones = [], [], 0, []
        on_sale = {t["id"] for t in data["tones"]}
        for it in payload.items:
            if it.kind == "tone":
                t = TONE_BY_ID.get(it.id)
                if not t or it.id not in on_sale:
                    raise HTTPException(status_code=400, detail="That ringtone isn't for sale right now.")
                if it.id not in tones:
                    tones.append(it.id)
                    line_items.append({"quantity": 1, "price_data": {"currency": "usd", "unit_amount": t["price"],
                                       "product_data": {"name": f"Ringtone: {t['name']}"[:200]}}})
                continue
            v = data["_variants"].get((it.id, it.size))
            if not v:
                data = await load_products(force=True)
                v = data["_variants"].get((it.id, it.size))
            if not v:
                raise HTTPException(status_code=400, detail="An item in your cart changed. Please remove it and add it again.")
            subtotal += v["price"] * it.qty
            line_items.append({"quantity": it.qty, "price_data": {"currency": "usd", "unit_amount": v["price"],
                               "product_data": {"name": v["name"][:200]}}})
            saved.append({"v": v["variant"], "q": it.qty, "n": v["name"][:40]})
        meta_items = json.dumps(saved, separators=(",", ":"))
        if len(meta_items) > 500:
            raise HTTPException(status_code=400, detail="That's a big order! Please split it into two checkouts.")
        extra = {}
        if saved:  # physical items: collect an address and charge shipping
            ship = 0 if (FREE_SHIP_CENTS and subtotal >= FREE_SHIP_CENTS) else SHIPPING_CENTS
            extra = dict(shipping_address_collection={"allowed_countries": ["US"]}, phone_number_collection={"enabled": True},
                         shipping_options=[{"shipping_rate_data": {"type": "fixed_amount", "display_name": "Free shipping" if not ship else "Standard shipping",
                                                                   "fixed_amount": {"amount": ship, "currency": "usd"},
                                                                   "delivery_estimate": {"minimum": {"unit": "business_day", "value": 5},
                                                                                         "maximum": {"unit": "business_day", "value": 10}}}}])
        session = await asyncio.to_thread(
            stripe.checkout.Session.create, mode="payment", line_items=line_items, **extra,
            metadata={"app": "atb", "items": meta_items, "tones": ",".join(tones)},
            success_url=SITE + "?paid={CHECKOUT_SESSION_ID}#cart", cancel_url=SITE + "#cart")
        return {"url": session.url}

    @app.post("/api/atb/confirm")
    async def atb_confirm(payload: ConfirmIn):
        if not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", payload.session_id):
            raise HTTPException(status_code=400, detail="That order link isn't valid.")
        pf = await submit_order(payload.session_id, send_email, logger)
        downloads = []
        if pf:
            s = await asyncio.to_thread(stripe.checkout.Session.retrieve, payload.session_id)
            for t in ((s.get("metadata") or {}).get("tones") or "").split(","):
                if t in TONE_BY_ID:
                    downloads.append({"name": TONE_BY_ID[t]["name"], "iphone": _dl(payload.session_id, t, "m4r"),
                                      "android": _dl(payload.session_id, t, "mp3")})
        return {"ok": bool(pf), "downloads": downloads}

    @app.get("/api/atb/download")
    async def atb_download(session_id: str, tone: str, fmt: str):
        from fastapi.responses import Response
        if (not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", session_id) or tone not in TONE_BY_ID
                or fmt not in MIME or not ATB_FILES_KEY):
            raise HTTPException(status_code=404, detail="Download not found.")
        try:
            s = await asyncio.to_thread(stripe.checkout.Session.retrieve, session_id)
        except stripe.error.StripeError:
            raise HTTPException(status_code=404, detail="Download not found.")
        meta = s.get("metadata") or {}
        if meta.get("app") != "atb" or s.get("payment_status") != "paid" or tone not in (meta.get("tones") or "").split(","):
            raise HTTPException(status_code=403, detail="This download is for a paid order only.")
        try:
            data = await asyncio.to_thread(_read_tone, tone, fmt)
        except Exception as e:
            logger.error("All Things Biblical download failed: %s", e)
            raise HTTPException(status_code=503, detail="The download isn't available right now. Please try again soon.")
        name = TONE_BY_ID[tone]["name"].replace(",", "").replace(" ", "-")
        return Response(content=data, media_type=MIME[fmt],
                        headers={"Content-Disposition": f'attachment; filename="{name}.{fmt}"', "Cache-Control": "private, no-store"})
