"""
Telegram Bot Host + Auto Reaction  (single file: main.py)

Install:   pip install aiohttp pymongo
Run:       python main.py

Features:
  - Auto backup har 24 ghante par (owner ko JSON file Telegram me) + Restore
  - Render keep-alive self ping (RENDER_EXTERNAL_URL se)
  - Purane channel/group posts par bhi reaction (auto backfill) + naye posts par

Master bot me user apna bot token deta hai -> bot host ho jata hai.
Har hosted bot channel/group ke har message par APNA ALAG random big reaction deta hai
(same message par har bot ka emoji different hota hai).
"""
import asyncio
import html
import json
import logging
import os
import random
import re
import time
from collections import deque

import aiohttp
from aiohttp import web

try:
    from pymongo import MongoClient
except ImportError:
    MongoClient = None

# =====================================================================
#                      CONFIG  (yahin edit karo)
# =====================================================================
MASTER_TOKEN = os.environ.get("MASTER_TOKEN") or "9243136754:AAEkNIgzrCq-5NJMjtf9TCGclG_fA527aXY"
OWNER_IDS = [int(x) for x in (os.environ.get("OWNER_IDS") or "6506909666").split(",") if x.strip()]
# Render free par file ud jati hai, isliye MongoDB Atlas free URI daalo.
# Khali chhodoge to data.json file use hogi (Replit/VPS/Termux me chalega).
MONGO_URI = os.environ.get("MONGO_URI") or ""
MAX_BOTS_PER_USER = 5      # owner ke liye unlimited
PAGE_SIZE = 5
DATA_FILE = "data.json"
PORT = int(os.environ.get("PORT", 8080))
# Agar kisi host bot ke andar chala rahe ho (port pehle se busy), False kar do.
ENABLE_WEB = True
BACKUP_EVERY = 24 * 3600       # auto backup interval (seconds)
PING_EVERY = 600               # keep-alive ping interval (seconds)
SELF_URL = os.environ.get("SELF_URL") or os.environ.get("RENDER_EXTERNAL_URL") or ""
BACKFILL_DELAY = 0.35          # purane posts par reaction ke beech gap (seconds)
BACKFILL_MISS_STOP = 200       # itne ids lagatar na mile to backfill khatam
BACKFILL_MAX_ID = 50000        # safety limit
# =====================================================================

# Telegram ki allowed reactions me se sirf achhe/bade emojis
REACTIONS = [
    "👍", "❤", "🔥", "🥰", "👏", "😁", "🤯", "😱", "🎉", "🤩",
    "🙏", "👌", "😍", "🐳", "❤‍🔥", "💯", "🤣", "⚡", "🏆", "💘",
    "😘", "🤗", "😎", "🦄", "🆒", "🍓", "💋", "👀", "😇", "🫡",
]

BTN_ADD = "Add Bot"
BTN_MY = "My Bots"
BTN_ALL = "All Bots"
BTN_STOP = "Stop / Remove"
BTN_HELP = "Help"
BTN_OWNER = "Owner Panel"

TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bothost")

SESSION = None
TASKS = {}          # bot_id -> asyncio.Task
STATE = {}          # user_id -> "token" | "bc" | "ban"
USED = {}           # (chat_id, message_id) -> set(emojis already used)
USED_ORDER = deque()


# ----------------------------------------------------------------- storage
class Store:
    def __init__(self):
        self.d = {"users": {}, "bots": {}, "banned": [], "maintenance": False,
                  "backfill": {}, "last_backup": 0}
        self.col = None
        self.lock = asyncio.Lock()
        if MONGO_URI and MongoClient:
            self.col = MongoClient(MONGO_URI, serverSelectionTimeoutMS=8000).bothost.state

    def load(self):
        try:
            if self.col is not None:
                doc = self.col.find_one({"_id": "state"})
                if doc:
                    doc.pop("_id", None)
                    self.d.update(doc)
            elif os.path.exists(DATA_FILE):
                with open(DATA_FILE, "r", encoding="utf-8") as f:
                    self.d.update(json.load(f))
        except Exception as e:
            log.error("load error: %s", e)

    def _write(self, snap):
        if self.col is not None:
            self.col.replace_one({"_id": "state"}, dict(snap, _id="state"), upsert=True)
        else:
            with open(DATA_FILE + ".tmp", "w", encoding="utf-8") as f:
                json.dump(snap, f)
            os.replace(DATA_FILE + ".tmp", DATA_FILE)

    async def save(self):
        async with self.lock:
            snap = json.loads(json.dumps(self.d))
            try:
                await asyncio.to_thread(self._write, snap)
            except Exception as e:
                log.error("save error: %s", e)


