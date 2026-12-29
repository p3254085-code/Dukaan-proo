"""
DukaanSaathi WhatsApp price bot (FastAPI + WhatsApp Cloud API).

Customer messages your WhatsApp Business number -> Meta calls /webhook ->
bot finds the product in catalog.json -> replies with price + photo.

Secrets (set in your host's Environment settings, e.g. Render):
  WA_TOKEN      permanent access token from Meta
  WA_PHONE_ID   WhatsApp "Phone number ID" (not the phone number)
  VERIFY_TOKEN  any random string you choose; paste the same in Meta webhook setup
  APP_SECRET    Meta app secret (App settings -> Basic); used to verify requests
  PUBLIC_URL    your Space URL, e.g. https://username-spacename.hf.space  (no trailing /)
Optional:
  STORE_NAME, UPI_ID  (override values found in catalog.json)
"""
import base64
import difflib
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from chat_core import ORIGIN_REGEX, handle

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("dukaan-bot")

BASE = Path(__file__).parent
CATALOG_FILE = BASE / "catalog.json"

WA_TOKEN = os.getenv("WA_TOKEN", "")
WA_PHONE_ID = os.getenv("WA_PHONE_ID", "")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "")
APP_SECRET = os.getenv("APP_SECRET", "")
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
GRAPH = "https://graph.facebook.com/v21.0"

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=ORIGIN_REGEX,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

@app.post("/chat")
async def chat(request: Request):
    try:
        data = await request.json()
    except ValueError:
        data = None
    body, status = await run_in_threadpool(handle, data)
    return JSONResponse(body, status_code=status)

@app.get("/chat/health")
def chat_health():
    return {"ok": True}
    
# ---------------------------------------------------------------- text matching
STOP = set("""
kitna kitne kitni ka ki ke ko hai hain h ho rate rates price prices bhav bhaw bhaav bhao cost
batao bata bataiye bataye do dena de chahiye chahie me mein mai pls plz please bhai bhaiya
sir madam ji hello hi hii hiii hey namaste namaskar what how much is the of for a an and
available avail stock kya kab milega mil milta milegi jayega aaj today need want order send
photo pic image dikhao dikha bhejo bhej abhi koi wala wali wale ek one inch from you your
tell me i we have u ur ac
""".split())

CATWORDS = {"catalog", "catalogue", "list", "menu", "sab", "sabhi", "all", "items", "item", "saman", "samaan", "saaman", "products"}
GREET = {"hi", "hii", "hiii", "hello", "hey", "namaste", "namaskar", "hlo", "helo"}

# Common Hinglish / spelling variants -> canonical word. Add your own!
ALIAS = {
    "tamba": "copper", "taamba": "copper", "tambe": "copper", "tambay": "copper",
    "kopar": "copper", "coper": "copper", "kapar": "copper", "cooper": "copper",
    "paip": "pipe", "pyp": "pipe", "payp": "pipe", "nali": "pipe", "pipes": "pipe",
    "capasitor": "capacitor", "kapasitar": "capacitor", "condenser": "capacitor", "cap": "capacitor",
    "compresar": "compressor", "kampresar": "compressor", "compresser": "compressor",
    "refrigerant": "gas", "gais": "gas",
    "remot": "remote", "rimot": "remote",
    "कॉपर": "copper", "तांबा": "copper", "ताँबा": "copper", "पाइप": "pipe",
    "कैपेसिटर": "capacitor", "गैस": "gas", "कंप्रेसर": "compressor", "रिमोट": "remote",
}


def tok(text: str):
    t = str(text).lower()
    words = re.findall(r"\d+|[a-z\u0900-\u097f]+", t)
    return [ALIAS.get(w, w) for w in words]


def sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if a.isdigit() or b.isdigit():
        return 0.0
    if min(len(a), len(b)) < 3:
        return 0.0
    r = difflib.SequenceMatcher(None, a, b).ratio()
    return r if r >= 0.8 else 0.0


def rank(query_tokens, items):
    out = []
    for it in items:
        pt = it["ptoks"]
        mt = it["mtoks"]
        if not pt:
            continue
        cov = sum(max((sim(q, p) for p in mt), default=0.0) for q in query_tokens) / len(query_tokens)
        prec = sum(max((sim(p, q) for q in query_tokens), default=0.0) for p in pt) / len(pt)
        score = 0.75 * cov + 0.25 * prec
        if cov >= 0.5 and score >= 0.5:
            out.append((score, it))
    out.sort(key=lambda x: -x[0])
    return out


# ---------------------------------------------------------------- catalog
_cache = {"mtime": 0.0, "store": "", "upi": "", "items": [], "images": {}, "faq": []}


