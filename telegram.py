"""Minimal Telegram Bot API client (stdlib only).

Credentials are resolved in this order (first one found wins):

  1. environment variables ``TELEGRAM_TOKEN`` / ``TELEGRAM_CHAT_ID``
     (used by GitHub Actions, fed from repository secrets)
  2. a git-ignored ``secrets.json`` next to this file:
     ``{"telegram_token": "...", "telegram_chat_id": 123}``
  3. ``config.json`` under ``telegram`` (blank in the committed repo)

All requests go through urllib, which honours the sandbox HTTP(S)_PROXY
automatically.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _config():
    return json.loads((ROOT / "config.json").read_text())


def _secrets():
    path = ROOT / "secrets.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            return {}
    return {}


def _token():
    tok = os.environ.get("TELEGRAM_TOKEN")
    if tok:
        return tok
    sec = _secrets()
    if sec.get("telegram_token"):
        return sec["telegram_token"]
    return _config()["telegram"].get("token", "")


def chat_id():
    """Configured chat id from env / secrets.json / config.json, else None."""
    cid = os.environ.get("TELEGRAM_CHAT_ID")
    if cid:
        return int(cid)
    sec = _secrets()
    if sec.get("telegram_chat_id"):
        return int(sec["telegram_chat_id"])
    cfg_cid = _config()["telegram"].get("chat_id")
    return cfg_cid or None


def _api(method, params=None):
    url = f"https://api.telegram.org/bot{_token()}/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read())


def send_message(chat_id, text, parse_mode=None):
    params = {"chat_id": chat_id, "text": text}
    if parse_mode:
        params["parse_mode"] = parse_mode
    return _api("sendMessage", params)


def get_updates(offset=None, timeout=0):
    """Fetch new incoming messages.

    ``offset`` is the next update_id to request (> last seen). Callers persist
    it so the same command is never handled twice across runs.
    """
    params = {"timeout": timeout, "allowed_updates": json.dumps(["message"])}
    if offset is not None:
        params["offset"] = offset
    return _api("getUpdates", params)


def set_commands(commands):
    """Register the '/' command menu shown in the Telegram client."""
    return _api("setMyCommands", {"commands": json.dumps(commands)})


SUBSCRIBERS = ROOT / "subscribers.json"

# Per-subscriber delivery prefs. Empty list = "everything".
DEFAULT_PREFS = {"pairs": [], "timeframes": [], "usd_only": False}
TF_ALIASES = {
    "5m": "5m", "5min": "5m", "15m": "15m", "15min": "15m",
    "30m": "30m", "30min": "30m", "1h": "1h", "1hr": "1h", "1hour": "1h",
    "60m": "1h", "60min": "1h", "4h": "4h", "4hr": "4h", "4hour": "4h",
    "240m": "4h", "1d": "1d", "d": "1d", "day": "1d", "daily": "1d", "1day": "1d",
}


def norm_pair(s):
    """Canonical pair id: upper-case, drop separators ('eur/usd' -> 'EURUSD')."""
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())


def norm_tf(s):
    """Canonical timeframe: accept 30m/30min, 4h/4hr, 1d/daily ..."""
    k = str(s).strip().lower()
    return TF_ALIASES.get(k, k)


def default_pairs():
    """Pairs delivered by default (config ``telegram.default_pairs``).

    Used for any chat that has never run ``/pairs``; once a chat sets its own
    list (even ``/pairs all`` -> empty = everything) that choice wins.
    """
    try:
        return [norm_pair(x) for x in
                _config().get("telegram", {}).get("default_pairs", [])]
    except Exception:
        return []


def _load_chats():
    """chat_id(str) -> prefs dict. Migrates the old [id, ...] format."""
    data = {}
    if SUBSCRIBERS.exists():
        try:
            data = json.loads(SUBSCRIBERS.read_text())
        except Exception:
            data = {}
    chats = data.get("chats", {})
    if isinstance(chats, list):  # legacy format
        chats = {str(int(c)): {} for c in chats}
    return chats


def _save_chats(chats):
    SUBSCRIBERS.write_text(json.dumps({"chats": chats}, indent=2))


def subscribers():
    """All chat ids that should receive signals: the owner plus every joiner."""
    ids = []
    owner = chat_id()
    if owner:
        ids.append(int(owner))
    for c in _load_chats():
        try:
            ci = int(c)
        except Exception:
            continue
        if ci not in ids:
            ids.append(ci)
    return ids


def add_subscriber(cid):
    """Register a new member (from /start). True if newly added.

    Stored with empty prefs so the member inherits the configured defaults
    (``telegram.default_pairs``) until they pick their own.
    """
    cid = int(cid)
    chats = _load_chats()
    if str(cid) in chats or cid == chat_id():
        return False
    chats[str(cid)] = {}
    _save_chats(chats)
    return True


def get_prefs(cid):
    """Delivery prefs for a chat.

    A chat that has never set its pairs inherits ``telegram.default_pairs``;
    once it runs ``/pairs`` (including ``/pairs all``) its own choice wins.
    """
    stored = _load_chats().get(str(int(cid)), {})
    p = dict(DEFAULT_PREFS)
    if "pairs" not in stored:
        p["pairs"] = default_pairs()
    p.update(stored)
    return p


def set_prefs(cid, **fields):
    """Merge fields into a chat's prefs and persist."""
    chats = _load_chats()
    p = get_prefs(cid)
    p.update(fields)
    chats[str(int(cid))] = p
    _save_chats(chats)
    return p