S = Store()


# ----------------------------------------------------------------- telegram api
async def tg(token, method, **params):
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    total = params.get("timeout", 0) + 20
    data = {}
    for _ in range(2):
        try:
            async with SESSION.post(url, json=params, timeout=aiohttp.ClientTimeout(total=total)) as r:
                data = await r.json()
        except Exception as e:
            return {"ok": False, "error_code": 0, "description": str(e)}
        if data.get("ok") or data.get("error_code") != 429:
            return data
        await asyncio.sleep(data.get("parameters", {}).get("retry_after", 1) + 0.5)
    return data


def strip_style(o):
    if isinstance(o, dict):
        return {k: strip_style(v) for k, v in o.items() if k != "style"}
    if isinstance(o, list):
        return [strip_style(x) for x in o]
    return o


async def mcall(method, **p):
    """Master bot call. Coloured button 'style' reject ho to bina style ke retry."""
    r = await tg(MASTER_TOKEN, method, **p)
    if (not r.get("ok") and r.get("error_code") == 400 and "reply_markup" in p
            and "not modified" not in (r.get("description") or "").lower()):
        p["reply_markup"] = strip_style(p["reply_markup"])
        r = await tg(MASTER_TOKEN, method, **p)
    return r


async def send(chat, text, kb=None):
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = kb
    return await mcall("sendMessage", **p)


