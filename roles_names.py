"""الاسم العربي للطالبة: يُسأل عنه مرة واحدة من كان اسم حسابها في تيليغرام بغير العربية، ثم يُستعمل دائمًا.

يُربط الاسم بمعرّف الحساب فلا يتأثر بتغيير اسمه. ما تكتبه الإدارة في اللوحة (source=admin) يغلب ما كتبته الطالبة.
لا يتوقف أخذ الدور على الجواب: من لم تجب يبقى اسم حسابها، وتُسأل في الجلسة التالية.
"""
import asyncio
import html
import re
import time
import unicodedata
from contextlib import closing
from datetime import datetime

import requests
from telegram import ForceReply
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import MessageHandler, filters

import roles_module as R

ASK_MINUTES = 20            # سؤال بلا جواب يُحذف بعدها كي لا تتراكم الرسائل
MAX_LEN, MAX_WORDS = 40, 5
SYNC_SECONDS = 60
AR = re.compile(r"[\u0621-\u064A]")
PREFIX = re.compile(r"^(?:(?:ا|أ|إ)سمي|(?:ا|أ)نا)\s+")
NOT_NAMES = {"نعم", "لا", "حاضر", "حاضرة", "تم", "شكرا", "شكرًا", "السلام عليكم", "وعليكم السلام", "السلام عليكم ورحمة الله وبركاته"}


def _latin(name):
    """في الاسم حرف لاتيني واحد على الأقل، ولو مزخرفًا. الرموز وبقية الزخارف لا تُحسب."""
    return any(c.isalpha() and unicodedata.name(c, "").startswith("LATIN") for c in unicodedata.normalize("NFKC", name or ""))


def is_arabic(name):
    """اسم عربي خالص. «Nour 🤲 الله يرحمك» ليس كذلك: فيه عبارة عربية والاسم نفسه لاتيني."""
    return len(AR.findall(name or "")) >= 2 and not _latin(name)


def clean(text):
    """الاسم كما كتبته، أو None إن لم يكن اسمًا بحروف عربية."""
    name = PREFIX.sub("", " ".join((text or "").split())).strip(" .،,:؛!")
    if not is_arabic(name) or re.search(r"[A-Za-z@/<>]", name) or name in NOT_NAMES:
        return None
    return name if len(name) <= MAX_LEN and len(name.split()) <= MAX_WORDS else None


def known(db, user_id):
    r = db.execute("SELECT name FROM student_names WHERE user_id=?", (user_id,)).fetchone()
    return r["name"] if r else None


def name_of(db, user):
    return known(db, user.id) or user.full_name or "مشاركة"


def _rename_live(db, user_id, name):
    """يحدّث الاسم في الجلسات الجارية؛ يعيد معرّفاتها. الجلسات المنتهية تبقى كما نُشرت."""
    ids = [r[0] for r in db.execute("""SELECT s.id FROM sessions s JOIN entries e ON e.session_id=s.id
                                       WHERE e.user_id=? AND e.display_name<>? AND s.status<>'finished'""", (user_id, name))]
    db.executemany("UPDATE entries SET display_name=? WHERE session_id=? AND user_id=?", [(name, sid, user_id) for sid in ids])
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='class_members'").fetchone():
        db.execute("UPDATE class_members SET display_name=? WHERE user_id=?", (name, user_id))
    return ids


def _show(ctx, ids):
    for sid in ids:
        R.schedule_push(sid)
        R.request_refresh(ctx, sid)


async def ask_if_needed(ctx, sid, user):
    """بعد تسجيل الدور: سؤال واحد في الجلسة لمن لا يُعرف لها اسم عربي."""
    with closing(R.db_connect()) as db:
        if is_arabic(user.full_name) or known(db, user.id) or db.execute(
                "SELECT 1 FROM name_asks WHERE session_id=? AND user_id=?", (sid, user.id)).fetchone():
            return
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        db.execute("INSERT INTO name_asks(session_id,user_id,chat_id,created_at) VALUES(?,?,?,?)", (sid, user.id, s["chat_id"], R.now_iso()))
        db.commit()
    await _send(ctx, s, user.id, user.full_name, "اكتبي اسمك بالعربية ردًّا على هذه الرسالة.")


async def _send(ctx, s, user_id, shown, text):
    msg = await ctx.bot.send_message(
        s["chat_id"], f'\u200f🌹 <a href="tg://user?id={int(user_id)}">{html.escape(shown or "أختنا الكريمة")}</a>\n\n\u200f✍️ <b>{text}</b>',
        parse_mode=ParseMode.HTML, reply_markup=ForceReply(selective=True, input_field_placeholder="اسمك بالعربية"), **R.session_scope(s))
    with closing(R.db_connect()) as db:
        db.execute("UPDATE name_asks SET message_id=?,created_at=? WHERE session_id=? AND user_id=?", (msg.message_id, R.now_iso(), s["id"], user_id))
        db.commit()


