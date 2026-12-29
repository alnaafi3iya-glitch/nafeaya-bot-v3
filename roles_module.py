"""إضافة إدارة أدوار الحصص إلى تطبيق تيليغرام قائم.

بعد بناء application وقبل تشغيله أو تسجيل أي معالج عام للأزرار،
استدعي register_roles(application) من ملف بوت التذكير.
إذا استُخدم معالج عام للأزرار، سجّليه بعدها ضمن المجموعة نفسها (0 افتراضيًا)
أو استثني منه بيانات الأزرار التي تبدأ بـ roles:.

متغيرات البيئة الخاصة بهذه الإضافة
    ROLES_ADMIN_IDS: معرّفات الإدارة مفصولة بفواصل، مطلوب.
    ROLES_ALLOWED_CHAT_IDS: معرّفات المجموعات المسموح لها؛ يمكن تخصيصها لمجموعة الاختبار.
    ROLES_DB_PATH: مسار SQLite مستقل، الافتراضي /data/roles.db.
    ROLES_TIMEZONE: المنطقة الزمنية للتقارير، الافتراضي Asia/Riyadh.
    ROLES_DEFAULT_CAPACITY: الحد الأساسي الافتراضي، 15.
    PANEL_URL / PANEL_API_KEY: عنوان اللوحة ومفتاحها؛ إن ضُبطا أُرسلت لقطة كل جلسة إلى اللوحة بعد كل تغيير.
    ROLES_TELEGRAM_ADMINS: true (الافتراضي) تُعدّ مشرفات المجموعة في تيليغرام مديرات للجلسات؛ false لتعطيله.

الأوامر داخل المجموعة أو الموضوع
    /roles_open اسم الحصة
    /roles_name اسم الحصة
    /roles_limit 15
    /roles_add اسم الطالبة (تسجيل دور لمن لم تستطع التسجيل بنفسها)
    /roles_assign و /roles_unassign بالرد على رسالة المعلمة
    /roles_setsticker open أو next أو finish بالرد على الملصق

تحتاج الإضافة إلى python-telegram-bot وpytz. استخدمي قاعدة اختبار مستقلة
عند التجربة، وتأكدي من صلاحية البوت لإرسال الرسائل وتثبيتها في المجموعة.
"""

import asyncio
import html
import re
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytz
import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, filters

log = logging.getLogger(__name__)

CALL_EMOJI = "🔔"      # يسبق اسم الطالبة المستدعاة
FLORAL_DIVIDER = "\u200f⋆⊱༻𖥸༺⊰⋆"
# تيليغرام يحذف الأسطر الفارغة في بداية الرسالة، فيُستعمل حرف فارغ مرئي الارتفاع
BLANK_LINE = "\u2800"
STAR_DIVIDER = "\u200f✦•┈๑⋅⋯ ⋯⋅๑┈•✦"
# Retained as a wider option for layouts with more space.
HEART_DIVIDER = "\u200f₊˚ ‿︵‿︵‿︵୨୧ · · ♡ · · ୨୧‿︵‿︵‿︵ ˚₊"

# علامة اليمين-إلى-اليسار تثبّت حواف الأسطر التي تبدأ برمز تعبيري.
# لا نستعمل blockquote: يلصقه تيليغرام باليسار بينما بقية الأسطر محاذية لليمين.
SCHOOL_HEADER = (
    "\u200f✨﷽✨\n\u200f<b>المدرسة النافعية</b>",
    "",
)


def read_ids(name):
    raw = os.getenv(name, "").replace("،", ",")
    return {int(value.strip()) for value in raw.split(",") if value.strip()}