def wants(cid, pair=None, tf=None):
    """True if this chat's prefs allow a (pair, timeframe) signal."""
    p = get_prefs(cid)
    if p.get("usd_only") and pair and "USD" not in norm_pair(pair):
        return False
    pairs = {norm_pair(x) for x in p.get("pairs", [])}
    if pairs and pair and norm_pair(pair) not in pairs:
        return False
    tfs = {norm_tf(x) for x in p.get("timeframes", [])}
    if tfs and tf and norm_tf(tf) not in tfs:
        return False
    return True


def broadcast(text, parse_mode=None, pair=None, tf=None):
    """Send a message to every subscriber that wants it. Returns deliveries."""
    sent = 0
    for cid in subscribers():
        if (pair or tf) and not wants(cid, pair, tf):
            continue
        try:
            send_message(cid, text, parse_mode=parse_mode)
            sent += 1
        except Exception:
            pass
    return sent


def broadcast_photo(png_path, caption="", parse_mode=None, pair=None, tf=None):
    """Send a chart to every subscriber that wants it. Returns deliveries."""
    sent = 0
    for cid in subscribers():
        if (pair or tf) and not wants(cid, pair, tf):
            continue
        try:
            send_photo(cid, png_path, caption, parse_mode=parse_mode)
            sent += 1
        except Exception:
            pass
    return sent


def send_photo(chat_id, png_path, caption="", parse_mode=None):
    boundary = "----tg" + uuid.uuid4().hex
    png = Path(png_path).read_bytes()
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'.encode(),
    ]
    if parse_mode:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="parse_mode"\r\n\r\n{parse_mode}\r\n'.encode())
    parts += [
        (f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
         f'filename="chart.png"\r\nContent-Type: image/png\r\n\r\n').encode()
        + png + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{_token()}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def resolve_chat_id():
    """Find the most recent chat that messaged the bot."""
    updates = _api("getUpdates")
    for u in reversed(updates.get("result", [])):
        msg = u.get("message") or u.get("channel_post") or {}
        chat = msg.get("chat")
        if chat and "id" in chat:
            return chat["id"]
    raise RuntimeError(
        "No Telegram chat found. Open Telegram, message @AmaterazuBot with "
        "/start, then retry."
    )