async def edit(chat, mid, text, kb=None):
    p = {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = kb
    return await mcall("editMessageText", **p)


# ----------------------------------------------------------------- helpers
def esc(s):
    return html.escape(str(s))


def is_owner(uid):
    return uid in OWNER_IDS


def can_manage(uid, b):
    return is_owner(uid) or b["owner_id"] == uid


def link_channel(b):
    return "https://t.me/%s?startchannel=true&admin=post_messages+edit_messages+delete_messages" % b["username"]


def link_group(b):
    return "https://t.me/%s?startgroup=true&admin=delete_messages+invite_users" % b["username"]


def main_kb(uid):
    rows = [
        [{"text": BTN_ADD, "style": "success"}, {"text": BTN_MY, "style": "primary"}],
        [{"text": BTN_ALL, "style": "primary"}, {"text": BTN_STOP, "style": "danger"}],
        [{"text": BTN_HELP}],
    ]
    if is_owner(uid):
        rows.insert(0, [{"text": BTN_OWNER, "style": "danger"}])
    return {"keyboard": rows, "resize_keyboard": True}


def add_buttons(b):
    return [
        {"text": "Add to Channel", "url": link_channel(b), "style": "success"},
        {"text": "Add to Group", "url": link_group(b), "style": "primary"},
    ]


# ----------------------------------------------------------------- lists / views
def view_list(uid, mode, page=0):
    allb = list(S.d["bots"].values())
    own = is_owner(uid)
    if mode == "mine":
        items = [b for b in allb if b["owner_id"] == uid]
        title = "<b>Your Bots</b>"
    elif mode == "admin" and own:
        items = allb
        title = "<b>Manage All Bots</b>"
    else:
        mode = "all"
        items = allb if own else [b for b in allb if b.get("active")]
        title = "<b>All Bots</b>\nBot chuno aur apne channel/group me add karo."
    items.sort(key=lambda b: b.get("added", 0))

    back = []
    if mode == "admin":
        back = [[{"text": "‹ Owner Panel", "callback_data": "o:home", "style": "primary"}]]
    if not items:
        return title + "\n\nKoi bot nahi mila.", {"inline_keyboard": back}

    pages = max(1, -(-len(items) // PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    chunk = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = ["%s  <i>(page %d/%d)</i>" % (title, page + 1, pages), ""]
    rows = []
    for i, b in enumerate(chunk, start=page * PAGE_SIZE + 1):
        st = "●" if b.get("active") else "○"
        if mode == "all":
            extra = (" · owner <code>%s</code>" % b["owner_id"]) if own else ""
            lines.append("%d. %s @%s — %s%s" % (i, st, esc(b["username"]), esc(b["name"]), extra))
            row = [
                {"text": "%d. + Channel" % i, "url": link_channel(b), "style": "success"},
                {"text": "%d. + Group" % i, "url": link_group(b), "style": "primary"},
            ]
            if own:
                row.append({"text": "Manage %d" % i, "callback_data": "m:%s:all" % b["id"], "style": "danger"})
            rows.append(row)
        else:
            lines.append("%d. %s @%s — %s" % (i, st, esc(b["username"]), esc(b["name"])))
            rows.append([{"text": "%s @%s" % (st, b["username"]),
                          "callback_data": "m:%s:%s" % (b["id"], mode), "style": "primary"}])
    nav = []
    if page > 0:
        nav.append({"text": "‹ Prev", "callback_data": "pg:%s:%d" % (mode, page - 1)})
    if page < pages - 1:
        nav.append({"text": "Next ›", "callback_data": "pg:%s:%d" % (mode, page + 1), "style": "primary"})
    if nav:
        rows.append(nav)
    rows.extend(back)
    return "\n".join(lines), {"inline_keyboard": rows}


def view_manage(b, mode):
    st = "● Running" if b.get("active") else "○ Stopped"
    text = ("<b>@%s</b>\nName: %s\nStatus: %s\nOwner ID: <code>%s</code>\n"
            "Reaction: har message par random big emoji" %
            (esc(b["username"]), esc(b["name"]), st, b["owner_id"]))
    if b.get("active"):
        toggle = {"text": "Stop", "callback_data": "sp:%s:%s" % (b["id"], mode), "style": "danger"}
    else:
        toggle = {"text": "Start", "callback_data": "st:%s:%s" % (b["id"], mode), "style": "success"}
    kb = {"inline_keyboard": [
        [toggle, {"text": "Remove", "callback_data": "rm:%s:%s" % (b["id"], mode), "style": "danger"}],
        add_buttons(b),
        [{"text": "‹ Back", "callback_data": "pg:%s:0" % mode, "style": "primary"}],
    ]}
    return text, kb


def owner_panel():
    m = S.d["maintenance"]
    text = "<b>Owner Panel</b>"
    kb = {"inline_keyboard": [
        [{"text": "Stats", "callback_data": "o:stats", "style": "primary"},
         {"text": "Broadcast", "callback_data": "o:bc", "style": "success"}],
        [{"text": "Manage All Bots", "callback_data": "pg:admin:0", "style": "primary"},
         {"text": "Ban / Unban", "callback_data": "o:ban", "style": "danger"}],
        [{"text": "Backup Now", "callback_data": "o:backup", "style": "success"},
         {"text": "Restore", "callback_data": "o:restore", "style": "danger"}],
        [{"text": "Maintenance: %s" % ("ON" if m else "OFF"), "callback_data": "o:maint",
          "style": "danger" if m else "success"}],
    ]}
    return text, kb


# ----------------------------------------------------------------- bot runners
def start_bot(bid):
    t = TASKS.get(bid)
    if t and not t.done():
        return
    TASKS[bid] = asyncio.create_task(hosted_loop(bid))


def stop_bot(bid):
    t = TASKS.pop(bid, None)
    if t:
        t.cancel()


async def react_once(token, chat_id, mid, used=None):
    """Ek message par reaction. Return: ok | missing | fatal | fail"""
    for attempt in range(6):
        pool = [e for e in REACTIONS if not used or e not in used] or REACTIONS
        emoji = random.choice(pool)
        if used is not None:
            used.add(emoji)
        r = await tg(token, "setMessageReaction", chat_id=chat_id, message_id=mid,
                     reaction=[{"type": "emoji", "emoji": emoji}], is_big=True)
        if r.get("ok"):
            return "ok"
        code = r.get("error_code") or 0
        d = (r.get("description") or "").lower()
        if "reaction_invalid" in d or "reaction_empty" in d:
            continue                                  # dusra emoji try
        if code == 0 or code >= 500:
            await asyncio.sleep(2 + attempt)          # network / server issue: retry
            continue
        if code == 400 and ("message to react not found" in d or "message_id_invalid" in d
                            or "message not found" in d or "message can't be" in d):
            return "missing"
        if code in (401, 403) or "chat not found" in d or "not enough rights" in d \
                or "chat_admin_required" in d or "kicked" in d:
            return "fatal"
        log.warning("react fail %s/%s: %s", chat_id, mid, d)
        return "fail"
    return "fail"


async def backfill_chat(bid, token, chat_id):
    """Purane posts (id 1 se aage) par reaction. Progress save hota hai, restart par resume."""
    key = "%s:%s" % (bid, chat_id)
    rec = S.d["backfill"].get(key)
    if not rec or rec.get("done"):
        return
    mid = int(rec.get("next", 1))
    misses = 0
    count = 0
    log.info("backfill start %s from %s", key, mid)
    try:
        while mid <= BACKFILL_MAX_ID:
            stop = rec.get("stop")
            if stop and mid >= stop:
                break
            res = await react_once(token, chat_id, mid)
            if res == "fatal":
                log.info("backfill %s: access nahi, ruk gaya", key)
                return                                   # done nahi karte, baad me resume ho sakta hai
            misses = misses + 1 if res == "missing" else 0
            if misses >= BACKFILL_MISS_STOP:
                break
            mid += 1
            count += 1
            rec["next"] = mid
            if count % 50 == 0:
                await S.save()
            await asyncio.sleep(BACKFILL_DELAY)
        rec["done"] = True
        await S.save()
        log.info("backfill done %s (till id %s)", key, mid)
    except asyncio.CancelledError:
        rec["next"] = mid
        raise


async def hosted_loop(bid):
    b = S.d["bots"].get(bid)
    if not b:
        return
    token = b["token"]
    await tg(token, "deleteWebhook")
    offset = None
    bf = {}      # chat_id -> backfill task
    log.info("started @%s", b["username"])

    def ensure_backfill(chat, live_mid=None):
        cid = chat["id"]
        if chat.get("type") == "private":
            return
        key = "%s:%s" % (bid, cid)
        rec = S.d["backfill"].get(key)
        if rec is None:
            rec = {"next": 1, "done": False}
            S.d["backfill"][key] = rec
        if live_mid and not rec.get("stop") and not rec.get("done"):
            rec["stop"] = live_mid            # isse purane ids backfill honge, naye live handle
        t = bf.get(cid)
        if not rec.get("done") and (t is None or t.done()):
            bf[cid] = asyncio.create_task(backfill_chat(bid, token, cid))

    # restart ke baad adhoore backfill resume
    for key, rec in list(S.d["backfill"].items()):
        kb, _, kc = key.partition(":")
        if kb == bid and not rec.get("done"):
            try:
                ensure_backfill({"id": int(kc), "type": "channel"})
            except ValueError:
                pass
    try:
        while True:
            try:
                p = {"timeout": 25, "allowed_updates": ["message", "channel_post", "my_chat_member"]}
                if offset:
                    p["offset"] = offset
                r = await tg(token, "getUpdates", **p)
                if not r.get("ok"):
                    code = r.get("error_code")
                    if code == 401:
                        b["active"] = False
                        await S.save()
                        for o in OWNER_IDS + [b["owner_id"]]:
                            await send(o, "Alert: @%s ka token invalid/revoked ho gaya, bot band kar diya." % esc(b["username"]))
                        return
                    await asyncio.sleep(5 if code == 409 else 3)
                    continue
                for u in r["result"]:
                    offset = u["update_id"] + 1
                    msg = u.get("message") or u.get("channel_post")
                    if msg:
                        asyncio.create_task(handle_hosted(token, msg))
                        if msg["chat"]["type"] != "private":
                            ensure_backfill(msg["chat"], msg.get("message_id"))
                    mc = u.get("my_chat_member")
                    if mc and mc["chat"]["type"] != "private":
                        if mc.get("new_chat_member", {}).get("status") in ("administrator", "member"):
                            ensure_backfill(mc["chat"])
                if r["result"]:
                    await S.save()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("hosted loop %s: %s", bid, e)
                await asyncio.sleep(3)
    finally:
        for t in bf.values():
            t.cancel()


async def handle_hosted(token, msg):
    try:
        chat = msg["chat"]
        if chat["type"] == "private":
            if (msg.get("text") or "").startswith("/start"):
                await tg(token, "sendMessage", chat_id=chat["id"],
                         text="Main ek auto-reaction bot hoon.\nMujhe apne channel/group me admin banao, "
                              "main har post par reaction dunga.")
            return
        await asyncio.sleep(random.uniform(0.4, 3.0))   # natural lage
        key = (chat["id"], msg["message_id"])
        if key not in USED:
            USED[key] = set()
            USED_ORDER.append(key)
            if len(USED_ORDER) > 1500:
                USED.pop(USED_ORDER.popleft(), None)
        await react_once(token, chat["id"], msg["message_id"], USED[key])
    except Exception as e:
        log.error("react error: %s", e)


# ----------------------------------------------------------------- backup / restore
async def send_document(chat, raw, filename, caption=""):
    url = "https://api.telegram.org/bot%s/sendDocument" % MASTER_TOKEN
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat))
    form.add_field("caption", caption)
    form.add_field("parse_mode", "HTML")
    form.add_field("document", raw, filename=filename, content_type="application/json")
    try:
        async with SESSION.post(url, data=form, timeout=aiohttp.ClientTimeout(total=120)) as r:
            return await r.json()
    except Exception as e:
        return {"ok": False, "description": str(e)}


async def do_backup(reason="Auto backup"):
    raw = json.dumps(S.d, ensure_ascii=False, indent=1).encode("utf-8")
    name = "backup_%s.json" % time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    cap = "<b>%s</b>\nBots: %d | Users: %d\nIs file me sabhi bot tokens hain, kisi ko share mat karna." % (
        esc(reason), len(S.d["bots"]), len(S.d["users"]))
    ok = 0
    for o in OWNER_IDS:
        r = await send_document(o, raw, name, cap)
        if r.get("ok"):
            ok += 1
        else:
            log.error("backup send fail %s: %s", o, r.get("description"))
    if ok:
        S.d["last_backup"] = time.time()
        await S.save()
    return ok


async def backup_loop():
    while True:
        last = S.d.get("last_backup") or 0
        wait = max(300, last + BACKUP_EVERY - time.time()) if last else 300
        await asyncio.sleep(wait)
        try:
            if S.d["bots"] or S.d["users"]:
                await do_backup("Auto backup (24h)")
        except Exception as e:
            log.error("backup loop: %s", e)
            await asyncio.sleep(600)


async def do_restore(uid, m):
    chat = m["chat"]["id"]
    STATE.pop(uid, None)
    doc = m.get("document") or {}
    if doc.get("file_size", 0) > 20 * 1024 * 1024:
        await send(chat, "File bahut badi hai.", main_kb(uid))
        return
    r = await tg(MASTER_TOKEN, "getFile", file_id=doc.get("file_id", ""))
    if not r.get("ok"):
        await send(chat, "File download nahi hui. Dubara try karo.", main_kb(uid))
        return
    try:
        url = "https://api.telegram.org/file/bot%s/%s" % (MASTER_TOKEN, r["result"]["file_path"])
        async with SESSION.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
            data = json.loads((await resp.read()).decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("bots"), dict):
            raise ValueError("bots missing")
    except Exception as e:
        await send(chat, "Ye valid backup file nahi hai (%s)." % esc(e), main_kb(uid))
        return
    bots = {k: v for k, v in data["bots"].items()
            if isinstance(v, dict) and v.get("token") and v.get("id") and "owner_id" in v}
    for bid in list(TASKS):
        stop_bot(bid)
    new = {"users": {}, "bots": {}, "banned": [], "maintenance": False, "backfill": {}, "last_backup": 0}
    new.update({k: v for k, v in data.items() if k in new})
    new["bots"] = bots
    S.d.clear()
    S.d.update(new)
    await S.save()
    running = 0
    for bid, b in S.d["bots"].items():
        if b.get("active"):
            start_bot(bid)
            running += 1
    await send(chat, "<b>Restore complete</b>\nBots: %d (active: %d)\nUsers: %d\nBanned: %d" %
               (len(bots), running, len(S.d["users"]), len(S.d["banned"])), main_kb(uid))


# ----------------------------------------------------------------- keep-alive
async def ping_loop():
    if not SELF_URL:
        log.info("keep-alive off: RENDER_EXTERNAL_URL / SELF_URL set nahi hai")
        return
    url = SELF_URL.rstrip("/") + "/ping"
    log.info("keep-alive ping on: %s", url)
    while True:
        await asyncio.sleep(PING_EVERY)
        try:
            async with SESSION.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                await r.read()
        except Exception as e:
            log.warning("ping fail: %s", e)


# ----------------------------------------------------------------- master: messages
async def notify_owners(text):
    for o in OWNER_IDS:
        await send(o, text)


async def add_bot(uid, m, text):
    chat = m["chat"]["id"]
    await tg(MASTER_TOKEN, "deleteMessage", chat_id=chat, message_id=m["message_id"])  # token chat se hata do
    if not TOKEN_RE.match(text):
        await send(chat, "Ye token jaisa nahi lag raha. BotFather wala poora token bhejo (ya /start).")
        return
    if text == MASTER_TOKEN or any(b["token"] == text for b in S.d["bots"].values()):
        STATE.pop(uid, None)
        await send(chat, "Ye bot already host hai.", main_kb(uid))
        return
    mine = sum(1 for b in S.d["bots"].values() if b["owner_id"] == uid)
    if not is_owner(uid) and mine >= MAX_BOTS_PER_USER:
        STATE.pop(uid, None)
        await send(chat, "Limit poori: max %d bots." % MAX_BOTS_PER_USER, main_kb(uid))
        return
    r = await tg(text, "getMe")
    if not r.get("ok"):
        await send(chat, "Token galat ya revoked hai. Dubara bhejo (ya /start).")
        return
    info = r["result"]
    bid = str(info["id"])
    if bid in S.d["bots"]:
        STATE.pop(uid, None)
        await send(chat, "Ye bot already host hai.", main_kb(uid))
        return
    b = {"id": bid, "token": text, "username": info.get("username", ""), "name": info.get("first_name", ""),
         "owner_id": uid, "active": True, "added": time.time()}
    S.d["bots"][bid] = b
    await S.save()
    start_bot(bid)
    STATE.pop(uid, None)
    await send(chat, "<b>@%s</b> host ho gaya aur ON hai.\n\nAb isse apne channel/group me <b>admin</b> bana do, "
                     "har message par ye reaction dega." % esc(b["username"]),
               {"inline_keyboard": [add_buttons(b)]})
    await send(chat, "Menu", main_kb(uid))
    await notify_owners("New bot: @%s\nBy: <code>%s</code>" % (esc(b["username"]), uid))


async def do_broadcast(uid, m):
    chat = m["chat"]["id"]
    STATE.pop(uid, None)
    await send(chat, "Broadcast shuru...")
    ok = fail = 0
    for u in list(S.d["users"]):
        r = await tg(MASTER_TOKEN, "copyMessage", chat_id=int(u), from_chat_id=chat, message_id=m["message_id"])
        if r.get("ok"):
            ok += 1
        else:
            fail += 1
        await asyncio.sleep(0.06)
    await send(chat, "Done. Sent: %d | Failed: %d" % (ok, fail), main_kb(uid))


async def handle_message(m):
    if m["chat"]["type"] != "private" or "from" not in m:
        return
    uid = m["from"]["id"]
    chat = m["chat"]["id"]
    text = (m.get("text") or "").strip()
    if uid in S.d["banned"] and not is_owner(uid):
        return
    key = str(uid)
    if key not in S.d["users"]:
        S.d["users"][key] = {"name": m["from"].get("first_name", ""), "joined": time.time()}
        await S.save()
    if S.d["maintenance"] and not is_owner(uid):
        await send(chat, "Bot maintenance me hai, thodi der baad aao.")
        return
    state = STATE.get(uid)

    if text.startswith("/start") or text == "/cancel":
        STATE.pop(uid, None)
        await send(chat, "<b>Welcome %s!</b>\n\nApna bot token do, main use host kar dunga aur wo "
                         "tumhare channel/group ke har message par <b>random reaction</b> dega.\n\n"
                         "Neeche menu se chuno." % esc(m["from"].get("first_name", "")), main_kb(uid))
    elif text == BTN_ADD:
        STATE[uid] = "token"
        await send(chat, "@BotFather se mila apne bot ka <b>token</b> bhejo.\n(Cancel: /cancel)")
    elif text == BTN_MY:
        STATE.pop(uid, None)
        t, kb = view_list(uid, "mine", 0)
        await send(chat, t, kb)
    elif text == BTN_ALL:
        STATE.pop(uid, None)
        t, kb = view_list(uid, "all", 0)
        await send(chat, t, kb)
    elif text == BTN_STOP:
        STATE.pop(uid, None)
        t, kb = view_list(uid, "mine", 0)
        await send(chat, "Jis bot ko stop/remove karna hai use chuno.\n\n" + t, kb)
    elif text == BTN_HELP:
        await send(chat, "<b>Help</b>\n\n1. Add Bot se token do\n2. Bot ko channel/group me <b>admin</b> banao\n"
                         "3. Channel settings me <b>Reactions</b> ON rakho\n\n"
                         "Jitne zyada bots add karoge, ek post par utne alag-alag reactions aayenge.")
    elif text == BTN_OWNER and is_owner(uid):
        STATE.pop(uid, None)
        t, kb = owner_panel()
        await send(chat, t, kb)
    elif state == "restore" and is_owner(uid):
        if m.get("document"):
            await do_restore(uid, m)
        else:
            await send(chat, "Backup <b>.json file</b> bhejo (ya /cancel).")
    elif state == "token":
        await add_bot(uid, m, text)
    elif state == "bc" and is_owner(uid):
        await do_broadcast(uid, m)
    elif state == "ban" and is_owner(uid):
        STATE.pop(uid, None)
        if not text.lstrip("-").isdigit():
            await send(chat, "Sirf numeric user ID bhejo.", main_kb(uid))
            return
        t = int(text)
        if t in S.d["banned"]:
            S.d["banned"].remove(t)
            msg = "Unbanned <code>%d</code>" % t
        else:
            S.d["banned"].append(t)
            msg = "Banned <code>%d</code>" % t
        await S.save()
        await send(chat, msg, main_kb(uid))
    else:
        await send(chat, "Menu se option chuno.", main_kb(uid))


# ----------------------------------------------------------------- master: callbacks
async def show_manage(uid, chat, mid, bid, mode):
    b = S.d["bots"].get(bid)
    if not b or not can_manage(uid, b):
        await edit(chat, mid, "Bot nahi mila.")
        return
    t, kb = view_manage(b, mode)
    await edit(chat, mid, t, kb)


async def handle_callback(cq):
    uid = cq["from"]["id"]
    msg = cq.get("message")
    await tg(MASTER_TOKEN, "answerCallbackQuery", callback_query_id=cq["id"])
    if not msg or (uid in S.d["banned"] and not is_owner(uid)):
        return
    chat = msg["chat"]["id"]
    mid = msg["message_id"]
    p = (cq.get("data") or "").split(":")
    c = p[0]

    if c == "pg":
        t, kb = view_list(uid, p[1], int(p[2]))
        await edit(chat, mid, t, kb)
    elif c == "m":
        await show_manage(uid, chat, mid, p[1], p[2])
    elif c in ("sp", "st", "rm", "rmy"):
        bid = p[1]
        mode = p[2] if len(p) > 2 else "mine"
        b = S.d["bots"].get(bid)
        if not b or not can_manage(uid, b):
            await edit(chat, mid, "Bot nahi mila.")
            return
        if c == "sp":
            b["active"] = False
            stop_bot(bid)
            await S.save()
            await show_manage(uid, chat, mid, bid, mode)
        elif c == "st":
            b["active"] = True
            await S.save()
            start_bot(bid)
            await show_manage(uid, chat, mid, bid, mode)
        elif c == "rm":
            await edit(chat, mid, "Pakka <b>@%s</b> ko remove karna hai?" % esc(b["username"]),
                       {"inline_keyboard": [[
                           {"text": "Yes, remove", "callback_data": "rmy:%s:%s" % (bid, mode), "style": "danger"},
                           {"text": "Cancel", "callback_data": "m:%s:%s" % (bid, mode), "style": "primary"}]]})
        else:
            stop_bot(bid)
            S.d["bots"].pop(bid, None)
            await S.save()
            await edit(chat, mid, "@%s remove ho gaya." % esc(b["username"]),
                       {"inline_keyboard": [[{"text": "‹ Back", "callback_data": "pg:%s:0" % mode,
                                              "style": "primary"}]]})
    elif c == "o" and is_owner(uid):
        act = p[1]
        if act == "home":
            t, kb = owner_panel()
            await edit(chat, mid, t, kb)
        elif act == "stats":
            running = sum(1 for k, t in TASKS.items() if not t.done())
            text = ("<b>Stats</b>\n\nUsers: %d\nHosted bots: %d\nRunning now: %d\nBanned: %d\nLast backup: %s" %
                    (len(S.d["users"]), len(S.d["bots"]), running, len(S.d["banned"]),
                     time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(S.d["last_backup"]))
                     if S.d.get("last_backup") else "never"))
            await edit(chat, mid, text, {"inline_keyboard": [[
                {"text": "‹ Owner Panel", "callback_data": "o:home", "style": "primary"}]]})
        elif act == "bc":
            STATE[uid] = "bc"
            await send(chat, "Wo message bhejo jo sabhi users ko bhejna hai (text/photo/video sab chalega).\n"
                             "Cancel: /cancel")
        elif act == "ban":
            STATE[uid] = "ban"
            await send(chat, "Ban/Unban ke liye user ID bhejo (toggle hoga).\nCancel: /cancel")
        elif act == "backup":
            n = await do_backup("Manual backup")
            await send(chat, "Backup bhej diya (%d owner)." % n if n else "Backup nahi bhej paya, logs dekho.")
        elif act == "restore":
            STATE[uid] = "restore"
            await send(chat, "<b>Restore</b>\nPurana backup <b>.json</b> file bhejo. Current data replace ho jayega "
                             "aur saare bots wapas ON ho jayenge.\nCancel: /cancel")
        elif act == "maint":
            S.d["maintenance"] = not S.d["maintenance"]
            await S.save()
            t, kb = owner_panel()
            await edit(chat, mid, t, kb)