def load_catalog():
    try:
        m = CATALOG_FILE.stat().st_mtime
    except FileNotFoundError:
        return _cache
    if m == _cache["mtime"]:
        return _cache
    try:
        data = json.loads(CATALOG_FILE.read_text("utf-8"))
        items, images = [], {}
        for i, p in enumerate(data.get("products", [])):
            name = str(p.get("name", "")).strip()
            if not name:
                continue
            pid = re.sub(r"[^A-Za-z0-9_-]", "", str(p.get("id") or f"p{i}")) or f"p{i}"
            img = str(p.get("img") or "")
            img_url = ""
            mm = re.match(r"^data:(image/(?:jpeg|png|webp));base64,(.+)$", img, re.S)
            if mm:
                try:
                    images[pid] = (mm.group(1), base64.b64decode(mm.group(2)))
                    if PUBLIC_URL:
                        img_url = f"{PUBLIC_URL}/img/{pid}"
                except Exception:
                    log.warning("bad image for %s", name)
            elif img.startswith("https://"):
                img_url = img
            ptoks = [t for t in tok(name) if t not in STOP]
            extra = []
            for a in p.get("aliases", []) or []:
                extra += [t for t in tok(a) if t not in STOP]
            try:
                price = float(p.get("price", 0))
            except (TypeError, ValueError):
                price = 0.0
            items.append({
                "id": pid, "name": name, "price": price,
                "unit": str(p.get("unit") or "piece"),
                "stock": p.get("stock") if p.get("stock") in ("in", "low", "out") else "in",
                "img_url": img_url, "ptoks": set(ptoks), "mtoks": set(ptoks) | set(extra),
            })
        faq = []
        for f in data.get("faq", []) or []:
            keys = set()
            for k in f.get("keys", []) or []:
                keys.update(t for t in tok(k) if t not in STOP)
            ans = str(f.get("answer") or "").strip()
            if keys and ans:
                faq.append({"keys": keys, "answer": ans[:1000]})
        _cache.update(mtime=m, store=str(data.get("store") or ""), upi=str(data.get("upi") or ""),
                      items=items, images=images, faq=faq)
        log.info("catalog loaded: %d products", len(items))
    except Exception:
        log.exception("catalog.json could not be read; keeping previous data")
    return _cache


# ---------------------------------------------------------------- formatting
def inr(n: float) -> str:
    s = f"{float(n):.2f}".rstrip("0").rstrip(".")
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        whole = head + "," + tail
    return "₹" + whole + ("." + frac if frac else "")


def store_name(cat) -> str:
    return os.getenv("STORE_NAME") or cat["store"] or "Hamari Dukaan"


def upi_id(cat) -> str:
    return os.getenv("UPI_ID") or cat["upi"]


def upi_link(cat, amount, note) -> str:
    u = upi_id(cat)
    if not u:
        return ""
    return ("upi://pay?pa=" + quote(u, safe="") + "&pn=" + quote(store_name(cat), safe="") +
            "&cu=INR&am=" + f"{amount:.2f}" + "&tn=" + quote(note[:50], safe=""))


def product_caption(cat, it) -> str:
    lines = [f"*{it['name']}*", f"💰 {inr(it['price'])} / {it['unit']}"]
    if it["stock"] == "out":
        lines.append("❌ Abhi stock mein nahi hai")
    elif it["stock"] == "low":
        lines.append("⚠️ Kam stock bacha hai")
    else:
        lines.append("✅ Stock mein hai")
    lines.append(f"🏪 {store_name(cat)}")
    if it["stock"] != "out":
        lines.append("\nOrder ke liye is message ka reply karein (quantity likhein).")
        u = upi_id(cat)
        if u:
            lines.append(f"💳 UPI: {u}")
            link = upi_link(cat, it["price"], it["name"])
            if link:
                lines.append(link)
    return "\n".join(lines)


# ---------------------------------------------------------------- WhatsApp send
async def wa_post(payload: dict) -> bool:
    if not (WA_TOKEN and WA_PHONE_ID):
        log.error("WA_TOKEN / WA_PHONE_ID not set")
        return False
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{GRAPH}/{WA_PHONE_ID}/messages",
                         headers={"Authorization": f"Bearer {WA_TOKEN}"}, json=payload)
    if r.status_code >= 300:
        log.error("WhatsApp send failed %s %s", r.status_code, r.text[:300])
        return False
    return True


async def send_text(to: str, body: str) -> bool:
    return await wa_post({"messaging_product": "whatsapp", "to": to, "type": "text",
                          "text": {"body": body[:4000], "preview_url": False}})


async def send_product(to: str, cat, it) -> None:
    cap = product_caption(cat, it)
    if it["img_url"]:
        ok = await wa_post({"messaging_product": "whatsapp", "to": to, "type": "image",
                            "image": {"link": it["img_url"], "caption": cap[:1000]}})
        if ok:
            return
    await send_text(to, cap)


def faq_answer(cat, q):
    qs = set(q)
    for f in cat["faq"]:
        if qs & f["keys"]:
            return f["answer"]
    if upi_id(cat) and qs & {"upi", "pay", "payment", "paytm", "gpay", "phonepe", "paisa", "paise"}:
        return f"💳 UPI ID: {upi_id(cat)}\nPayment ke baad screenshot is chat mein bhej dein. 🙏"
    return ""


