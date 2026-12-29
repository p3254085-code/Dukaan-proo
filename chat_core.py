"""General chat for Dukaan Pro+ via OpenRouter. The key stays on the server."""

import json, os, time, urllib.request
from collections import deque

ORIGIN_REGEX = r"^https://([a-z0-9-]+(\.static)?\.hf\.space|p3254085-code\.github\.io)$"


MODEL = os.environ.get("OPENROUTER_MODEL", "openrouter/free")

SYSTEM = ("You are a helpful general-purpose assistant called Dukaan Pro+. "
          "Reply in the user's language, in plain text without Markdown.")
_hits = deque()  # simple global limit: 10 requests per minute per process

def handle(data):
    """Return (body, status)."""
    data = data if isinstance(data, dict) else {}
    msg = data.get("message")
    if not isinstance(msg, str) or not msg.strip():
        return {"reply": "Please type a message."}, 400
    if len(msg) > 4000:
        return {"reply": "Please keep it under 4000 characters."}, 400
            key = os.environ.get("OPENROUTER_API_KEY")
              
    if not key:
        return {"reply": "The bot is not set up yet (missing API key)."}, 503

    now = time.time()
    while _hits and now - _hits[0] > 60:
        _hits.popleft()
    if len(_hits) >= 10:
        return {"reply": "Too many messages. Try again in a minute."}, 429
    _hits.append(now)

    past = data.get("history")
    history = [
        {"role": m["role"], "content": m["content"][:2000]}
        for m in (past if isinstance(past, list) else [])[-10:]
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
        and isinstance(m.get("content"), str)
    ]
    payload = {
        "model": MODEL,
        "messages": [{"role": "system", "content": SYSTEM}, *history,
                     {"role": "user", "content": msg}],
        "max_completion_tokens": 1500,
    }
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
               data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "HTTP-Referer": "https://p3254085-code.github.io/Dukaan-proo/",
                 "X-Title": "Dukaan Pro+"})
          
        
          
        try:
        
        with urllib.request.urlopen(req, timeout=25) as r:
            reply = json.load(r)["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e:
        print("Groq error", e.code)
        if e.code == 429:
            return {"reply": "Free usage limit reached. Try again later."}, 429
        return {"reply": "The AI service had a problem. Please try again."}, 502
    except Exception as e:
        print("Groq error", type(e).__name__)
        return {"reply": "The AI service did not respond. Please try again."}, 502
    return {"reply": reply or "I couldn't write an answer. Please rephrase."}, 200