async def _drop(ctx, chat_id, message_id):
    if message_id:
        try:
            await ctx.bot.delete_message(chat_id, message_id)
        except TelegramError:
            pass                                          # حُذفت، أو لا يملك البوت صلاحية الحذف


async def on_reply(update, context):
    m = update.effective_message
    user = update.effective_user
    if not m or not user or not m.reply_to_message:
        return
    chat = update.effective_chat.id
    with closing(R.db_connect()) as db:
        a = db.execute("SELECT * FROM name_asks WHERE chat_id=? AND message_id=? AND user_id=?",
                       (chat, m.reply_to_message.message_id, user.id)).fetchone()
        if not a:                                         # رد عادي، أو جواب غيرها عنها
            return
        s = db.execute("SELECT * FROM sessions WHERE id=?", (a["session_id"],)).fetchone()
        name, ids = clean(m.text), []
        if name:
            db.execute("""INSERT INTO student_names(user_id,name,source,updated_at) VALUES(?,?,'self',?)
                          ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,updated_at=excluded.updated_at WHERE source='self'""",
                       (user.id, name, R.now_iso()))
            name = known(db, user.id)
            ids = _rename_live(db, user.id, name)
            db.execute("UPDATE name_asks SET message_id=NULL WHERE session_id=? AND user_id=?", (a["session_id"], user.id))
            db.commit()
    await _drop(context, chat, m.message_id)
    await _drop(context, chat, a["message_id"])
    if name:
        _show(context, ids)
    elif s["status"] != "finished":
        await _send(context, s, user.id, user.full_name, "اكتبي اسمك فقط، بحروف عربية، ردًّا على هذه الرسالة.")


# ───────────── أسماء الإدارة من اللوحة ─────────────
_sync = {"at": 0.0, "v": ""}


def _fetch(v):
    r = requests.get(f"{R.PANEL_URL}/api/students/names.json", params={"v": v}, timeout=8, headers={"Authorization": f"Bearer {R.PANEL_API_KEY}"})
    if r.status_code == 404:                              # لوحة أقدم من 2.42.0
        return None
    r.raise_for_status()
    return r.json()


def apply_admin_names(names):
    """يطابق أسماء الإدارة بما في اللوحة؛ يعيد الجلسات الجارية التي تغيّر فيها اسم."""
    want = {int(k): str(v).strip()[:60] for k, v in names.items() if str(v).strip()}
    ids = set()
    with closing(R.db_connect()) as db:
        have = {r["user_id"]: r["name"] for r in db.execute("SELECT user_id,name FROM student_names WHERE source='admin'")}
        for uid, name in want.items():
            if have.get(uid) != name:
                db.execute("INSERT OR REPLACE INTO student_names(user_id,name,source,updated_at) VALUES(?,?,'admin',?)", (uid, name, R.now_iso()))
                ids |= set(_rename_live(db, uid, name))
        db.executemany("DELETE FROM student_names WHERE user_id=? AND source='admin'", [(u,) for u in have if u not in want])
        db.commit()
    return ids


async def sync(ctx):
    if not R.panel_enabled() or (_sync["at"] and time.monotonic() - _sync["at"] < SYNC_SECONDS):
        return
    _sync["at"] = time.monotonic()
    try:
        body = await asyncio.to_thread(_fetch, _sync["v"])
    except Exception as exc:
        R.log.warning("تعذرت قراءة أسماء الطالبات من اللوحة: %s", exc)
        return
    if body and isinstance(body.get("names"), dict):       # غياب names: لم يتغير شيء
        _show(ctx, apply_admin_names(body["names"]))
        _sync["v"] = str(body.get("v") or "")


async def expire(ctx, now):
    with closing(R.db_connect()) as db:
        rows = [a for a in db.execute("""SELECT a.*,s.status FROM name_asks a JOIN sessions s ON s.id=a.session_id WHERE a.message_id IS NOT NULL""")
                if a["status"] == "finished" or (now - datetime.fromisoformat(a["created_at"])).total_seconds() > ASK_MINUTES * 60]
        db.executemany("UPDATE name_asks SET message_id=NULL WHERE session_id=? AND user_id=?", [(a["session_id"], a["user_id"]) for a in rows])
        db.commit()
    for a in rows:
        await _drop(ctx, a["chat_id"], a["message_id"])


def register(application, groups_only):
    """في مجموعة معالجات مستقلة (-3) كي لا تحجب بقية معالجات الرسائل ولا تحجبها."""
    application.add_handler(MessageHandler(groups_only & filters.REPLY & filters.TEXT & ~filters.COMMAND, on_reply, block=False), group=-3)