def catalog_text(cat) -> str:
    lines = [f"📋 {store_name(cat)} ke items:"]
    for it in cat["items"][:25]:
        tag = " (stock nahi)" if it["stock"] == "out" else ""
        lines.append(f"• {it['name']} — {inr(it['price'])}/{it['unit']}{tag}")
    if len(cat["items"]) > 25:
        lines.append("...aur bhi items hain, naam likhkar poochein.")
    lines.append("\nKisi item ka photo chahiye to uska naam likhein.")
    return "\n".join(lines)


# ---------------------------------------------------------------- conversation
async def answer(to: str, text: str) -> None:
    cat = load_catalog()
    sn = store_name(cat)
    all_tokens = tok(text)
    q = [t for t in all_tokens if t not in STOP]
    if not q:
        names = ", ".join(i["name"] for i in cat["items"][:5])
        msg = f"Namaste! 🙏 {sn} mein aapka swagat hai.\nJis item ka rate aur photo chahiye uska naam likhein, jaise: copper pipe."
        if names:
            msg += f"\n\nKuch items: {names}"
        await send_text(to, msg)
        return
    if all(t in CATWORDS for t in q):
        await send_text(to, catalog_text(cat))
        return
    ranked = rank(q, cat["items"])
    if not ranked:
        extra = faq_answer(cat, q)
        if extra:
            await send_text(to, extra)
            return
        names = ", ".join(i["name"] for i in cat["items"][:6])
        msg = "Maaf kijiye, ye item abhi list mein nahi mila. Owner jald hi aapko reply karenge. 🙏"
        if names:
            msg += f"\n\nHamare paas ye items hain: {names}"
        await send_text(to, msg)
        log.info("NO MATCH: %r", text[:120])
        return
    top = ranked[0][0]
    close = [it for s, it in ranked if s >= top - 0.08][:5]
    if len(close) == 1:
        await send_product(to, cat, close[0])
        return
    lines = ["Ye options mile hain:"]
    for n, it in enumerate(close, 1):
        tag = " (stock nahi)" if it["stock"] == "out" else ""
        lines.append(f"{n}. {it['name']} — {inr(it['price'])}/{it['unit']}{tag}")
    lines.append("\nKaunsa chahiye? Poora naam ya size likhein, hum photo bhej denge.")
    await send_text(to, "\n".join(lines))


# ---------------------------------------------------------------- safety helpers
_seen = {}
_hits = defaultdict(deque)


def seen_before(mid: str) -> bool:
    now = time.time()
    if len(_seen) > 5000:
        for k in [k for k, v in _seen.items() if now - v > 3600]:
            _seen.pop(k, None)
    if mid in _seen:
        return True
    _seen[mid] = now
    return False


def rate_limited(number: str, limit: int = 30, window: int = 3600) -> bool:
    now = time.time()
    d = _hits[number]
    while d and now - d[0] > window:
        d.popleft()
    if len(d) >= limit:
        return True
    d.append(now)
    return False


def extract_text(m: dict) -> str:
    t = m.get("type")
    if t == "text":
        return str(m.get("text", {}).get("body", ""))
    if t == "button":
        return str(m.get("button", {}).get("text", ""))
    if t == "interactive":
        i = m.get("interactive", {})
        r = i.get("button_reply") or i.get("list_reply") or {}
        return str(r.get("title", ""))
    return ""


async def handle_message(m: dict) -> None:
    to = str(m.get("from", ""))
    mid = str(m.get("id", ""))
    if not to or not mid or seen_before(mid) or rate_limited(to):
        return
    try:
        text = extract_text(m).strip()[:300]
        if not text:
            await send_text(to, "Kripya item ka naam text mein likhein, jaise: copper pipe. 🙏")
            return
        await answer(to, text)
    except Exception:
        log.exception("failed to handle message")


# ---------------------------------------------------------------- routes
@app.get("/")
def home():
    return Response("DukaanSaathi bot is running.", media_type="text/plain")


@app.get("/health")
def health():
    return {"ok": True, "products": len(load_catalog()["items"])}


@app.get("/img/{pid}")
def image(pid: str):
    cat = load_catalog()
    pid = re.sub(r"[^A-Za-z0-9_-]", "", pid)
    if pid not in cat["images"]:
        raise HTTPException(404)
    mime, data = cat["images"][pid]
    return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/webhook")
def verify(mode: str = Query("", alias="hub.mode"),
           token: str = Query("", alias="hub.verify_token"),
           challenge: str = Query("", alias="hub.challenge")):
    if VERIFY_TOKEN and mode == "subscribe" and hmac.compare_digest(token.encode(), VERIFY_TOKEN.encode()):
        return Response(content=challenge, media_type="text/plain")
    raise HTTPException(403)


@app.post("/webhook")
async def receive(request: Request, bg: BackgroundTasks):
    raw = await request.body()
    if not APP_SECRET:
        raise HTTPException(500, "APP_SECRET is not set")
    sig = request.headers.get("x-hub-signature-256", "")
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig.encode(), expected.encode()):
        raise HTTPException(403)
    try:
        data = json.loads(raw)
    except ValueError:
        return {"ok": True}
    for entry in data.get("entry", []) or []:
        for ch in entry.get("changes", []) or []:
            for m in (ch.get("value", {}) or {}).get("messages", []) or []:
                bg.add_task(handle_message, m)
    return {"ok": True}