# ----------------------------------------------------------------- main loops
async def safe(coro):
    try:
        await coro
    except Exception as e:
        log.exception("handler error: %s", e)


async def master_loop():
    await tg(MASTER_TOKEN, "deleteWebhook")
    offset = None
    log.info("master bot started")
    while True:
        p = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
        if offset:
            p["offset"] = offset
        r = await tg(MASTER_TOKEN, "getUpdates", **p)
        if not r.get("ok"):
            log.error("master getUpdates: %s", r)
            await asyncio.sleep(5)
            continue
        for u in r["result"]:
            offset = u["update_id"] + 1
            if "message" in u:
                asyncio.create_task(safe(handle_message(u["message"])))
            elif "callback_query" in u:
                asyncio.create_task(safe(handle_callback(u["callback_query"])))


async def health(_):
    return web.Response(text="Bot host is running")


async def ping(_):
    return web.Response(text="pong")


async def main():
    global SESSION
    if not MASTER_TOKEN:
        raise SystemExit("MASTER_TOKEN environment variable set karo (Render > Environment).")
    SESSION = aiohttp.ClientSession()
    runner = None
    try:
        await asyncio.to_thread(S.load)
        S.d.setdefault("backfill", {})
        S.d.setdefault("last_backup", 0)
        # Health server optional hai. Agar port pehle se busy hai (jaise host bot
        # ke andar chalate waqt), to skip kar dete hain, bot phir bhi chalega.
        if ENABLE_WEB:
            try:
                app = web.Application()
                app.router.add_get("/", health)
                app.router.add_get("/ping", ping)
                runner = web.AppRunner(app)
                await runner.setup()
                await web.TCPSite(runner, "0.0.0.0", PORT).start()
                log.info("web server on port %s", PORT)
            except OSError as e:
                log.warning("web server skip (port %s busy): %s", PORT, e)
                if runner:
                    await runner.cleanup()
                runner = None
        for bid, b in S.d["bots"].items():
            if b.get("active"):
                start_bot(bid)
        bg = [asyncio.create_task(backup_loop()), asyncio.create_task(ping_loop())]
        await master_loop()
    finally:
        for t in locals().get("bg", []):
            t.cancel()
        for t in list(TASKS.values()):
            t.cancel()
        if runner:
            await runner.cleanup()
        await SESSION.close()


if __name__ == "__main__":
    asyncio.run(main())
