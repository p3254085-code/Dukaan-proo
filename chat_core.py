"""Catalog fallback for Dukaan Pro+. No framework, no secrets."""
import re

ORIGIN_REGEX = r"^https://[a-z0-9-]+(\.static)?\.hf\.space$"
MAX_LEN = 500

# Sample items: replace with your real stock. Add "price" only when confirmed.
CATALOG = [
    {"name": "AC capacitor", "keys": {"capacitor", "condenser"}},
    {"name": "Copper pipe", "keys": {"copper", "pipe", "tube"}},
    {"name": "Refrigerant gas (R32 / R410A / R22)", "keys": {"gas", "refrigerant", "r32", "r410a", "r22"}},
    {"name": "Fan motor", "keys": {"motor", "fan"}},
    {"name": "Remote control", "keys": {"remote"}},
]

def make_reply(message: str) -> str:
    words = set(re.findall(r"\w+", message.lower()))
    if words & {"hi", "hello", "hey", "namaste"}:
        return "Namaste! Ask for a part, or type 'catalog'."
    if words & {"delivery", "deliver"}:
        return "Delivery is free above ₹999, otherwise ₹69."
    found = [p for p in CATALOG if words & p["keys"]]
    if found:
        lines = [f"• {p['name']}" + (f": ₹{p['price']}" if "price" in p else "") for p in found]
        return "We list:\n" + "\n".join(lines) + "\nSend the AC model and size so the shop can confirm stock and price."
    items = "\n".join(f"• {p['name']}" for p in CATALOG)
    return f"Here is our catalog:\n{items}\nType a part name to ask about it."

def handle(data):
    """Return (body, status)."""
    msg = data.get("message") if isinstance(data, dict) else None
    if not isinstance(msg, str) or not msg.strip():
        return {"reply": "Please type a message."}, 400
    if len(msg) > MAX_LEN:
        return {"reply": "Please keep it under 500 characters."}, 400
    return {"reply": make_reply(msg)}, 200