def db_connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def column_names(db, table):
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def add_column(db, table, definition):
    name = definition.split()[0]
    if name not in column_names(db, table):
        db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def init_db():
    with closing(db_connect()) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          session_key TEXT NOT NULL UNIQUE,
          chat_id INTEGER NOT NULL,
          course TEXT NOT NULL,
          teacher TEXT,
          riwaya TEXT,
          starts_at TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open',
          message_id INTEGER,
          created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS entries(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
          user_id INTEGER NOT NULL,
          display_name TEXT NOT NULL,
          username TEXT,
          queue_type TEXT NOT NULL DEFAULT 'main',
          position INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'waiting',
          registered_at TEXT NOT NULL,
          UNIQUE(session_id,user_id),
          UNIQUE(session_id,position));
        CREATE TABLE IF NOT EXISTS topic_settings(
          chat_id INTEGER NOT NULL,
          thread_id INTEGER NOT NULL,
          title TEXT NOT NULL,
          capacity INTEGER NOT NULL DEFAULT 15,
          waitlist_open INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY(chat_id,thread_id));
        CREATE TABLE IF NOT EXISTS topic_staff(
          chat_id INTEGER NOT NULL,
          thread_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL,
          display_name TEXT NOT NULL,
          added_by INTEGER NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY(chat_id,thread_id,user_id));
        CREATE TABLE IF NOT EXISTS panel_pending(
          session_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS panel_cmd_done(           -- أوامر اللوحة المنفَّذة: تمنع تنفيذ أمر مرتين إن فشل تأكيده
          cmd_id INTEGER NOT NULL,
          created_at TEXT NOT NULL,
          ok INTEGER NOT NULL,
          result TEXT NOT NULL DEFAULT '',
          done_at TEXT NOT NULL,
          PRIMARY KEY(cmd_id, created_at));
        CREATE TABLE IF NOT EXISTS undo_log(                 -- ما حسمته المعلمة (اكتمل/غائبة/معتذرة) ليمكن التراجع عنه
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
          entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
          status TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS student_names(            -- الاسم العربي لكل حساب (roles_names.py)
          user_id INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          source TEXT NOT NULL DEFAULT 'self',             -- self كتبته الطالبة | admin من اللوحة، ويغلب
          updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS name_asks(
          session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
          user_id INTEGER NOT NULL,
          chat_id INTEGER NOT NULL,
          message_id INTEGER,
          created_at TEXT NOT NULL,
          PRIMARY KEY(session_id,user_id));
        CREATE TABLE IF NOT EXISTS asks(                     -- «هل سيكون أخذ أدوار في هذا المجلس؟» بانتظار جواب المعلمة
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          chat_id INTEGER NOT NULL,
          thread_id INTEGER NOT NULL DEFAULT 0,
          course TEXT NOT NULL,
          teacher TEXT NOT NULL DEFAULT '',
          start_at TEXT,
          times TEXT NOT NULL DEFAULT '',
          message_id INTEGER,
          created_at TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS auto_votes(               -- بلاغات «المعلمة غير متصلة» في الدور الجاري
          session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
          user_id INTEGER NOT NULL,
          PRIMARY KEY(session_id,user_id));
        CREATE TABLE IF NOT EXISTS stickers(
          scope_chat_id INTEGER NOT NULL DEFAULT 0,
          event TEXT NOT NULL,
          file_id TEXT NOT NULL,
          PRIMARY KEY(scope_chat_id,event));
        """)
        legacy_sessions = "thread_id" not in column_names(db, "sessions")
        add_column(db, "sessions", "thread_id INTEGER NOT NULL DEFAULT 0")
        add_column(db, "sessions", "management_message_id INTEGER")
        add_column(db, "sessions", f"capacity INTEGER NOT NULL DEFAULT {DEFAULT_CAPACITY}")
        add_column(db, "sessions", "waitlist_open INTEGER NOT NULL DEFAULT 1")
        add_column(db, "sessions", "opened_by INTEGER")
        add_column(db, "sessions", "ended_at TEXT")
        had_reg_column = "registration_closed" in column_names(db, "sessions")
        add_column(db, "sessions", "registration_closed INTEGER NOT NULL DEFAULT 0")
        if not had_reg_column:                              # قبل هذا الإصدار كان بدء الأدوار يعني إغلاق التسجيل
            db.execute("UPDATE sessions SET registration_closed=1 WHERE status IN ('running','paused','review','finished')")
        add_column(db, "entries", "queue_type TEXT NOT NULL DEFAULT 'main'")
        add_column(db, "entries", "misses INTEGER NOT NULL DEFAULT 0")               # قرأت من بعدها قبلها (الإدارة الآلية)
        add_column(db, "entries", "partial INTEGER NOT NULL DEFAULT 0")              # بدأت ولم تكمل، ثم أخذت دورًا جديدًا
        add_column(db, "sessions", "report_message_id INTEGER")                      # للتعديل بعد النشر (roles_edit.py)
        add_column(db, "sessions", "add_ask_id INTEGER")
        add_column(db, "entries", "warned TEXT")                                     # تنبيه احترام الترتيب: صاحبة الدور|الوقت
        add_column(db, "entries", "late INTEGER NOT NULL DEFAULT 0")                 # سجّلت قراءتها بزر «قرأتُ ونسيت الضغط»
        for definition in ("auto INTEGER NOT NULL DEFAULT 0", "auto_start TEXT", "auto_cfg TEXT", "phase TEXT NOT NULL DEFAULT ''",
                           "phase_at TEXT", "nudges INTEGER NOT NULL DEFAULT 0", "called_entry INTEGER", "call_message_id INTEGER",
                           "stop_reason TEXT NOT NULL DEFAULT ''",
                           "silent INTEGER NOT NULL DEFAULT 0", "ready_message_id INTEGER", "call_message_entry INTEGER", "ready_stage INTEGER NOT NULL DEFAULT 0"):                  # انظر roles_auto.py
            add_column(db, "sessions", definition)
        if legacy_sessions:
            db.execute("UPDATE sessions SET status='finished',ended_at=? WHERE status IN ('open','running','review','paused')",
                       (now_iso(),))
        db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_scope ON sessions(chat_id,thread_id,status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_entries_queue ON entries(session_id,status,position)")
        db.commit()


def now_iso():
    return datetime.now(TZ).isoformat()

# ───────────── إرسال لقطات الجلسات إلى اللوحة ─────────────
# كل تغيير يُرسل لقطة كاملة للجلسة؛ تُسجَّل الجلسة في panel_pending قبل الإرسال وتُحذف عند نجاحه،
# فإن تعذّر الاتصال أعادت panel_retry_loop المحاولة. أي فشل هنا لا يؤثر في عمل الجلسة داخل تيليغرام.
PANEL_URL = ""
PANEL_API_KEY = ""
BUTTON_COLORS = True
MANAGER_IN_GROUP = True      # False: لا تُرسل لوحة المعلمة إلى المجموعة؛ تتحكم من صفحتها في اللوحة
COMMAND_POLL = 2.0
_push_state = {}          # session_id -> "running" | "dirty"
_push_tasks = set()


def panel_enabled():
    return bool(PANEL_URL and PANEL_API_KEY)


# ───────────── مفتاح التشغيل من اللوحة ─────────────
# الأولوية: قاعدة الموضوع ثم المجموعة ثم المفتاح العام. إن تعذّر الاتصال بالجلب الأول يُسمح (السلوك القديم)،
# وإن سبق نجاح الجلب استُعملت آخر قيمة معروفة.
_settings_cache = {"at": 0.0, "data": None}
SETTINGS_TTL = 30.0


def _fetch_settings():
    r = requests.get(f"{PANEL_URL}/api/roles/settings.json",
                     headers={"Authorization": f"Bearer {PANEL_API_KEY}"}, timeout=8)
    r.raise_for_status()
    return r.json()


def decide_enabled(data, chat_id, thread_id):
    if not isinstance(data, dict):
        return True
    topics, groups = data.get("topics") or {}, data.get("groups") or {}
    key = f"{chat_id}:{thread_id}"
    if thread_id and key in topics:
        return bool(topics[key])
    if str(chat_id) in groups:
        return bool(groups[str(chat_id)])
    return bool(data.get("default", True))


async def roles_enabled_here(chat_id, thread_id):
    if not panel_enabled():
        return True
    import time
    now = time.monotonic()
    if _settings_cache["data"] is None or now - _settings_cache["at"] > SETTINGS_TTL:
        try:
            _settings_cache["data"] = await asyncio.to_thread(_fetch_settings)
            _settings_cache["at"] = now
        except Exception as exc:
            log.warning("تعذر جلب إعدادات الأدوار من اللوحة: %s", exc)
            _settings_cache["at"] = now - SETTINGS_TTL + 5   # إعادة المحاولة بعد 5 ثوانٍ
    return decide_enabled(_settings_cache["data"], chat_id, thread_id)


def _plain(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).replace("\u200f", "").strip()


def build_snapshot(db, sid):
    s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    if not s:
        return None
    rows = db.execute("""SELECT user_id,display_name,username,queue_type,status,position,registered_at
                         FROM entries WHERE session_id=? ORDER BY queue_type,position""", (sid,)).fetchall()
    undo = undo_target(db, sid)
    return {
        "auto": int(s["auto"]), "stop_reason": s["stop_reason"],
        "queue_edit": 1,                 # تعلم اللوحة أن هذا البوت يدعم التراجع والإضافة وتغيير الترتيب
        "undo": {"user_id": undo["user_id"], "display_name": undo["display_name"], "status": undo["status"]} if undo else None,
        "opened_by_id": int(s["opened_by"] or 0),
        "session_key": s["session_key"], "chat_id": s["chat_id"], "thread_id": s["thread_id"],
        "course": s["course"], "opened_by": s["teacher"] or "", "opened_at": s["created_at"],
        "ended_at": s["ended_at"] or "", "status": s["status"], "capacity": s["capacity"],
        "registration_closed": int(s["registration_closed"] or 0), "waitlist_open": int(s["waitlist_open"] or 0),
        "report_preview": (_plain(report_text(db, sid, True))[:6000] if s["status"] == "review" else ""),
        "snapshot_at": now_iso(),
        "entries": [{"user_id": r["user_id"], "display_name": r["display_name"], "username": r["username"] or "",
                     "queue_type": r["queue_type"], "status": r["status"], "position": r["position"],
                     "registered_at": r["registered_at"]} for r in rows],
    }


def _post_snapshot(payload):
    r = requests.post(f"{PANEL_URL}/api/roles/session", json=payload, timeout=10,
                      headers={"Authorization": f"Bearer {PANEL_API_KEY}"})
    if r.status_code == 400:      # لقطة مرفوضة لا تُعاد محاولتها (لن تنجح أبدًا)
        log.error("رفضت اللوحة لقطة الجلسة: %s", r.text[:200])
        return True
    r.raise_for_status()
    return True


async def push_session(sid):
    """يرسل لقطة الجلسة؛ الاستدعاءات المتزامنة لنفس الجلسة تُدمج في إرسال لاحق واحد."""
    if not panel_enabled():
        return
    if _push_state.get(sid):
        _push_state[sid] = "dirty"; return
    _push_state[sid] = "running"
    try:
        while True:
            _push_state[sid] = "running"
            with closing(db_connect()) as db:
                db.execute("INSERT OR IGNORE INTO panel_pending(session_id) VALUES(?)", (sid,)); db.commit()
                payload = build_snapshot(db, sid)
            if payload is None:
                with closing(db_connect()) as db:
                    db.execute("DELETE FROM panel_pending WHERE session_id=?", (sid,)); db.commit()
            else:
                try:
                    await asyncio.to_thread(_post_snapshot, payload)
                    if _push_state.get(sid) != "dirty":
                        with closing(db_connect()) as db:
                            db.execute("DELETE FROM panel_pending WHERE session_id=?", (sid,)); db.commit()
                except Exception as exc:
                    log.warning("تعذّر إرسال الجلسة %s إلى اللوحة (ستُعاد المحاولة): %s", sid, exc)
                    return
            if _push_state.get(sid) != "dirty":
                return
    finally:
        _push_state.pop(sid, None)


def schedule_push(sid):
    if not panel_enabled():
        return
    task = asyncio.create_task(push_session(sid))
    _push_tasks.add(task)
    task.add_done_callback(_push_tasks.discard)


async def panel_retry_loop(interval=60):
    """يعيد إرسال الجلسات التي لم تصل إلى اللوحة (انقطاع أو إعادة تشغيل)."""
    while True:
        await asyncio.sleep(interval)
        if not panel_enabled():
            continue
        try:
            with closing(db_connect()) as db:
                ids = [r[0] for r in db.execute("SELECT session_id FROM panel_pending")]
            for sid in ids:
                await push_session(sid)
        except Exception as exc:
            log.warning("فشل دورة إعادة الإرسال إلى اللوحة: %s", exc)



# ───────────── أوامر المعلمة القادمة من اللوحة ─────────────
def _fetch_commands():
    r = requests.get(f"{PANEL_URL}/api/roles/commands", timeout=8,
                     headers={"Authorization": f"Bearer {PANEL_API_KEY}"})
    r.raise_for_status()
    return r.json().get("commands", [])


def _post_ack(cmd_id, ok, result):
    r = requests.post(f"{PANEL_URL}/api/roles/commands/{cmd_id}/ack", json={"ok": ok, "result": result}, timeout=8,
                      headers={"Authorization": f"Bearer {PANEL_API_KEY}"})
    r.raise_for_status()


def execute_panel_command(cmd):
    """ينفّذ أمرًا مرة واحدة على الأكثر. يعيد (ok, النتيجة, sid, الإجراء, هل يُعلَن الدور، هل كان منفَّذًا من قبل)."""
    cid, stamp = int(cmd["id"]), str(cmd.get("created_at") or "")
    action = str(cmd.get("action") or "")
    with closing(db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        prev = db.execute("SELECT ok,result FROM panel_cmd_done WHERE cmd_id=? AND created_at=?", (cid, stamp)).fetchone()
        if prev:
            return bool(prev["ok"]), prev["result"], None, action, False, True
        s = db.execute("SELECT * FROM sessions WHERE session_key=?", (cmd.get("session_key"),)).fetchone()
        ok, result, announce, sid = False, "", False, None
        try:
            if not s:
                raise _Early("الجلسة غير موجودة في البوت.")
            sid = s["id"]
            if s["status"] == "finished":
                raise _Early("انتهت الجلسة.")
            if action not in PANEL_ACTIONS:
                raise _Early("إجراء غير مدعوم.")
            result, announce = apply_manager_action(db, s, action, cmd.get("expect_user"), str(cmd.get("arg") or ""))
            ok = True
        except _Early as early:
            db.rollback()
            result = str(early)
        db.execute("INSERT OR IGNORE INTO panel_cmd_done(cmd_id,created_at,ok,result,done_at) VALUES(?,?,?,?,?)",
                   (cid, stamp, int(ok), result, now_iso()))
        db.commit()
    return ok, result, sid, action, announce, False


PANEL_ACTIONS = {"start", "regtoggle", "done", "absent", "excusenow", "defer", "next", "pause", "limitup",
                 "limitdown", "waittoggle", "finish", "reopen", "approve", "undo", "add", "moveup", "movedown", "movefirst",
                 "remove", "hold", "resume", "stop", "discard"}


async def handle_panel_command(bot, cmd):
    ctx = _BotCtx(bot)
    ok, result, sid, action, announce, repeated = execute_panel_command(cmd)
    try:
        await asyncio.to_thread(_post_ack, cmd["id"], ok, result)       # فشل التأكيد: يُعاد تسليم الأمر ولا يُنفَّذ ثانية
    except Exception as exc:
        log.warning("تعذّر تأكيد الأمر %s للوحة: %s", cmd["id"], exc)
    if repeated or sid is None:
        return
    if ok and action == "discard":           # حُذفت من اللوحة: تُغلق بلا تقرير، ولا تُرسل لقطتها فتعود إليها
        with closing(db_connect()) as db:
            s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            db.execute("DELETE FROM panel_pending WHERE session_id=?", (sid,)); db.commit()
        request_refresh(ctx, sid)
        await _auto().clear_ready(ctx, sid)
        await _auto().retire(ctx, s)
        return
    if ok:
        schedule_push(sid)
        request_refresh(ctx, sid)
        try:
            if action == "stop":
                await _auto().after_finish(ctx, sid)
            elif action == "hold":
                await _auto().pause_notice(ctx, sid)
            elif action == "approve":
                await send_final_report(ctx, sid)
                with closing(db_connect()) as db:
                    fresh = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
                await send_sticker_event(ctx, fresh, "finish")
            elif action == "finish":
                await send_report_preview(ctx, sid)
            elif announce:
                await _auto().clear_ready(ctx, sid)
                await announce_current(ctx, sid)
        except TelegramError:
            log.exception("تعذر إرسال إشعار الأدوار بعد أمر اللوحة")


async def command_loop():
    """يسحب أوامر المعلمات من اللوحة وينفّذها بالترتيب."""
    while True:
        await asyncio.sleep(COMMAND_POLL)
        if not panel_enabled():
            continue
        try:
            cmds = await asyncio.to_thread(_fetch_commands)
            for cmd in cmds:
                await handle_panel_command(_COMMAND_BOT["bot"], cmd)
        except Exception as exc:
            log.warning("فشل سحب أوامر اللوحة: %s", exc)


_COMMAND_BOT = {"bot": None}


def _auto():
    import roles_auto                    # يستورد هذا الملف، فيُحمَّل عند الحاجة
    return roles_auto


def _edit():
    import roles_edit
    return roles_edit


def _names():
    import roles_names
    return roles_names


def start_command_loop(application):
    _COMMAND_BOT["bot"] = application.bot
    task = asyncio.create_task(_auto().loop(_BotCtx(application.bot)))
    _TASKS.add(task)                     # الإدارة الآلية للأدوار
    return asyncio.create_task(command_loop())


def scope(update):
    message = update.effective_message
    return update.effective_chat.id, int(getattr(message, "message_thread_id", 0) or 0)


def thread_kwargs(thread_id):
    return {"message_thread_id": thread_id} if thread_id else {}


def session_scope(s):
    return thread_kwargs(int(s["thread_id"] or 0))


def active_session(db, chat_id, thread_id):
    return db.execute(
        "SELECT * FROM sessions WHERE chat_id=? AND thread_id=? AND status IN ('open','running','review','paused') ORDER BY id DESC LIMIT 1",
        (chat_id, thread_id)).fetchone()


def topic_setting(db, chat_id, thread_id):
    return db.execute("SELECT * FROM topic_settings WHERE chat_id=? AND thread_id=?",
                      (chat_id, thread_id)).fetchone()


def is_topic_staff(db, chat_id, thread_id, user_id):
    if user_id in ADMIN_IDS:
        return True
    return db.execute(
        "SELECT 1 FROM topic_staff WHERE chat_id=? AND thread_id=? AND user_id=?",
        (chat_id, thread_id, user_id)).fetchone() is not None


_ADMIN_CACHE = {}


async def is_chat_admin(bot, chat_id, user_id):
    """هل هي مشرفة (أو مالكة) في المجموعة في تيليغرام؟ نتيجة تُحفظ 60 ثانية؛ أي عطل = ليست مشرفة."""
    if not TELEGRAM_ADMINS:
        return False
    key = (chat_id, user_id)
    now = datetime.now().timestamp()
    hit = _ADMIN_CACHE.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        value = getattr(member, "status", "") in ("administrator", "creator")
    except Exception:
        log.warning("تعذر فحص صلاحية المشرفة %s في %s", user_id, chat_id)
        return False
    _ADMIN_CACHE[key] = (now, value)
    return value


async def is_allowed_manager(update, context):
    user_id = update.effective_user.id
    if user_id in ADMIN_IDS:
        return True
    chat_id, thread_id = scope(update)
    with closing(db_connect()) as db:
        if is_topic_staff(db, chat_id, thread_id, user_id):
            return True
    return await is_chat_admin(context.bot, chat_id, user_id)


async def deny(message):
    await message.reply_text("هذه الأداة خاصة بإدارة هذا الموضوع.")


def unique_key(chat_id, thread_id):
    return f"{chat_id}:{thread_id}:{datetime.now(TZ).strftime('%Y%m%d%H%M%S%f')}"


def btn(text, data, style=None):
    """زر بلون اختياري: success أخضر | danger أحمر | primary أزرق. التطبيقات القديمة تعرضه بلا لون.
    يُمرَّر اللون عبر api_kwargs فيعمل مع كل إصدارات المكتبة المسموحة في requirements.txt."""
    if not style or not BUTTON_COLORS:
        return InlineKeyboardButton(text, callback_data=data)
    return InlineKeyboardButton(text, callback_data=data, api_kwargs={"style": style})


def student_keyboard(sid, status, waitlist_open, reg_closed=False):
    if status in ("open", "running", "paused") and not reg_closed:   # التسجيل يبقى مفتوحًا حتى تغلقه المعلمة صراحة
        rows = [[btn("📝 أخذ دور", f"roles:join:{sid}", "success"),
                 btn("❌ إلغاء دوري", f"roles:cancel:{sid}", "danger")],
                [InlineKeyboardButton("♻️ اعتذار", callback_data=f"roles:excuse:{sid}"),
                 InlineKeyboardButton("📋 عرض اللائحة", callback_data=f"roles:list:{sid}")]]
        if not waitlist_open:
            rows.append([InlineKeyboardButton("قائمة الانتظار مغلقة", callback_data=f"roles:list:{sid}")])
        return InlineKeyboardMarkup(rows)
    if status in ("open", "running", "paused"):                  # أُغلق التسجيل: الاعتذار واللائحة فقط
        return InlineKeyboardMarkup([[InlineKeyboardButton("♻️ اعتذار", callback_data=f"roles:excuse:{sid}"),
                                      InlineKeyboardButton("📋 عرض اللائحة", callback_data=f"roles:list:{sid}")]])
    return InlineKeyboardMarkup([[InlineKeyboardButton("📋 عرض اللائحة", callback_data=f"roles:list:{sid}")]])


UNDO_AR = {"done": "اكتمل", "absent": "غائبة", "excused": "معتذرة"}


def manager_keyboard(sid, status, waitlist_open, reg_closed=False, undo=None):
    if status == "review":
        return InlineKeyboardMarkup([
            [btn("✅ اعتماد التقرير", f"roles:approve:{sid}", "success"),
             InlineKeyboardButton("↩️ العودة للجلسة", callback_data=f"roles:reopen:{sid}")]])
    if status == "finished":
        return None
    reg_btn = InlineKeyboardButton("🔓 فتح التسجيل" if reg_closed else "🔒 إغلاق التسجيل",
                                   callback_data=f"roles:regtoggle:{sid}")
    if status == "open":
        control = [btn("▶️ بدء الأدوار", f"roles:start:{sid}", "primary"), reg_btn]
    else:
        control = [reg_btn, InlineKeyboardButton("⏸ إيقاف مؤقت", callback_data=f"roles:pause:{sid}")]
    undo_row = []
    if undo:                             # يحمل الزر معرّف الطالبة: ضغطة مكررة لا تتراجع عن طالبة أخرى
        undo_row = [[InlineKeyboardButton(f"↩️ تراجع: {undo['display_name'][:24]} ({UNDO_AR[undo['status']]})",
                                          callback_data=f"roles:undo:{sid}:{undo['user_id']}")]]
    return InlineKeyboardMarkup([
        [btn("✅ اكتمل الدور", f"roles:done:{sid}", "success"),
         btn("⏭ غائبة", f"roles:absent:{sid}", "danger")],
        [InlineKeyboardButton("♻️ معتذرة", callback_data=f"roles:excusenow:{sid}")],
        *undo_row,
        [InlineKeyboardButton("🔄 إلى آخر اللائحة", callback_data=f"roles:defer:{sid}"),
         InlineKeyboardButton("▶️ استدعاء الحالية", callback_data=f"roles:next:{sid}")],
        control,
        [InlineKeyboardButton("➕ زيادة الحد", callback_data=f"roles:limitup:{sid}"),
         InlineKeyboardButton("➖ خفض الحد", callback_data=f"roles:limitdown:{sid}")],
        [InlineKeyboardButton("🔐 إغلاق الانتظار" if waitlist_open else "🔓 فتح الانتظار",
                              callback_data=f"roles:waittoggle:{sid}")],
        [InlineKeyboardButton("⏹ معاينة التقرير", callback_data=f"roles:finish:{sid}")]])


def queue_rows(db, sid, queue_type):
    return db.execute(
        "SELECT * FROM entries WHERE session_id=? AND queue_type=? AND status IN ('waiting','current') ORDER BY position",
        (sid, queue_type)).fetchall()


def student_text(db, sid):
    s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    if s["auto"]:
        return _auto().student_text(db, s)
    main = queue_rows(db, sid, "main")
    waiting = queue_rows(db, sid, "waitlist")
    lines = [
        *SCHOOL_HEADER,
        "\u200f🎓 <b>خاص بالطالبة</b>",
        FLORAL_DIVIDER,
        f"🎙️ <b>تسجيل أدوار {html.escape(s['course'])}</b>",
    ]
    if main:
        lines += ["", "📋 <b>الأدوار الأساسية:</b>", ""]
        lines += [f"{i}. " + (f"{CALL_EMOJI} " if e["status"] == "current" else "") + html.escape(e["display_name"])
                  + (" ← الدور الحالي" if e["status"] == "current" else "")
                  for i, e in enumerate(main, 1)]
    else:
        lines += ["", "لم تسجل أي مشاركة بعد."]
    if waiting:
        lines += ["", "⏳ <b>قائمة الانتظار الاحتياطية:</b>"]
        lines += [f"{i}. {html.escape(e['display_name'])}" for i, e in enumerate(waiting, 1)]
    lines += ["", STAR_DIVIDER,
              f"📌 الأدوار الأساسية: <b>{len(main)} من {s['capacity']}</b>",
              f"🕰 قائمة الانتظار: <b>{len(waiting)}</b>"]
    closed = bool(s["registration_closed"])
    state = {"open": "التسجيل مغلق." if closed else "التسجيل مفتوح.",
             "running": "بدأت متابعة الأدوار، والتسجيل مغلق." if closed else "بدأت متابعة الأدوار، والتسجيل ما زال مفتوحًا لمن تأخرت.",
             "review": "الجلسة في مراجعة التقرير.", "finished": "انتهت الجلسة."}
    lines.append(f"🔔 {state.get(s['status'], 'الجلسة متوقفة مؤقتًا.')}")
    return "\n".join(lines)


def manager_text(db, sid):
    s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    current = db.execute(
        "SELECT * FROM entries WHERE session_id=? AND status='current' ORDER BY position LIMIT 1", (sid,)
    ).fetchone()
    nxt = db.execute(
        "SELECT * FROM entries WHERE session_id=? AND status='waiting' AND queue_type='main' ORDER BY position LIMIT 1",
        (sid,)).fetchone()
    status_ar = {
        "open": "التسجيل مفتوح",
        "running": "متابعة الأدوار جارية",
        "paused": "متوقفة مؤقتًا",
        "review": "مراجعة التقرير",
        "finished": "منتهية",
    }.get(s["status"], s["status"])
    return "\n".join([
        *SCHOOL_HEADER,
        "\u200f👑 <b>خاص بالمعلمة</b>",
        FLORAL_DIVIDER,
        f"🛠 <b>إدارة حصة {html.escape(s['course'])}</b>",
        "",
        f"🔔 الحالة: <b>{html.escape(status_ar)}</b>",
        f"🔢 عدد الأدوار المتاحة: <b>{s['capacity']}</b>",
        f"🎙️ الدور الحالي: <b>{html.escape(current['display_name']) if current else '—'}</b>",
        f"⏭ التالية: <b>{html.escape(nxt['display_name']) if nxt else '—'}</b>"])


async def edit_message_safe(bot, **kwargs):
    try:
        await bot.edit_message_text(**kwargs)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


_REFRESH_LOCKS = {}
_REFRESH_STATE = {}
_TASKS = set()
REFRESH_GAP = 1.1          # تيليغرام يحدّ تعديل الرسالة الواحدة بنحو مرة في الثانية


async def safe_answer(q, text=None, alert=False):
    """الرد على الضغطة لا يُسقط المعالجة: استعلام قديم أو عطل شبكة لا يمنع بقية العمل."""
    try:
        await q.answer(text, show_alert=alert)
    except TelegramError:
        log.warning("تعذر الرد على ضغطة الزر")


class _Early(Exception):
    """رد مبكر للمستخدمة؛ يُرسل بعد إغلاق قاعدة البيانات لا أثناء حجزها."""


async def refresh(context, sid):
    lock = _REFRESH_LOCKS.setdefault(sid, asyncio.Lock())
    async with lock:                                       # تُقرأ الحالة داخل القفل فلا تسبق لقطة قديمة لقطة أحدث
        await _refresh_now(context, sid)


async def _refresh_worker(context, sid):
    st = _REFRESH_STATE[sid]
    try:
        while st["dirty"]:
            st["dirty"] = False
            try:
                await refresh(context, sid)
            except RetryAfter as exc:
                st["dirty"] = True
                wait = getattr(exc.retry_after, "total_seconds", lambda: exc.retry_after)()
                await asyncio.sleep(float(wait) + 0.5)
                continue
            except Exception:
                log.exception("تعذر تحديث رسالة الأدوار")
            await asyncio.sleep(REFRESH_GAP)
    finally:
        st["running"] = False


def request_refresh(context, sid):
    """يطلب تحديث رسائل الجلسة دون انتظار؛ الطلبات المتتابعة تُجمَّع في تحديث واحد يعكس آخر حالة."""
    st = _REFRESH_STATE.setdefault(sid, {"running": False, "dirty": False})
    st["dirty"] = True
    if st["running"]:
        return
    st["running"] = True
    task = asyncio.get_running_loop().create_task(_refresh_worker(context, sid))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def _refresh_now(context, sid):
    with closing(db_connect()) as db:
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not s:
            return
        student = student_text(db, sid)
        manager = manager_text(db, sid) if s["management_message_id"] else ""
        sk = student_keyboard(sid, s["status"], bool(s["waitlist_open"]), bool(s["registration_closed"]))
        mk = manager_keyboard(sid, s["status"], bool(s["waitlist_open"]), bool(s["registration_closed"]), undo_target(db, sid))
        if s["auto"]:
            sk = _auto().student_keyboard(s)          # لا رسالة للمعلمة: البوت يدير الجلسة
    common = dict(chat_id=s["chat_id"], parse_mode=ParseMode.HTML)
    if s["message_id"]:
        await edit_message_safe(context.bot, message_id=s["message_id"], text=student, reply_markup=sk, **common)
    if s["auto"]:
        await _auto().refresh_call(context, sid)
    if s["management_message_id"]:
        await edit_message_safe(context.bot, message_id=s["management_message_id"], text=manager, reply_markup=mk, **common)


def sticker_id(db, chat_id, event):
    row = db.execute("SELECT file_id FROM stickers WHERE scope_chat_id=? AND event=?", (chat_id, event)).fetchone()
    if not row:
        row = db.execute("SELECT file_id FROM stickers WHERE scope_chat_id=0 AND event=?", (event,)).fetchone()
    return row["file_id"] if row else None


_ASSETS = Path(__file__).resolve().parent / "assets"
BUNDLED_STICKERS = {"open": _ASSETS / "roles_open.webp",
                    "guide": _ASSETS / "roles_guide.webm",           # خطوات أخذ الدور، للحصص التي يديرها البوت
                    "finish": _ASSETS / "kaffarat_majlis.webm"}      # كفارة المجلس بعد التقرير
_panel_stickers = {"at": 0.0, "data": {}}
_bundled_ids = {}          # event -> file_id بعد أول رفع (يوفّر إعادة الرفع)


async def _send_bundled_sticker(context, s, event):
    """ملصق افتراضي مرفق مع الكود، يُستعمل فقط إن لم تُضبط الإدارة ملصقًا بـ /roles_setsticker."""
    path = BUNDLED_STICKERS.get(event)
    if not path or not path.is_file():
        return None
    try:
        file_id = _bundled_ids.get(event)
        if file_id:
            await context.bot.send_sticker(s["chat_id"], file_id, **session_scope(s))
        else:
            with open(path, "rb") as fh:
                msg = await context.bot.send_sticker(s["chat_id"], fh, **session_scope(s))
            if getattr(msg, "sticker", None):
                _bundled_ids[event] = msg.sticker.file_id
        return True
    except (BadRequest, Forbidden):
        _bundled_ids.pop(event, None)
        log.exception("تعذر إرسال الملصق الافتراضي %s", event)
        return False


def _fetch_stickers():
    r = requests.get(f"{PANEL_URL}/api/stickers.json", headers={"Authorization": f"Bearer {PANEL_API_KEY}"}, timeout=8)
    r.raise_for_status()
    return r.json()


async def closing_sticker(course):
    """ملصق كفارة المجلس المفعّل في اللوحة: الخاص بالدورة ثم العام، أو None. أي عطل يترك آخر ما عُرف."""
    if not panel_enabled():
        return None
    import time
    if not _panel_stickers["at"] or time.monotonic() - _panel_stickers["at"] > 60:
        try:
            _panel_stickers["data"] = await asyncio.to_thread(_fetch_stickers)
        except Exception as exc:
            log.warning("تعذرت قراءة ملصقات اللوحة: %s", exc)
        _panel_stickers["at"] = time.monotonic()
    data = _panel_stickers["data"]
    for name, roles in (data.get("course_stickers") or {}).items():
        if _norm_course(name) == _norm_course(course) and roles.get("KAFFARA"):
            return roles["KAFFARA"]
    return (data.get("stickers") or {}).get("KAFFARA")


async def send_sticker_event(context, s, event):
    chosen = await closing_sticker(s["course"]) if event == "finish" else None
    if chosen:
        try:
            await context.bot.send_sticker(s["chat_id"], chosen, **session_scope(s))
            return True
        except (BadRequest, Forbidden):
            log.exception("رفض تيليغرام ملصق كفارة المجلس المضبوط في اللوحة؛ يُستعمل ما بعده")
    with closing(db_connect()) as db:
        file_id = sticker_id(db, s["chat_id"], event)
    if not file_id:
        return await _send_bundled_sticker(context, s, event)
    if file_id:
        try:
            await context.bot.send_sticker(s["chat_id"], file_id, **session_scope(s))
            return True
        except (BadRequest, Forbidden):
            log.exception("تعذر إرسال ملصق %s", event)
            return False
    return None


async def name_command(update, context):
    if not await is_allowed_manager(update, context):
        await deny(update.effective_message); return
    title = " ".join(context.args).strip()
    if not title:
        await update.effective_message.reply_text("اكتبي الاسم بعد الأمر: /name اسم الحصة"); return
    chat_id, thread_id = scope(update)
    with closing(db_connect()) as db:
        old = topic_setting(db, chat_id, thread_id)
        capacity = old["capacity"] if old else DEFAULT_CAPACITY
        db.execute("""INSERT INTO topic_settings(chat_id,thread_id,title,capacity) VALUES(?,?,?,?)
                      ON CONFLICT(chat_id,thread_id) DO UPDATE SET title=excluded.title""",
                   (chat_id, thread_id, title, capacity))
        db.commit()
    await update.effective_message.reply_text(f"حُفظ اسم الحصة: {title}")


async def assign_command(update, context):
    if update.effective_user.id not in ADMIN_IDS:
        await deny(update.effective_message); return
    replied = update.effective_message.reply_to_message
    if not replied or not replied.from_user or replied.from_user.is_bot:
        await update.effective_message.reply_text("ردّي على رسالة المعلمة بالأمر /roles_assign"); return
    chat_id, thread_id = scope(update)
    user = replied.from_user
    with closing(db_connect()) as db:
        db.execute("""INSERT INTO topic_staff(chat_id,thread_id,user_id,display_name,added_by,created_at)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id,thread_id,user_id)
                      DO UPDATE SET display_name=excluded.display_name""",
                   (chat_id, thread_id, user.id, user.full_name, update.effective_user.id, now_iso()))
        db.commit()
    await update.effective_message.reply_text(f"أُضيفت {user.full_name} لإدارة هذا الموضوع.")


async def unassign_command(update, context):
    if update.effective_user.id not in ADMIN_IDS:
        await deny(update.effective_message); return
    replied = update.effective_message.reply_to_message
    if not replied or not replied.from_user:
        await update.effective_message.reply_text("ردّي على رسالة المعلمة بالأمر /unassign"); return
    chat_id, thread_id = scope(update)
    with closing(db_connect()) as db:
        db.execute("DELETE FROM topic_staff WHERE chat_id=? AND thread_id=? AND user_id=?",
                   (chat_id, thread_id, replied.from_user.id)); db.commit()
    await update.effective_message.reply_text("أُزيلت صلاحية إدارة هذا الموضوع.")


async def limit_command(update, context):
    if not await is_allowed_manager(update, context):
        await deny(update.effective_message); return
    try:
        value = int(context.args[0])
        if not 1 <= value <= 500:
            raise ValueError
    except (IndexError, ValueError):
        await update.effective_message.reply_text("استعملي: /roles_limit 15"); return
    chat_id, thread_id = scope(update)
    with closing(db_connect()) as db:
        setting = topic_setting(db, chat_id, thread_id)
        title = setting["title"] if setting else (update.effective_chat.title or "الحصة")
        db.execute("""INSERT INTO topic_settings(chat_id,thread_id,title,capacity) VALUES(?,?,?,?)
                      ON CONFLICT(chat_id,thread_id) DO UPDATE SET capacity=excluded.capacity""",
                   (chat_id, thread_id, title, value))
        s = active_session(db, chat_id, thread_id)
        if s:
            db.execute("UPDATE sessions SET capacity=? WHERE id=?", (value, s["id"]))
        db.commit()
    if s:
        with closing(db_connect()) as promotion_db:
            promote_waitlist(promotion_db, s["id"])
        schedule_push(s["id"])
        await refresh(context, s["id"])
    await update.effective_message.reply_text(f"الحد الأساسي الآن: {value}")


async def add_command(update, context):
    if not await is_allowed_manager(update, context):
        await deny(update.effective_message); return
    chat_id, thread_id = scope(update)
    announce, sid = False, None
    with closing(db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        s = active_session(db, chat_id, thread_id)
        try:
            if not s:
                raise _Early("لا توجد جلسة أدوار مفتوحة هنا.")
            answer, announce = apply_manager_action(db, s, "add", None, " ".join(context.args or []))
            sid = s["id"]
        except _Early as early:
            db.rollback()
            answer = str(early)
    await update.effective_message.reply_text(answer)
    if sid is None:
        return
    schedule_push(sid)
    request_refresh(context, sid)
    if announce:
        await announce_current(context, sid)


def _fetch_course_teacher(course):
    """معلمة الحصة كما في اللوحة: الوحيدة لها، أو الوحيدة اليوم إن تعددن. فارغ إن لم تُعرف بيقين."""
    r = requests.get(f"{PANEL_URL}/api/lessons.json", headers={"Authorization": f"Bearer {PANEL_API_KEY}"}, timeout=8)
    r.raise_for_status()
    rows = [x for x in r.json().get("lessons", []) if _norm_course(x.get("الدورة")) == _norm_course(course)]
    today = ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد")[datetime.now(TZ).weekday()]
    for group in (rows, [x for x in rows if x.get("اليوم") == today]):
        names = {_norm_course(x.get("المعلمة")) for x in group} - {""}
        if len(names) == 1:
            return names.pop()
    return ""


async def course_teacher(course):
    if not panel_enabled():
        return ""
    try:
        return await asyncio.to_thread(_fetch_course_teacher, course)
    except Exception as exc:
        log.warning("تعذرت معرفة معلمة الحصة من اللوحة: %s", exc)
        return ""


async def open_command(update, context):
    if update.effective_chat.type == "private":
        await update.effective_message.reply_text("افتحي الجلسة من داخل المجموعة أو الموضوع."); return
    if not await is_allowed_manager(update, context):
        await deny(update.effective_message); return
    chat_id, thread_id = scope(update)
    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
        await update.effective_message.reply_text("إدارة الأدوار غير مفعّلة في هذه المجموعة.")
        return
    if not await roles_enabled_here(chat_id, thread_id):
        await update.effective_message.reply_text("أخذ الأدوار موقوف حاليًا في هذه الحصة. يمكن للإدارة تفعيله من اللوحة.")
        return
    typed_title = " ".join(context.args or []).strip()
    with closing(db_connect()) as db:
        existing = active_session(db, chat_id, thread_id)
        if existing:
            sid_existing = existing["id"]
        else:
            sid_existing = None
    if sid_existing:
        # جلسة قائمة لكن رسائلها قد لا تكون ظاهرة (حُذفت أو لم تُرسل): تُعاد نشرها بدل الرفض
        try:
            managed = await hand_to_bot(context.bot, sid_existing)
            if managed:
                await repost_session_messages(context.bot, sid_existing, chat_id, thread_id)
                return
            await repost_session_messages(context.bot, sid_existing, chat_id, thread_id)
            await update.effective_message.reply_text(
                "توجد جلسة مفتوحة بالفعل؛ أُعيد نشر لوحتها في هذا الموضوع.")
        except Exception:
            log.exception("تعذر إعادة نشر لوحة الجلسة")
            await update.effective_message.reply_text("توجد جلسة مفتوحة، وتعذر إعادة نشر لوحتها. تحققي من صلاحيات البوت في الموضوع.")
        return
    with closing(db_connect()) as db:
        setting = topic_setting(db, chat_id, thread_id)
    title = typed_title or (setting["title"] if setting else "") or update.effective_chat.title or "الحصة"
    teacher = await course_teacher(title) or update.effective_user.full_name      # لا تُعرف المعلمة: اسم من فتحت الجلسة
    with closing(db_connect()) as db:
        if active_session(db, chat_id, thread_id):                                # أمران متزامنان: جلسة واحدة
            return
        capacity = setting["capacity"] if setting else DEFAULT_CAPACITY
        db.execute("""INSERT INTO topic_settings(chat_id,thread_id,title,capacity) VALUES(?,?,?,?)
                      ON CONFLICT(chat_id,thread_id) DO UPDATE SET
                      title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE topic_settings.title END""",
                   (chat_id, thread_id, title, capacity))
        cur = db.execute("""INSERT INTO sessions(session_key,chat_id,thread_id,course,teacher,starts_at,status,
                          capacity,waitlist_open,opened_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                         (unique_key(chat_id, thread_id), chat_id, thread_id, title,
                          teacher, now_iso(), "open", capacity, 1,
                          update.effective_user.id, now_iso()))
        sid = cur.lastrowid
        _auto().mark(db, sid, title, hold=_auto().MANUAL_WAIT)
        db.commit()
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    sticker_sent = await send_sticker_event(context, s, "open")
    if sticker_sent is False:
        await update.effective_message.reply_text(
            "⚠️ فُتح التسجيل، لكن تعذر إرسال ملصق البداية. تحققي من صلاحية إرسال الملصقات ثم أعيدي ضبطه.")
    await _auto().send_guide(context, s)
    try:
        student = await context.bot.send_message(chat_id, "جاري فتح الأدوار…", **thread_kwargs(thread_id))
        manager = (await context.bot.send_message(chat_id, "جاري إعداد لوحة الإدارة…", **thread_kwargs(thread_id))
                   if manager_message_wanted(sid) else None)
        with closing(db_connect()) as db:
            db.execute("UPDATE sessions SET message_id=?,management_message_id=? WHERE id=?",
                       (student.message_id, manager.message_id if manager else None, sid)); db.commit()
        schedule_push(sid)
        await refresh(context, sid)
        try:                                                   # قبل زر القراءة: إشعار التثبيت يظهر في المحادثة، والزر آخرها
            await context.bot.pin_chat_message(chat_id, student.message_id, disable_notification=True)
        except TelegramError:
            log.warning("تعذر تثبيت رسالة الجلسة")
        await offer_start(context.bot, sid)
    except Exception:
        with closing(db_connect()) as db:                       # جلسة بلا رسائل تحجز الموضوع؛ تُنهى كي لا تمنع المحاولة التالية
            db.execute("UPDATE sessions SET status='finished',ended_at=? WHERE id=? AND message_id IS NULL",
                       (now_iso(), sid)); db.commit()
        raise


async def offer_start(bot, sid):
    """زر «أقرأ الآن» للجلسات التي يديرها البوت: يظهر في موعد الحصة لا قبله."""
    with closing(db_connect()) as db:
        auto = db.execute("SELECT auto FROM sessions WHERE id=?", (sid,)).fetchone()["auto"]
    if auto:
        await _auto().offer_ready(_BotCtx(bot), sid)


def manager_message_wanted(sid):
    """رسالة المعلمة في المجموعة للجلسات التي تديرها المعلمة وحدها."""
    if not MANAGER_IN_GROUP:
        return False
    with closing(db_connect()) as db:
        return not db.execute("SELECT auto FROM sessions WHERE id=?", (sid,)).fetchone()["auto"]


async def hand_to_bot(bot, sid):
    """جلسة قديمة لا يديرها البوت ولم تبدأ أدوارها: يتسلّمها بأسمائها. يعيد: هل يديرها البوت؟"""
    with closing(db_connect()) as db:
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if s["auto"] or s["status"] != "open" or not _auto().mark(db, sid, s["course"]):
            return bool(s["auto"])
        db.execute("UPDATE sessions SET management_message_id=NULL WHERE id=?", (sid,))
        db.commit()
    if s["management_message_id"]:
        try:
            await bot.delete_message(s["chat_id"], s["management_message_id"])
        except TelegramError:
            log.warning("تعذر حذف رسالة المعلمة القديمة")
    return True


async def repost_session_messages(bot, sid, chat_id, thread_id):
    """ينشر رسالة الطالبات (وإدارة المجموعة إن فُعّلت) من جديد لجلسة قائمة ويحدّث معرّفاتها، ويحذف سابقتها."""
    with closing(db_connect()) as db:
        old = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if old["auto"] and old["status"] == "running":
            _auto().reset_call(db, sid); db.commit()         # يُعاد نشر النداء الجاري أيضًا
    student = await bot.send_message(chat_id, "جاري فتح الأدوار…", **thread_kwargs(thread_id))
    manager = (await bot.send_message(chat_id, "جاري إعداد لوحة الإدارة…", **thread_kwargs(thread_id))
               if manager_message_wanted(sid) else None)
    with closing(db_connect()) as db:
        db.execute("UPDATE sessions SET message_id=?,management_message_id=? WHERE id=?",
                   (student.message_id, manager.message_id if manager else None, sid)); db.commit()
    schedule_push(sid)
    await refresh(_BotCtx(bot), sid)
    if not manager:
        await offer_start(bot, sid)
    for message_id in (old["message_id"], old["management_message_id"]):
        if message_id:
            await _auto()._delete(_BotCtx(bot), chat_id, message_id)
    try:
        await bot.pin_chat_message(chat_id, student.message_id, disable_notification=True)
    except (BadRequest, Forbidden):
        log.warning("تعذر تثبيت رسالة الجلسة")


def promote_waitlist(db_or_factory, sid):
    db = db_or_factory
    s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    main_count = db.execute(
        "SELECT COUNT(*) FROM entries WHERE session_id=? AND queue_type='main' AND status IN ('waiting','current')",
        (sid,)).fetchone()[0]
    while main_count < s["capacity"]:
        row = db.execute(
            "SELECT id FROM entries WHERE session_id=? AND queue_type='waitlist' AND status='waiting' ORDER BY position LIMIT 1",
            (sid,)).fetchone()
        if not row:
            break
        db.execute("UPDATE entries SET queue_type='main' WHERE id=?", (row["id"],))
        main_count += 1
    db.commit()


def current_entry(db, sid):
    return db.execute("SELECT * FROM entries WHERE session_id=? AND status='current' LIMIT 1", (sid,)).fetchone()


def advance(db, sid):
    current = current_entry(db, sid)
    if current or db.execute("SELECT auto FROM sessions WHERE id=?", (sid,)).fetchone()["auto"]:
        return current                                     # في حصص البوت لا قارئة إلا من ضغطت «أقرأ الآن»
    row = db.execute(
        "SELECT * FROM entries WHERE session_id=? AND queue_type='main' AND status='waiting' ORDER BY position LIMIT 1",
        (sid,)).fetchone()
    if row:
        db.execute("UPDATE entries SET status='current' WHERE id=?", (row["id"],))
    return row


def undo_target(db, sid):
    """آخر من حُسم دورها بيد المعلمة وما زالت على ذلك؛ من سجّلت من جديد بعد غيابها لا يُتراجع عنها."""
    return db.execute("""SELECT u.id AS log_id, u.status, e.id AS entry_id, e.user_id, e.display_name
                         FROM undo_log u JOIN entries e ON e.id=u.entry_id
                         WHERE u.session_id=? AND e.status=u.status ORDER BY u.id DESC LIMIT 1""", (sid,)).fetchone()


def add_manual_entry(db, s, name):
    """تسجيل طالبة بالاسم بيد المعلمة. معرّفها سالب داخل الجلسة لأنها بلا حساب تيليغرام مرتبط. يعيد نوع القائمة."""
    sid, name = s["id"], " ".join((name or "").split())
    if not 2 <= len(name) <= 60:
        raise _Early("اكتبي اسم الطالبة (من حرفين إلى 60 حرفًا).")
    if s["status"] not in ("open", "running", "paused"):
        raise _Early("لا تُضاف طالبة في هذه المرحلة؛ عودي إلى الجلسة أولًا.")
    names = {" ".join(r["display_name"].split()) for r in db.execute(
        "SELECT display_name FROM entries WHERE session_id=? AND status IN ('waiting','current')", (sid,))}
    if name in names:
        raise _Early("هذا الاسم مسجل في اللائحة بالفعل.")
    taken = db.execute("SELECT COUNT(*) FROM entries WHERE session_id=? AND queue_type='main' AND status IN ('waiting','current')",
                       (sid,)).fetchone()[0]
    queue_type = "main" if taken < s["capacity"] else "waitlist"
    db.execute("""INSERT INTO entries(session_id,user_id,display_name,username,queue_type,position,status,registered_at)
                  VALUES(?,(SELECT MIN(0,COALESCE(MIN(user_id),0))-1 FROM entries WHERE session_id=?),?,NULL,?,
                         (SELECT COALESCE(MAX(position),0)+1 FROM entries WHERE session_id=?),'waiting',?)""",
               (sid, sid, name, queue_type, sid, now_iso()))
    return queue_type


def waiting_entry(db, sid, arg):
    try:
        uid = int(arg)
    except (TypeError, ValueError):
        raise _Early("لم تُحدَّد الطالبة.")
    row = db.execute("SELECT * FROM entries WHERE session_id=? AND user_id=? AND status='waiting'", (sid, uid)).fetchone()
    if not row:
        raise _Early("لم تعد هذه الطالبة في لائحة الانتظار؛ حدّثي الصفحة.")
    return row


def move_entry(db, sid, action, row):
    """يبدّل موضع طالبة تنتظر داخل قائمتها. تُوزَّع المواضع نفسها على الترتيب الجديد فلا تتأثر بقية الجلسة."""
    rows = db.execute("SELECT id,position FROM entries WHERE session_id=? AND queue_type=? AND status='waiting' ORDER BY position",
                      (sid, row["queue_type"])).fetchall()
    ids, slots = [r["id"] for r in rows], [r["position"] for r in rows]
    i = ids.index(row["id"])
    j = {"moveup": i - 1, "movedown": i + 1, "movefirst": 0}[action]
    if not 0 <= j < len(ids) or i == j:
        raise _Early("لا يمكن نقلها أبعد من ذلك.")
    ids.insert(j, ids.pop(i))
    for k, eid in enumerate(ids, 1):                       # مواضع مؤقتة سالبة: الموضع فريد داخل الجلسة
        db.execute("UPDATE entries SET position=? WHERE id=?", (-k, eid))
    for eid, pos in zip(ids, slots):
        db.execute("UPDATE entries SET position=? WHERE id=?", (pos, eid))


async def announce_current(context, sid):
    with closing(db_connect()) as db:
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        current = current_entry(db, sid)
        following = db.execute(
            "SELECT * FROM entries WHERE session_id=? AND queue_type='main' AND status='waiting' ORDER BY position LIMIT 1",
            (sid,)).fetchone()
    if s["auto"]:
        await _auto().call_current(context, sid); return
    if not current:
        return
    await send_sticker_event(context, s, "next")
    # إشارة بالضغط على الاسم: يصل الطالبة إشعار من تيليغرام فتنتبه لاستدعائها
    display_name = html.escape(current["display_name"])
    if int(current["user_id"]) > 0:                          # المضافة بالاسم لا حساب لها يُشار إليه
        display_name = f'<a href="tg://user?id={int(current["user_id"])}">{display_name}</a>'
    text = f"{CALL_EMOJI} الدور الحالي: <b>{display_name}</b>"
    if following:
        text += f"\nتستعد بعدها: {html.escape(following['display_name'])}"
    await context.bot.send_message(s["chat_id"], text, parse_mode=ParseMode.HTML, **session_scope(s))


def apply_manager_action(db, s, action, expect_user=None, arg=""):
    """ينفّذ إجراء المعلمة على جلسة داخل معاملة مفتوحة، ويُنهيها بـ commit. يعيد (نص الرد، هل يُعلَن الدور الحالي)."""
    sid = s["id"]
    announce = False
    if action in {"done", "absent", "excusenow", "defer"} and expect_user is not None:
        cur = current_entry(db, sid)
        if cur and int(cur["user_id"]) != int(expect_user):
            raise _Early("تغيّر الدور الحالي؛ حدّثي الصفحة.")
    answer = "تم."
    if s["auto"] and action in {"start", "done", "absent", "excusenow", "defer", "undo"}:
        _auto().reset_call(db, sid)
    if action in {"hold", "resume", "stop"} and not s["auto"]:
        raise _Early("هذا الإجراء للحصص التي يديرها البوت.")
    if action == "start":
        if s["status"] != "open":
            raise _Early("بدأت الأدوار بالفعل.")
        db.execute("UPDATE sessions SET status='running' WHERE id=?", (sid,))
        advance(db, sid); announce = True
        answer = "بدأت الأدوار، والتسجيل ما زال مفتوحًا."
    elif action == "regtoggle":
        closed = 0 if s["registration_closed"] else 1
        db.execute("UPDATE sessions SET registration_closed=? WHERE id=?", (closed, sid))
        answer = "أُغلق التسجيل." if closed else "فُتح التسجيل."
    elif action == "close":                                # زر قديم في رسائل سابقة: يبدأ الأدوار ويغلق التسجيل كما كان
        db.execute("UPDATE sessions SET status='running',registration_closed=1 WHERE id=?", (sid,))
        advance(db, sid); announce = True
    elif action in {"done", "absent", "excusenow"}:
        current = current_entry(db, sid)
        if not current:
            raise _Early("لا يوجد دور حالي.")
        db.execute("UPDATE entries SET status=? WHERE id=?",
                   ("excused" if action == "excusenow" else action, current["id"]))
        db.execute("INSERT INTO undo_log(session_id,entry_id,status) VALUES(?,?,?)",
                   (sid, current["id"], "excused" if action == "excusenow" else action))
        promote_waitlist(db, sid); advance(db, sid); announce = True
    elif action == "defer":
        current = current_entry(db, sid)
        if not current:
            raise _Early("لا يوجد دور حالي.")
        pos = db.execute(
            "SELECT COALESCE(MAX(position),0)+1 FROM entries WHERE session_id=?",
            (sid,)).fetchone()[0]
        db.execute("UPDATE entries SET status='waiting',position=? WHERE id=?", (pos, current["id"]))
        advance(db, sid); announce = True
    elif action == "next":
        advance(db, sid); announce = True
    elif action == "undo":
        if s["status"] not in ("open", "running", "paused"):
            raise _Early("عودي إلى الجلسة أولًا ثم تراجعي.")
        last = undo_target(db, sid)
        if not last:
            raise _Early("لا يوجد ما يُتراجع عنه.")
        if arg and str(last["user_id"]) != arg:
            raise _Early("تغيّرت اللائحة؛ حدّثي الصفحة ثم أعيدي المحاولة.")
        db.execute("UPDATE entries SET status='waiting' WHERE session_id=? AND status='current'", (sid,))   # تبقى أول المنتظرات
        db.execute("UPDATE entries SET status='current',queue_type='main' WHERE id=?", (last["entry_id"],))
        db.execute("DELETE FROM undo_log WHERE id=?", (last["log_id"],))
        db.execute("UPDATE entries SET misses=0 WHERE id=?", (last["entry_id"],))
        announce = True
        answer = f"عاد الدور إلى {last['display_name']}."
    elif action == "add":
        queue_type = add_manual_entry(db, s, arg)
        answer = "أُضيفت إلى الأدوار الأساسية." if queue_type == "main" else "أُضيفت إلى قائمة الانتظار."
        if s["status"] == "running" and queue_type == "main" and not current_entry(db, sid):
            advance(db, sid); announce = True
    elif action in {"moveup", "movedown", "movefirst"}:
        if s["status"] not in ("open", "running", "paused"):
            raise _Early("لا يتغير الترتيب في هذه المرحلة.")
        move_entry(db, sid, action, waiting_entry(db, sid, arg))
        answer = "تغيّر الترتيب."
    elif action == "remove":
        row = waiting_entry(db, sid, arg)
        if row["user_id"] > 0:
            raise _Early("لا تُحذف إلا من أضفتِها بالاسم.")
        db.execute("DELETE FROM entries WHERE id=?", (row["id"],))
        promote_waitlist(db, sid)
        answer = "حُذف الاسم من اللائحة."
    elif action == "pause":
        new_status = "running" if s["status"] == "paused" else "paused"
        db.execute("UPDATE sessions SET status=? WHERE id=?", (new_status, sid))
        answer = "استؤنفت الجلسة." if new_status == "running" else "أوقفت الجلسة مؤقتًا."
    elif action == "hold":               # توقف مؤقت لا يتبدّل بضغطة ثانية، فقد يسبق إليه بلاغ الطالبات
        if s["status"] != "running":
            raise _Early("الحصة ليست جارية الآن.")
        db.execute("UPDATE sessions SET status='paused',phase='paused',phase_at=?,called_entry=NULL WHERE id=?", (now_iso(), sid))
        db.execute("DELETE FROM auto_votes WHERE session_id=?", (sid,))
        answer = "توقفت الحصة مؤقتًا، والأدوار محفوظة."
    elif action == "resume":
        if s["status"] != "paused":
            raise _Early("الحصة مستمرة.")
        db.execute("UPDATE sessions SET status='running',silent=0 WHERE id=?", (sid,))
        _auto().reset_call(db, sid); announce = True
        answer = "تستمر الحصة الآن."
    elif action == "discard":
        db.execute("UPDATE sessions SET status='finished',ended_at=?,phase='' WHERE id=?", (now_iso(), sid))
        answer = "أُغلقت الجلسة."
    elif action == "stop":
        if s["status"] == "finished":
            raise _Early("انتهت الحصة.")
        _auto().seal(db, sid)
        db.execute("UPDATE sessions SET status='finished',ended_at=?,stop_reason='teacher',phase='' WHERE id=?", (now_iso(), sid))
        answer = "انتهت الحصة، وسيُنشر التقرير."
    elif action == "limitup":
        db.execute("UPDATE sessions SET capacity=capacity+1 WHERE id=?", (sid,))
        promote_waitlist(db, sid)
    elif action == "limitdown":
        current_capacity = s["capacity"]
        if current_capacity > 1:
            db.execute("UPDATE sessions SET capacity=capacity-1 WHERE id=?", (sid,))
    elif action == "waittoggle":
        db.execute("UPDATE sessions SET waitlist_open=1-waitlist_open WHERE id=?", (sid,))
    elif action == "finish":
        db.execute("UPDATE sessions SET status='review' WHERE id=?", (sid,))
        answer = "راجعي التقرير ثم اعتمديه."
    elif action == "reopen":
        db.execute("UPDATE sessions SET status='running' WHERE id=?", (sid,))
    elif action == "approve":
        db.execute("UPDATE sessions SET status='finished',ended_at=? WHERE id=?", (now_iso(), sid))
    db.commit()
    return answer, announce


async def callback(update, context):
    try:
        await _callback_impl(update, context)
    except _Early as early:
        await safe_answer(update.callback_query, str(early), True)


async def _callback_impl(update, context):
    q = update.callback_query
    announce = False
    try:
        _, action, raw_sid, *extra = q.data.split(":")
        sid, arg = int(raw_sid), (extra[0] if extra else "")
    except Exception:
        raise _Early("زر غير صالح.")
    if action in {"askyes", "askno"}:
        await _auto().ask_answer(update, context, sid, action == "askyes"); return
    if action in _edit().ACTIONS:
        await _edit().action(update, context, action, sid, arg); return
    if action in _auto().STUDENT_ACTIONS:
        await _auto().student_action(update, context, action, sid, arg); return
    tg_admin = False
    if action not in {"join", "cancel", "excuse", "list"} and q.from_user.id not in ADMIN_IDS:
        tg_admin = (await is_chat_admin(context.bot, q.message.chat.id, q.from_user.id)
                    or await _auto().is_lesson_teacher(sid, q.from_user.id))
    with closing(db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not s:
            raise _Early("الجلسة غير موجودة.")
        callback_thread = int(getattr(q.message, "message_thread_id", 0) or 0)
        if ALLOWED_CHAT_IDS and q.message.chat.id not in ALLOWED_CHAT_IDS:
            raise _Early("إدارة الأدوار غير مفعّلة في هذه المجموعة.")
        if q.message.chat.id != s["chat_id"] or callback_thread != s["thread_id"]:
            raise _Early("هذا الزر لا يخص هذا الموضوع.")
        manager = tg_admin or is_topic_staff(db, s["chat_id"], s["thread_id"], q.from_user.id)
        if action == "join":
            if s["status"] not in ("open", "running", "paused") or s["registration_closed"]:
                raise _Early("التسجيل مغلق حاليًا.")
            existing = db.execute("SELECT * FROM entries WHERE session_id=? AND user_id=?",
                                  (sid, q.from_user.id)).fetchone()
            if existing and existing["status"] == "done" and s["auto"]:      # انقطعت ولم تكمل: دور جديد بتأكيد، فلا تضيع قراءة من ضغطت سهوًا
                if not _auto().confirmed(db, existing, "again"):
                    raise _Early("قراءتك مسجّلة ✅\n\nإن انقطعتِ ولم تكملي، فاضغطي «أخذ دور» مرة ثانية لتأخذي دورًا جديدًا.")
                db.execute("UPDATE entries SET partial=1,late=0 WHERE id=?", (existing["id"],))
            elif existing and existing["status"] == "done":
                raise _Early("أتممتِ دورك في هذه الحصة.")
            if existing and s["auto"] and s["status"] == "running" and existing["status"] == "current":   # حان دورها فضغطت «أخذ دور» سهوًا
                raise _Early("قراءتك مسجّلة ✅ بارك الله فيكِ.")
            if existing and existing["status"] in ("waiting", "current"):     # الغائبة تستطيع التسجيل من جديد إن حضرت متأخرة
                raise _Early(f"أنت مسجّلة بالفعل، وترتيبك: {_auto().place_of(db, sid, q.from_user.id)}. حين تبدئين القراءة اضغطي «أقرأ الآن»." if s["auto"] else "لديك دور مسجل بالفعل.")
            main_count = db.execute(
                "SELECT COUNT(*) FROM entries WHERE session_id=? AND queue_type='main' AND status IN ('waiting','current')",
                (sid,)).fetchone()[0]
            queue_type = "main" if main_count < s["capacity"] else "waitlist"
            if queue_type == "waitlist" and not s["waitlist_open"]:
                raise _Early("اكتملت الأدوار وقائمة الانتظار مغلقة.")
            pos = db.execute(
                "SELECT COALESCE(MAX(position),0)+1 FROM entries WHERE session_id=?",
                (sid,)).fetchone()[0]
            shown = _names().name_of(db, q.from_user)
            if existing:
                db.execute("""UPDATE entries SET display_name=?,username=?,queue_type=?,position=?,
                              status='waiting',misses=0,registered_at=? WHERE id=?""",
                           (shown, q.from_user.username, queue_type, pos, now_iso(), existing["id"]))
            else:
                db.execute("""INSERT INTO entries(session_id,user_id,display_name,username,queue_type,position,
                              status,registered_at) VALUES(?,?,?,?,?,?,'waiting',?)""",
                           (sid, q.from_user.id, shown, q.from_user.username,
                            queue_type, pos, now_iso()))
            if s["status"] == "running" and queue_type == "main" and not current_entry(db, sid):
                advance(db, sid); announce = True              # الجلسة جارية ولا أحد حاليًا: تتقدم المتأخرة فورًا
            db.commit()
            try:                                                # من أخذت دورًا فهي من طالبات الحصة؛ لا يؤثر فيه أي عطل
                import students_module
                students_module.add_member(s["course"], q.from_user.id, shown,
                                           q.from_user.username, "roles")
            except Exception:
                log.exception("تعذر تسجيل انتماء الطالبة من الأدوار")
            answer = "سُجل دورك في القائمة الأساسية." if queue_type == "main" else "سُجلتِ في قائمة الانتظار."
            if s["auto"]:
                answer = f"تم تسجيلك ✅ ترتيبك: {_auto().place_of(db, sid, q.from_user.id)}.\nانتظري دورك، وحين تبدئين القراءة اضغطي «أقرأ الآن»."
        elif action == "cancel":
            row = db.execute(
                "SELECT * FROM entries WHERE session_id=? AND user_id=? AND status IN ('waiting','current')",
                (sid, q.from_user.id)).fetchone()
            if not row:
                raise _Early("لا يوجد لك دور قابل للإلغاء.")
            db.execute("UPDATE entries SET status='cancelled' WHERE id=?", (row["id"],))
            if row["queue_type"] == "main":
                promote_waitlist(db, sid)
            if row["status"] == "current":
                advance(db, sid)
                announce = True
                _auto().reset_call(db, sid)
            db.commit()
            answer = "أُلغي دورك."
        elif action == "excuse":
            row = db.execute(
                "SELECT * FROM entries WHERE session_id=? AND user_id=? AND status IN ('waiting','current')",
                (sid, q.from_user.id)).fetchone()
            if not row:
                raise _Early("لا يوجد لك دور مسجَّل لتعتذري عنه.")
            if s["status"] not in ("open", "running", "paused"):
                raise _Early("انتهت الجلسة.")
            db.execute("UPDATE entries SET status='excused' WHERE id=?", (row["id"],))
            if row["queue_type"] == "main":
                promote_waitlist(db, sid)
            if row["status"] == "current":
                advance(db, sid)
                announce = True
                _auto().reset_call(db, sid)
            db.commit()
            answer = "سُجّل اعتذارك، جزاكِ الله خيرًا."
        elif action == "list":
            answer = "تم تحديث اللائحة."
        else:
            if not manager:
                raise _Early("هذا الزر للمعلمة فقط. زرّك هو الأخضر في رسالة التسجيل." if s["auto"] else "هذه الأداة خاصة بإدارة هذا الموضوع.")
            answer, announce = apply_manager_action(db, s, action, None, arg)
            db.commit()
    await safe_answer(q, answer, bool(s["auto"]) and action == "join")   # أولًا: تصل الاستجابة للطالبة فورًا
    if action != "list":
        schedule_push(sid)
    request_refresh(context, sid)                                 # تحديث الرسائل دون إيقاف بقية الضغطات
    try:
        if action == "stop":
            await _auto().after_finish(context, sid)
        elif action == "hold":
            await _auto().pause_notice(context, sid)
        elif action == "approve":
            await send_final_report(context, sid)
            with closing(db_connect()) as db:
                fresh = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            await send_sticker_event(context, fresh, "finish")
        elif action == "finish":
            await send_report_preview(context, sid)
        elif announce:
            await announce_current(context, sid)
    except TelegramError:
        log.exception("تعذر إرسال إشعار الأدوار بعد تنفيذ الإجراء")
    if action == "join":
        try:
            await _names().ask_if_needed(context, sid, q.from_user)
        except TelegramError:
            log.exception("تعذر سؤال الطالبة عن اسمها العربي")


def _mark_kind(r):
    """علامة الطالبة في تقرير حصة يديرها البوت."""
    if r["status"] == "done":
        return "☑️" if r["late"] else "✅"
    if r["status"] in ("waiting", "current"):
        return "⌛"
    return {"partial": "🔄", "absent": "❌", "excused": "♻️", "cancelled": "↩️"}[r["status"]]


def _hand(r):
    """اليد قبل اسم من أُضيفت بالاسم، وتبقى علامة حالتها بعده كغيرها."""
    return "✍️ " if int(r["user_id"]) < 0 else ""


def report_text(db, sid, preview=False):
    s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    rows = db.execute("SELECT * FROM entries WHERE session_id=? ORDER BY registered_at,id", (sid,)).fetchall()
    pending = "لم تُسجَّل قراءتها" if s["auto"] else "لم يُحسم دورها"
    marks = [({"done"}, "✅", "قرأت" if s["auto"] else "أتمّت دورها"), ({"done"}, "☑️", "سجّلت قراءتها قبل التقرير"), ({"partial"}, "🔄", "بدأت ولم تكمل"), ({"absent"}, "❌", "غائبة" if s["auto"] else "غائبة عند النداء"), ({"excused"}, "♻️", "معتذرة"),
             ({"cancelled"}, "↩️", "ألغت دورها"), ({"waiting", "current"}, "⌛", pending)]
    if not s["auto"]:
        marks = [m for m in marks if m[1] != "☑️"]
    started = datetime.fromisoformat(s["created_at"]).astimezone(TZ)
    heading = "🔎 <b>معاينة تقرير الحصة</b>" if preview else "📋 <b>التقرير النهائي للحصة</b>"
    parts = [
        "\u200f✨﷽✨", "\u200f🏫 <b>المدرسة النافعية</b>", "",         # مظهر لائحة الأدوار نفسه (student_text)
        f"<blockquote>\u200f🎙️ <b>أدوار {html.escape(s['course'])}</b></blockquote>", STAR_DIVIDER,
        f"\u200f{heading}", STAR_DIVIDER, "",
        f"👑 المعلمة: <b>{html.escape('، '.join(p.strip() for p in (s['teacher'] or '—').split('👑')))}</b>",
        f"📅 التاريخ: <b>{started.strftime('%d/%m/%Y')}</b>",
        f"🕰 وقت الفتح: <b>{started.strftime('%H:%M')}</b>",
    ]
    if s["stop_reason"]:
        parts.append(f"ℹ️ {_auto().END_NOTE.get(s['stop_reason'], '')}")
    names, key = [], []                     # لائحة واحدة أمام كل اسم علامته، ثم مفتاح لما ظهر فيها من العلامات فقط
    for statuses, mark, label in marks:
        chosen = [r for r in rows if r["status"] in statuses and (not s["auto"] or _mark_kind(r) == mark)]
        names += [f"{_hand(r) if s['auto'] else ''}<b>{html.escape(r['display_name'])}</b> {mark}" for r in chosen]
        if chosen:
            key.append(f"\u200f{mark} {label}")
    if s["auto"] and any(_hand(r) for r in rows):
        key.append("\u200f✍️ أضافتها المعلمة بالاسم")
    if names:
        parts += ["", f"👈 <b>لائحة الطالبات ({len(names)})</b>", "", *(x for i, n in enumerate(names, 1) for x in (f"\u200f🌹 {i}. {n}", "")), STAR_DIVIDER, *key]
    else:
        parts += ["", "لم تسجّل أي طالبة في هذه الحصة."]
    if preview:
        parts += ["", "راجعي البيانات، ثم اختاري <b>اعتماد التقرير</b> أو <b>العودة للجلسة</b>."]
    return "\n".join(parts)


async def send_report_preview(context, sid):
    if not MANAGER_IN_GROUP:
        return                                              # تظهر المعاينة في صفحة المعلمة، ولا يراها أعضاء المجموعة
    with closing(db_connect()) as db:
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        text = report_text(db, sid, True)
    await context.bot.send_message(s["chat_id"], text, parse_mode=ParseMode.HTML,
                                   reply_markup=manager_keyboard(sid, "review", bool(s["waitlist_open"])),
                                   **session_scope(s))


async def send_final_report(context, sid):
    with closing(db_connect()) as db:
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        text = report_text(db, sid)
    msg = await context.bot.send_message(s["chat_id"], text, parse_mode=ParseMode.HTML, **session_scope(s),
                                         **({"reply_markup": _edit().open_button(sid)} if s["auto"] else {}))
    if s["auto"]:
        with closing(db_connect()) as db:
            db.execute("UPDATE sessions SET report_message_id=? WHERE id=?", (msg.message_id, sid)); db.commit()


async def set_sticker_command(update, context):
    if not await is_allowed_manager(update, context):
        await deny(update.effective_message); return
    event = (context.args[0].lower() if context.args else "")
    if event not in {"open", "guide", "next", "finish"}:
        await update.effective_message.reply_text("الأنواع المتاحة: open أو guide أو next أو finish"); return
    replied = update.effective_message.reply_to_message
    if not replied or not replied.sticker:
        await update.effective_message.reply_text("ردّي بهذا الأمر على الملصق المطلوب."); return
    try:
        await context.bot.send_sticker(
            update.effective_chat.id,
            replied.sticker.file_id,
            **thread_kwargs(scope(update)[1]),
        )
    except Forbidden:
        await update.effective_message.reply_text(
            "تعذر إرسال الملصق. تأكدي أن البوت يملك صلاحية إرسال الملصقات في المجموعة.")
        return
    except BadRequest as exc:
        log.exception("رفض تيليغرام الملصق أثناء اختباره")
        await update.effective_message.reply_text(
            f"لم يقبل تيليغرام هذا الملصق، لذلك لم يُحفظ. السبب: {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
        )
        return
    with closing(db_connect()) as db:
        db.execute("""INSERT INTO stickers(scope_chat_id,event,file_id) VALUES(0,?,?)
                      ON CONFLICT(scope_chat_id,event) DO UPDATE SET file_id=excluded.file_id""",
                   (event, replied.sticker.file_id)); db.commit()
    await update.effective_message.reply_text("✅ ظهر الملصق التجريبي وحُفظ بنجاح.")



# ───────────── الفتح التلقائي بعد تذكير الثلاثين دقيقة ─────────────
def _norm_course(name):
    return " ".join((name or "").split())


async def auto_enabled_here(course, chat_id, thread_id):
    """(مفعّل؟، السبب). مفعّل للحصة في اللوحة (auto_courses) ولم يُوقَف صراحةً لموضوعها أو مجموعتها. تعذّر الجلب = لا فتح."""
    if not panel_enabled():
        return False, "PANEL_URL/PANEL_API_KEY غير مضبوطين في البوت"
    import time
    now = time.monotonic()
    if _settings_cache["data"] is None or now - _settings_cache["at"] > SETTINGS_TTL:
        try:
            _settings_cache["data"] = await asyncio.to_thread(_fetch_settings)
            _settings_cache["at"] = now
        except Exception as exc:
            log.warning("تعذر جلب إعدادات الأدوار من اللوحة: %s", exc)
            _settings_cache["at"] = now - SETTINGS_TTL + 5
    return decide_auto_reason(_settings_cache["data"], course, chat_id, thread_id)


def decide_auto_reason(data, course, chat_id, thread_id):
    if not isinstance(data, dict):
        return False, "تعذر جلب إعدادات الأدوار من اللوحة"
    if "auto_courses" not in data:
        return False, "اللوحة لا ترسل قائمة الفتح التلقائي (انشري اللوحة 2.31.0 أو أحدث)"
    listed = [_norm_course(c) for c in [*(data.get("auto_courses") or []), *(data.get("ask_courses") or [])]]
    if _norm_course(course) not in listed:
        return False, f"الحصة «{_norm_course(course)}» ليست في قائمة الفتح التلقائي بعد الحفظ (المفعّلة: {'، '.join(listed) or 'لا شيء'})"
    topics, groups = data.get("topics") or {}, data.get("groups") or {}
    key = f"{chat_id}:{thread_id}"
    if thread_id and key in topics and not topics[key]:
        return False, "الموضوع موقوف صراحةً في صفحة تشغيل الأدوار"
    if str(chat_id) in groups and not groups[str(chat_id)] and not (thread_id and key in topics):
        return False, "المجموعة موقوفة صراحةً في صفحة تشغيل الأدوار"
    return True, "ok"


def decide_auto(data, course, chat_id, thread_id):
    return decide_auto_reason(data, course, chat_id, thread_id)[0]


class _BotCtx:
    def __init__(self, bot):
        self.bot = bot


async def auto_open_session(bot, course, teacher, chat_id, thread_id=0, start=None, times=""):
    """يفتح جلسة أدوار في وجهة الحصة بعد تذكيرها. يعيد (True, 'opened') أو (False, السبب)."""
    if not ADMIN_IDS:
        return False, "إضافة الأدوار غير مهيّأة"
    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
        return False, "المجموعة خارج ROLES_ALLOWED_CHAT_IDS"
    allowed, why = await auto_enabled_here(course, chat_id, thread_id)
    if not allowed:
        return False, why
    if _norm_course(course) in [_norm_course(c) for c in ((_settings_cache["data"] or {}).get("ask_courses") or [])]:
        return await _auto().ask_teacher(bot, course, teacher, chat_id, thread_id, start, times)
    return await open_session(bot, course, teacher, chat_id, thread_id, start, times)


async def open_session(bot, course, teacher, chat_id, thread_id=0, start=None, times=""):
    """يفتح التسجيل في الوجهة بعد أن تقرر فتحه: تلقائيًا، أو بموافقة المعلمة."""
    title = (course or "").strip() or "الحصة"
    with closing(db_connect()) as db:
        if active_session(db, chat_id, thread_id):
            return False, "توجد جلسة مفتوحة بالفعل في هذه الوجهة"
        setting = topic_setting(db, chat_id, thread_id)
        capacity = setting["capacity"] if setting else DEFAULT_CAPACITY
        db.execute("""INSERT INTO topic_settings(chat_id,thread_id,title,capacity) VALUES(?,?,?,?)
                      ON CONFLICT(chat_id,thread_id) DO UPDATE SET title=excluded.title""",
                   (chat_id, thread_id, title, capacity))
        cur = db.execute("""INSERT INTO sessions(session_key,chat_id,thread_id,course,teacher,starts_at,status,
                          capacity,waitlist_open,opened_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                         (unique_key(chat_id, thread_id), chat_id, thread_id, title, (teacher or "").strip(),
                          now_iso(), "open", capacity, 1, 0, now_iso()))
        sid = cur.lastrowid
        _auto().mark(db, sid, title, start, times)
        db.commit()
        s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    ctx = _BotCtx(bot)
    try:
        try:
            await send_sticker_event(ctx, s, "open")            # الملصق قبل الجلسة؛ فشله لا يمنع الفتح
        except Exception:
            log.exception("تعذر إرسال ملصق بدء الأدوار")
        await _auto().send_guide(ctx, s)
        student = await bot.send_message(chat_id, "جاري فتح الأدوار…", **thread_kwargs(thread_id))
        manager = (await bot.send_message(chat_id, "جاري إعداد لوحة الإدارة…", **thread_kwargs(thread_id))
                   if manager_message_wanted(sid) else None)
        with closing(db_connect()) as db:
            db.execute("UPDATE sessions SET message_id=?,management_message_id=? WHERE id=?",
                       (student.message_id, manager.message_id if manager else None, sid)); db.commit()
        schedule_push(sid)
        await refresh(ctx, sid)
        try:                                                   # قبل زر القراءة: إشعار التثبيت يظهر في المحادثة، والزر آخرها
            await bot.pin_chat_message(chat_id, student.message_id, disable_notification=True)
        except TelegramError:
            log.warning("تعذر تثبيت رسالة الجلسة")
        await offer_start(bot, sid)
    except Exception:
        with closing(db_connect()) as db:                       # جلسة بلا رسائل تحجز الوجهة؛ تُنهى كي لا تمنع غدًا
            db.execute("UPDATE sessions SET status='finished',ended_at=? WHERE id=? AND message_id IS NULL",
                       (now_iso(), sid)); db.commit()
        raise
    return True, "opened"


def register_roles(application, *, group=0):
    """تهيئة قاعدة الأدوار وإضافة المعالجات مرة واحدة قبل بدء التطبيق."""
    global ADMIN_IDS, ALLOWED_CHAT_IDS, DB_PATH, TZ, DEFAULT_CAPACITY, TELEGRAM_ADMINS, PANEL_URL, PANEL_API_KEY
    global MANAGER_IN_GROUP, COMMAND_POLL, BUTTON_COLORS

    if application.bot_data.get("roles_registered"):
        return

    ADMIN_IDS = read_ids("ROLES_ADMIN_IDS")
    if not ADMIN_IDS:
        raise ValueError("يجب ضبط ROLES_ADMIN_IDS لإدارة الأدوار.")
    ALLOWED_CHAT_IDS = read_ids("ROLES_ALLOWED_CHAT_IDS")
    DB_PATH = Path(os.getenv("ROLES_DB_PATH", "/data/roles.db"))
    TZ = pytz.timezone(os.getenv("ROLES_TIMEZONE", "Asia/Riyadh"))
    DEFAULT_CAPACITY = max(1, int(os.getenv("ROLES_DEFAULT_CAPACITY", "15")))
    TELEGRAM_ADMINS = os.getenv("ROLES_TELEGRAM_ADMINS", "true").strip().lower() not in {"0", "false", "no", "off"}
    PANEL_URL = os.getenv("PANEL_URL", "").strip().rstrip("/")
    PANEL_API_KEY = os.getenv("PANEL_API_KEY", "").strip()
    MANAGER_IN_GROUP = os.getenv("ROLES_MANAGER_IN_GROUP", "true").strip().lower() not in {"0", "false", "no", "off"}
    BUTTON_COLORS = os.getenv("ROLES_BUTTON_COLORS", "true").strip().lower() not in {"0", "false", "no", "off"}
    COMMAND_POLL = max(1.0, float(os.getenv("ROLES_COMMAND_POLL", "2")))
    init_db()

    commands = {
        "roles_open": open_command,
        "roles_name": name_command,
        "roles_limit": limit_command,
        "roles_add": add_command,
        "roles_assign": assign_command,
        "roles_unassign": unassign_command,
        "roles_setsticker": set_sticker_command,
    }
    groups_only = filters.ChatType.GROUPS
    if ALLOWED_CHAT_IDS:
        groups_only = groups_only & filters.Chat(chat_id=ALLOWED_CHAT_IDS)
    for command, handler in commands.items():
        application.add_handler(CommandHandler(command, handler, filters=groups_only), group=group)
    _names().register(application, groups_only)
    from telegram.ext import MessageHandler                 # في مجموعة مستقلة (-2) كي لا يحجب غيره
    application.add_handler(MessageHandler(groups_only & ~filters.StatusUpdate.ALL, _auto().on_group_message, block=False), group=-2)
    application.add_handler(
        CallbackQueryHandler(callback, pattern=r"^roles:[a-z]+:[0-9]+(:-?[0-9]+(-[a-z]+)?)?$"),        # مثل roles:eds:7:41-partial
        group=group,
    )
    application.bot_data["roles_registered"] = True
