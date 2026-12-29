"""الإدارة الآلية للأدوار بضغطة واحدة: تضغط الطالبة «أقرأ الآن» حين تبدأ القراءة، ولا يُطلب منها غير ذلك.

البوت لا يسمع التلاوة: ضغطة القارئة تثبت حضورها وتُغلق دور من قبلها. «أخذ دور» شرط لها: من ليست في اللائحة لا تُسجَّل قراءتها.
لا يُنقل دور ولا تُحسب غائبة بمهلة. وقبل التقرير فرصة لمن قرأت ونسيت الضغط. المُدد من اللوحة، والحالة كلها محفوظة في القاعدة.

المراحل (sessions.phase): "" تُنشر الرسالة | wait لا قارئة الآن | reading تقرأ | wrap سكوت طويل: سؤال هل انتهت | ended انتهت وبقيت أسماء: مهلة من نسيت | paused توقف مؤقت.
"""
import asyncio
import html
import json
import time
from contextlib import closing
from datetime import datetime, timedelta

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError

import roles_module as R

DEFAULTS = {"nudge": 15, "end": 30, "pause": 15}        # بالدقائق: القراءة المعتادة، وانتظار «انتهت الحصة» بعدها، وأقصى توقف
ENDED_WAIT = 10             # ضُغط «انتهت الحصة» وبقيت أسماء: مهلة لمن قرأت ونسيت الضغط، ثم التقرير
CLOSE_LATE = 60             # لم تقرأ أي طالبة خلال هذه المدة من الموعد: تُغلق اللائحة بلا تقرير
MANUAL_WAIT = 2             # جلسة /roles_open لا موعد لها: يظهر زر القراءة بعد هذه المدة من فتح التسجيل، لا معه
CLOSE_MANUAL = 180          # والمثل لجلسة فُتحت بـ /roles_open ولا موعد لها
JUST_STARTED = 2            # ضغطة طالبة أخرى خلال هذه المدة من بدء القارئة سهو (كأن يضغطن معًا أول الحصة): لا تُغلق دورها
OUT_OF_TURN = 3             # من ضغطت قبل دورها تُنبَّه، ولا تُقبل إلا إن ضغطت ثانية خلال هذه المدة: قد تكون صاحبة الدور غائبة
STAY_LAST = 10              # بالثواني: أقل مدة بين نقلة وأخرى لرسالة القراءة إلى آخر المحادثة (يحدّ تيليغرام رسائل البوت في المجموعة)
ASK_EXPIRES = 120           # سؤال «هل سيكون أخذ أدوار؟» بلا جواب: يُحذف بعد هذه المدة من بداية المجلس
TICK = 5.0
OLD_ACTIONS = {"ready", "here", "fin", "still", "gone", "back", "over"}      # أزرار رسائل نُشرت قبل هذا الإصدار
STUDENT_ACTIONS = {"read", "forgot", "leave", "sorry", "end"} | OLD_ACTIONS
END_NOTE = {"teacher": "أنهت المعلمة الحصة.", "cut": "توقفت الحصة ولم تُستأنف، فأُغلقت اللائحة."}


# ───────────── الإعداد ─────────────
def minutes():
    """مُدد الإدارة الآلية من اللوحة، وإلا فالافتراضية."""
    m = (R._settings_cache["data"] or {}).get("manage")
    m = m if isinstance(m, dict) else {}
    out = {}
    for k, d in DEFAULTS.items():
        try:
            out[k] = max(1, min(120, int(m.get(k, d))))
        except (TypeError, ValueError):
            out[k] = d
    return out


def mark(db, sid, course, start=None, times="", hold=0):
    """يدير البوت كل جلسة. ويُستثنى تكرار الحصة نفسها في مجموعة ثانية، كي لا ينادي طالبتين معًا."""
    stamp = start.isoformat() if start else None
    if start and db.execute("SELECT 1 FROM sessions WHERE auto=1 AND course=? AND auto_start=? AND id<>?", (course, stamp, sid)).fetchone():
        return False
    db.execute("UPDATE sessions SET auto=1,auto_start=?,auto_cfg=? WHERE id=?",
               (stamp, json.dumps({**minutes(), "times": times, **({"from": (datetime.now(R.TZ) + timedelta(minutes=hold)).isoformat()} if hold else {})}, ensure_ascii=False), sid))
    return True


def cfg(s):
    try:
        return {**DEFAULTS, **json.loads(s["auto_cfg"] or "{}")}
    except ValueError:
        return dict(DEFAULTS)


_teachers = {"at": 0.0, "map": {}}


def _fetch_teachers():
    r = requests.get(f"{R.PANEL_URL}/api/teachers/telegram.json", headers={"Authorization": f"Bearer {R.PANEL_API_KEY}"}, timeout=8)
    r.raise_for_status()
    return {R._norm_course(k): int(v) for k, v in (r.json().get("teachers") or {}).items()}


async def is_lesson_teacher(sid, user_id):
    """معلمة هذه الجلسة المربوطة بتيليغرام في اللوحة تتحكم فيها ولو لم تكن مشرفة في المجموعة."""
    with closing(R.db_connect()) as db:
        s = db.execute("SELECT teacher,auto FROM sessions WHERE id=?", (sid,)).fetchone()
    if not s or not s["auto"]:
        return False
    await load_teachers()
    return user_id in teacher_ids(s)


async def load_teachers():
    if not R.panel_enabled():
        return
    if time.monotonic() - _teachers["at"] > 300 or not _teachers["map"]:
        try:
            _teachers["map"] = await asyncio.to_thread(_fetch_teachers)
        except Exception as exc:
            R.log.warning("تعذر جلب معرّفات المعلمات: %s", exc)
        _teachers["at"] = time.monotonic()


def teacher_ids(s):
    names = [R._norm_course(p.split(" — ")[0]) for p in (s["teacher"] or "").split("👑")]
    return [_teachers["map"][n] for n in names if n in _teachers["map"]]


# ───────────── النصوص والأزرار ─────────────
def active_rows(db, sid):
    return R.queue_rows(db, sid, "main") + R.queue_rows(db, sid, "waitlist")


def place_of(db, sid, user_id):
    return next((i for i, e in enumerate(active_rows(db, sid), 1) if e["user_id"] == user_id), None)


async def send_guide(ctx, s):
    """ملصق خطوات أخذ الدور، قبل اللائحة لتبقى أزرارها آخر ما يظهر. فشله لا يمنع فتح التسجيل."""
    if s["auto"]:
        try:
            await R.send_sticker_event(ctx, s, "guide")
        except Exception:
            R.log.exception("تعذر إرسال ملصق نظام الأدوار")


def student_text(db, s):
    """لائحة الأدوار المثبتة. العنوان في اقتباس: هو الخلفية الملونة الوحيدة التي تظهر في كل تطبيقات تيليغرام."""
    rows = active_rows(db, s["id"])
    lines = ["\u200f✨﷽✨", "\u200f🏫 <b>المدرسة النافعية</b>", "",
             f"<blockquote>\u200f🎙️ <b>أدوار {html.escape(s['course'])}</b></blockquote>", R.STAR_DIVIDER,
             f"\u200f📋 <b>لائحة الأدوار ({len(rows)})</b>" if rows else "\u200f📋 لائحة الأدوار فارغة الآن.", R.STAR_DIVIDER, ""]
    for i, e in enumerate(rows, 1):       # سطر فارغ بين الأسماء: قراءة أسهل على الهاتف
        now = e["status"] == "current"
        lines += [f"\u200f{'🔔' if now else '🌹'} {i}. <b>{html.escape(e['display_name'])}</b>" + (" ← تقرأ الآن" if now else ""), ""]
    done = db.execute("SELECT display_name FROM entries WHERE session_id=? AND status='done' ORDER BY position", (s["id"],)).fetchall()
    if done:
        lines += [f"\u200f✅ <b>قرأن:</b> {'، '.join(html.escape(r['display_name']) for r in done)}", ""]
    sorry = db.execute("SELECT display_name FROM entries WHERE session_id=? AND status='excused' ORDER BY position", (s["id"],)).fetchall()
    if sorry:
        lines += [f"\u200f♻️ <b>اعتذرن:</b> {'، '.join(html.escape(r['display_name']) for r in sorry)}", ""]
    if rows or done or sorry:
        lines += [R.STAR_DIVIDER]
    state = {"open": "تبدأ الأدوار في موعد الحصة.",
             "running": "الأدوار جارية.", "paused": "توقفت الحصة قليلًا، انتظرن.", "finished": "انتهت الحصة، بارك الله فيكنّ."}
    if s["registration_closed"] and s["status"] in ("open", "running"):
        lines += ["\u200f🔒 أُغلق التسجيل."]
    lines += [f"\u200f⏰ {state.get(s['status'], 'الجلسة في المراجعة.')}"]
    return "\n".join(lines)


def student_keyboard(s):
    if s["status"] not in ("open", "running", "paused"):
        return None
    rows = [] if s["registration_closed"] else [[R.btn("✋ أخذ دور", f"roles:join:{s['id']}", "success")]]
    rows.append([R.btn("♻️ أعتذر عن الحضور", f"roles:sorry:{s['id']}")])      # لمن أخذت دورًا ولمن لم تأخذه، ولو أُغلق التسجيل
    return InlineKeyboardMarkup(rows + [[R.btn("❌ إلغاء دوري", f"roles:leave:{s['id']}", "danger")]])


def _who(e, mention=True):
    name = html.escape(e["display_name"])
    return f'<a href="tg://user?id={int(e["user_id"])}">{name}</a>' if mention and int(e["user_id"]) > 0 else name


# ───────────── مجالس تحتاج أدوارًا وأخرى لا ─────────────
async def ask_teacher(bot, course, teacher, chat_id, thread_id, start, times):
    """بعد تذكير نصف الساعة: سؤال المعلمة بدل الفتح مباشرة. سؤال واحد لكل وجهة، والأحدث يحل محل ما قبله."""
    ctx = R._BotCtx(bot)
    with closing(R.db_connect()) as db:
        if R.active_session(db, chat_id, thread_id):
            return False, "توجد جلسة مفتوحة بالفعل في هذه الوجهة"
        old = db.execute("SELECT * FROM asks WHERE chat_id=? AND thread_id=? AND state='pending'", (chat_id, thread_id)).fetchall()
    await load_teachers()
    ids = teacher_ids({"teacher": teacher})
    title = "معلمتنا الفاضلة"
    if ids:
        title = f'<a href="tg://user?id={ids[0]}">{title}</a>'
    with closing(R.db_connect()) as db:
        aid = db.execute("INSERT INTO asks(chat_id,thread_id,course,teacher,start_at,times,created_at) VALUES(?,?,?,?,?,?,?)",
                         (chat_id, thread_id, course, teacher or "", start.isoformat() if start else None, times, R.now_iso())).lastrowid
        db.commit()
    try:
        msg = await bot.send_message(
            chat_id, f"\u200f👑 <b>{title}</b>\n\n\u200f🎙️ {html.escape(course)}\n\n\u200f<b>هل سيكون أخذ أدوار في هذا المجلس؟</b>",
            parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[R.btn("✅ نعم، افتح التسجيل", f"roles:askyes:{aid}", "success")],
                                                                         [R.btn("❌ لا، ليس في هذا المجلس", f"roles:askno:{aid}")]]),
            **R.thread_kwargs(thread_id))
    except Exception:
        _ask_state(aid, "failed")
        raise
    with closing(R.db_connect()) as db:
        db.execute("UPDATE asks SET message_id=? WHERE id=?", (msg.message_id, aid)); db.commit()
    for a in old:
        await _drop_ask(ctx, a, "replaced")
    return True, "سُئلت المعلمة"


def _ask_state(aid, state, was="pending"):
    """ينقل حالة السؤال مرة واحدة؛ True لمن سبق، فلا تفتح ضغطتان جلستين."""
    with closing(R.db_connect()) as db:
        n = db.execute("UPDATE asks SET state=? WHERE id=? AND state=?", (state, aid, was)).rowcount
        db.commit()
    return bool(n)


async def _drop_ask(ctx, a, state):
    if _ask_state(a["id"], state) and a["message_id"]:
        await _delete(ctx, a["chat_id"], a["message_id"])


async def ask_answer(update, context, aid, yes):
    q = update.callback_query
    uid, chat = q.from_user.id, q.message.chat.id
    with closing(R.db_connect()) as db:
        a = db.execute("SELECT * FROM asks WHERE id=?", (aid,)).fetchone()
        staff = bool(a) and R.is_topic_staff(db, a["chat_id"], a["thread_id"], uid)
    if not a or a["chat_id"] != chat or a["state"] != "pending":
        raise R._Early("سبق الجواب عن هذا السؤال.")
    await load_teachers()
    if not (staff or uid in teacher_ids(a) or await R.is_chat_admin(context.bot, chat, uid)):
        raise R._Early("هذا السؤال للمعلمة فقط. إن كان في المجلس أدوار فسيظهر لكِ زر «أخذ دور».")
    if not _ask_state(aid, "yes" if yes else "no"):
        raise R._Early("سبق الجواب عن هذا السؤال.")
    await R.safe_answer(q, "يُفتح التسجيل الآن." if yes else "حسنًا، لا أدوار في هذا المجلس.")
    if yes:
        start = datetime.fromisoformat(a["start_at"]) if a["start_at"] else None
        if start and start <= datetime.now(R.TZ):
            start = None                                # بدأ المجلس: لا مُهل محسوبة من موعد مضى
        try:
            await R.open_session(context.bot, a["course"], a["teacher"], a["chat_id"], a["thread_id"], start, a["times"] if start else "")
        except TelegramError:
            _ask_state(aid, "pending", "yes")           # لم يُفتح شيء: يبقى السؤال لتعيد الضغط
            R.log.exception("تعذر فتح التسجيل بعد موافقة المعلمة")
            return
    if a["message_id"]:
        await _delete(context, a["chat_id"], a["message_id"])


async def expire_asks(ctx, now):
    with closing(R.db_connect()) as db:
        rows = db.execute("SELECT * FROM asks WHERE state='pending'").fetchall()
    for a in rows:
        if (now - datetime.fromisoformat(a["start_at"] or a["created_at"])).total_seconds() / 60 >= ASK_EXPIRES:
            await _drop_ask(ctx, a, "expired")


# ───────────── الرسائل المتغيرة ─────────────
def _session(db, sid):
    return db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()


_buried = {}                # (المجموعة، الموضوع) -> عدد الرسائل بعد رسالة البوت
_posted = {}                # الجلسة -> وقت آخر نشر
_publish_locks = {}


async def on_group_message(update, context):
    m = update.effective_message
    key = (update.effective_chat.id, int(m.message_thread_id or 0) if getattr(m, "is_topic_message", False) else 0)
    await R._edit().on_reply(update, context)
    if key in _buried:                                   # لا تُعد إلا في مجموعة فيها رسالة قراءة قائمة
        _buried[key] += 1


async def lift(ctx, sid, now):
    """تبقى رسالة القراءة آخر المحادثة: تُعاد إلى الأسفل بعد أي رسالة تُكتب بعدها."""
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if (s["status"] in ("running", "paused") and s["call_message_id"] and _buried.get((s["chat_id"], s["thread_id"]))
            and (sid not in _posted or (now - _posted[sid]).total_seconds() >= STAY_LAST)):
        try:
            await publish(ctx, sid, quiet=True)
        except RetryAfter as exc:                        # طلب تيليغرام التمهل: تبقى الرسالة في مكانها حتى تنقضي المدة
            _posted[sid] = now + timedelta(seconds=float(getattr(exc.retry_after, "total_seconds", lambda: exc.retry_after)()))


async def _send(ctx, s, text, rows=None, **kw):
    """يرسل رسالة الدور الجديدة ويحفظها، ويطوي سابقتها كي لا يبقى في المجموعة نداء قديم."""
    msg = await ctx.bot.send_message(s["chat_id"], text, parse_mode=ParseMode.HTML,
                                     reply_markup=InlineKeyboardMarkup(rows) if rows else None, **kw, **R.session_scope(s))
    _buried[(s["chat_id"], s["thread_id"])] = 0
    _posted[s["id"]] = datetime.now(R.TZ)
    with closing(R.db_connect()) as db:
        entry = _session(db, s["id"])["called_entry"]
        db.execute("UPDATE sessions SET call_message_id=?,call_message_entry=? WHERE id=?", (msg.message_id, entry, s["id"])); db.commit()
    await retire(ctx, s)


async def retire(ctx, s):
    """النداء المنتهي يُحذف: نتيجته في اللائحة ثم في التقرير. s: صف الجلسة كما كان قبل الرسالة الجديدة."""
    if s["call_message_id"]:
        await _delete(ctx, s["chat_id"], s["call_message_id"])


async def _strip(ctx, chat_id, message_id):
    try:
        await ctx.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except TelegramError:
        pass                                            # حُذفت الرسالة أو لا أزرار فيها


def reset_call(db, sid):
    """يُستدعى عند كل تغيّر للقارئة، فتُنشر الرسالة مرة واحدة أيًّا كان من سبق إليها: الزر أم المؤقت."""
    db.execute("UPDATE sessions SET called_entry=NULL,phase='',nudges=0 WHERE id=? AND auto=1", (sid,))
    db.execute("DELETE FROM auto_votes WHERE session_id=?", (sid,))


def waiting(db, sid):
    """من لم تُسجَّل قراءتهن بترتيبهن. من تجاوزها الدور مرة تبقى هي التالية، ومن تجاوزها مرتين تتأخر فلعلها غائبة."""
    return db.execute("SELECT * FROM entries WHERE session_id=? AND status='waiting' ORDER BY misses>=2,queue_type,position", (sid,)).fetchall()


def confirmed(db, e, what):
    """ضغطة ثانية خلال OUT_OF_TURN دقائق على الشيء نفسه. الأولى تُحفظ ويُنبَّه إليها."""
    was, _, at = (e["warned"] or "").partition("|")
    if was == what and (datetime.now(R.TZ) - datetime.fromisoformat(at)).total_seconds() <= OUT_OF_TURN * 60:
        db.execute("UPDATE entries SET warned=NULL WHERE id=?", (e["id"],))
        return True
    db.execute("UPDATE entries SET warned=? WHERE id=?", (f"{what}|{R.now_iso()}", e["id"])); db.commit()
    return False


def seal(db, sid):
    """عند انتهاء الحصة: القارئة قرأت، ومن انقطعت ولم تعد إلى القراءة «لم تكمل»."""
    db.execute("UPDATE entries SET status='done' WHERE session_id=? AND status='current'", (sid,))
    db.execute("UPDATE entries SET status='partial' WHERE session_id=? AND status='waiting' AND partial=1", (sid,))


def has_read(db, sid):
    return db.execute("SELECT 1 FROM entries WHERE session_id=? AND (status IN ('done','current') OR partial=1)", (sid,)).fetchone() is not None


def message_of(db, s, mention=True):
    """(النص، الأزرار) للرسالة الجارية: زر القراءة، وتحته «أخذ دور» لمن ليست في اللائحة.
    «انتهت الحصة» يظهر حين يقرأ كل من في اللائحة، أو إذا طال الوقت بلا ضغطة: فقد تكون البقية غائبات."""
    read = [[R.btn("🎙️ أقرأ الآن", f"roles:read:{s['id']}", "success")]]
    join = [] if s["registration_closed"] else [[R.btn("✋ أخذ دور", f"roles:join:{s['id']}")]]
    if s["status"] == "paused":
        return "\u200f📶 <b>توقفت الحصة قليلًا.</b> حين تعود، اضغطي الزر الأخضر عند بدء قراءتك.", read + join
    rows = waiting(db, s["id"])
    end = [[R.btn("⏹ انتهت الحصة", f"roles:end:{s['id']}", "danger")]]
    forgot = [[R.btn("✅ قرأتُ ونسيت الضغط", f"roles:forgot:{s['id']}", "success" if s["phase"] == "ended" else None)]]
    if s["phase"] in ("wrap", "ended"):
        names = "\n".join(f"\u200f🌹 {_who(e, mention)}" for e in rows if int(e["user_id"]) > 0)
        text = ("\u200f📋 <b>قبل نشر التقرير</b>" if s["phase"] == "ended" else "\u200f🌸 <b>هل انتهت الحصة؟</b>") + (f"\n\n\u200fلم تُسجَّل قراءة:\n{names}" if names else "")
        text += "\n\n\u200fمن قرأت ونسيت الضغط، فلتضغط «قرأتُ ونسيت الضغط»."
        return text, forgot if s["phase"] == "ended" else read + forgot + end
    cur = R.current_entry(db, s["id"])
    if not rows and has_read(db, s["id"]):               # قرأ كل من في اللائحة
        head = f"\u200f🎙️ تقرأ الآن: <b>{_who(cur, False)}</b>\n\n\u200f🌸 لا أحد بعدها في اللائحة." if cur else "\u200f🌸 انتهت لائحة الأدوار."
        return head + "\n\u200f👑 معلمتنا الفاضلة، إن انتهت الحصة فاضغطي الزر الأحمر.", join + end
    late = end if s["nudges"] and has_read(db, s["id"]) else []
    if not cur:
        if has_read(db, s["id"]):
            return f"\u200f⏭ التالية: <b>{_who(rows[0], mention)}</b>", read + join + late
        return "\u200fالمدرسة النافعية\n\n\u200f🌿 <b>حان موعد الحصة، نبدأ على بركة الله</b>\n\n\u200fقبل أن تبدئي القراءة\n\u200fضغطة واحدة لتوثيق قراءتكِ 👇", read + join
    return f"\u200f🎙️ تقرأ الآن: <b>{_who(cur, False)}</b>\n\n\u200f⏭ التالية: <b>{_who(rows[0], mention)}</b>", read + join + late


async def call_current(ctx, sid):
    """ينشر رسالة القراءة في آخر المحادثة ويحذف سابقتها. الحجز في القاعدة يسبق الإرسال، فلا تتكرر."""
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        s = _session(db, sid)
        if not s or not s["auto"] or s["status"] != "running" or s["phase"]:
            return
        cur = R.current_entry(db, sid)
        db.execute("UPDATE sessions SET called_entry=?,phase=?,phase_at=?,nudges=0 WHERE id=?",
                   (cur["id"] if cur else None, "reading" if cur else "wait", R.now_iso(), sid))
        db.commit()
    try:
        if cur:
            await R.send_sticker_event(ctx, s, "next")
        await publish(ctx, sid)
    except Forbidden:
        R.log.error("مُنع البوت من الإرسال؛ أُغلقت الجلسة %s", sid)
        _close(sid, "")
    except Exception:
        with closing(R.db_connect()) as db:              # لم تصل الرسالة: تُعاد في الدورة التالية
            db.execute("UPDATE sessions SET phase='' WHERE id=? AND phase IN ('reading','wait')", (sid,)); db.commit()
        raise


async def publish(ctx, sid, quiet=False):
    """quiet: نقل الرسالة نفسها إلى الأسفل، بلا إشعار ولا إشارة إلى أحد."""
    async with _publish_locks.setdefault(sid, asyncio.Lock()):      # تُقرأ الحالة داخل القفل، فلا تبقى رسالتان إن ضغطت طالبة أثناء النقل
        with closing(R.db_connect()) as db:
            s = _session(db, sid)
            if quiet and (s["status"] not in ("running", "paused") or s["status"] == "running" and not s["phase"]):
                return
            text, rows = message_of(db, s, not quiet)
        await _send(ctx, s, text, rows, **({"disable_notification": True} if quiet else {}))


async def refresh_call(ctx, sid):
    """يحدّث اسم التالية (أو من لم تُسجَّل قراءتهن) في الرسالة نفسها حين تتغير اللائحة."""
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
        if not s["auto"] or not s["call_message_id"] or not (s["status"] == "paused" or s["status"] == "running" and s["phase"]):
            return
        text, rows = message_of(db, s)
    try:
        await R.edit_message_safe(ctx.bot, chat_id=s["chat_id"], message_id=s["call_message_id"], text=text,
                                  parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
    except RetryAfter:
        raise
    except TelegramError:
        pass                                            # حلّت محلها رسالة أحدث


def is_due(s, now=None):
    start = s["auto_start"] or cfg(s).get("from")
    return not start or (now or datetime.now(R.TZ)) >= datetime.fromisoformat(start)


async def offer_ready(ctx, sid):
    """عند فتح التسجيل: ما حان موعده أو لا موعد له يظهر زره فورًا، وغيره يظهر عند الموعد من المؤقت. لا يُطلب من المعلمة شيء."""
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        s = _session(db, sid)
        if s["status"] == "open" and is_due(s):
            R.apply_manager_action(db, s, "start")
            R.schedule_push(sid); R.request_refresh(ctx, sid)
    await call_current(ctx, sid)


async def _delete(ctx, chat_id, message_id):
    try:
        await ctx.bot.delete_message(chat_id, message_id)
    except TelegramError:
        await _strip(ctx, chat_id, message_id)          # لا يحذف تيليغرام ما مضى عليه يومان


async def clear_ready(ctx, sid):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
        if not s or not s["ready_message_id"]:
            return
        db.execute("UPDATE sessions SET ready_message_id=NULL WHERE id=?", (sid,)); db.commit()
    await _delete(ctx, s["chat_id"], s["ready_message_id"])


async def pause_notice(ctx, sid):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if s["status"] == "paused":
        await publish(ctx, sid)


async def after_finish(ctx, sid):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
        db.execute("UPDATE sessions SET call_message_id=NULL WHERE id=?", (sid,)); db.commit()
    await clear_ready(ctx, sid)
    await retire(ctx, s)
    await R.send_final_report(ctx, sid)
    await R.send_sticker_event(ctx, s, "finish")


def _close(sid, reason):
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        seal(db, sid)
        n = db.execute("UPDATE sessions SET status='finished',ended_at=?,stop_reason=?,phase='' WHERE id=? AND status<>'finished'",
                       (R.now_iso(), reason, sid)).rowcount
        db.commit()
    return bool(n)


async def finish(ctx, sid, reason=""):
    if _close(sid, reason):
        R.schedule_push(sid)
        R.request_refresh(ctx, sid)
        await after_finish(ctx, sid)


# ───────────── أزرار الطالبات ─────────────
def record(db, s, me, user, status, late=0):
    """يثبت قراءة طالبة في اللائحة، ولو كانت في قائمة الانتظار أو قرأت قبل ترتيبها."""
    sid, shown = s["id"], R._names().name_of(db, user)
    if status == "current":                              # من قبلها في اللائحة ولم تقرأ: لا تبقى «التالية» دائمًا
        db.execute("UPDATE entries SET misses=misses+1 WHERE session_id=? AND status='waiting' AND queue_type=? AND position<?",
                   (sid, me["queue_type"], me["position"]))
    db.execute("UPDATE entries SET status=?,display_name=?,username=?,queue_type='main',late=?,partial=0 WHERE id=?", (status, shown, user.username, late, me["id"]))
    if not db.execute("SELECT 1 FROM entries WHERE session_id=? AND status='waiting' AND misses<2", (sid,)).fetchone():
        db.execute("UPDATE entries SET misses=0 WHERE session_id=? AND status='waiting'", (sid,))      # عاد الدور إليهن، فلا تسبقهن من تسجّل بعدهن
    R.promote_waitlist(db, sid)
    return shown


async def student_action(update, context, action, sid, arg):
    q = update.callback_query
    user, uid = q.from_user, q.from_user.id
    if action in OLD_ACTIONS:
        raise R._Early("تغيّر هذا الزر. حين تبدئين القراءة اضغطي «أقرأ الآن» في آخر رسالة.")
    teacher = action != "leave" and await is_lesson_teacher(sid, uid)
    staff = action == "end" and (teacher or uid in R.ADMIN_IDS or await R.is_chat_admin(context.bot, q.message.chat.id, uid))
    shown = over = None
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        s = _session(db, sid)
        if not s or not s["auto"] or q.message.chat.id != s["chat_id"]:
            raise R._Early("هذا الزر لم يعد يعمل.")
        if s["status"] not in ("open", "running", "paused"):
            raise R._Early("انتهت الحصة، بارك الله فيكِ.")
        me = db.execute("SELECT * FROM entries WHERE session_id=? AND user_id=?", (sid, uid)).fetchone()
        cur = R.current_entry(db, sid)
        if action == "leave":
            if not me or me["status"] not in ("waiting", "current"):
                raise R._Early("ليس لك دور مسجّل.")
            db.execute("UPDATE entries SET status=? WHERE id=?", ("partial" if me["partial"] else "cancelled", me["id"]))
            R.promote_waitlist(db, sid)
            if me["status"] == "current":
                reset_call(db, sid)
            answer = "أُلغي دورك. إن غيّرتِ رأيك فاضغطي «أخذ دور» من جديد."
        elif action == "sorry":
            if teacher:
                raise R._Early("هذا الزر للطالبات. لاعتذارك عن الحصة راسلي الإدارة.")
            if me and me["status"] == "excused":
                raise R._Early("اعتذارك مسجّل. إن استطعتِ الحضور فاضغطي «أخذ دور».")
            if me and me["status"] == "done":
                raise R._Early("قراءتك مسجّلة ✅ بارك الله فيكِ.")
            shown = R._names().name_of(db, user)
            if me:
                db.execute("UPDATE entries SET status='excused',display_name=?,username=? WHERE id=?", (shown, user.username, me["id"]))
            else:
                db.execute("""INSERT INTO entries(session_id,user_id,display_name,username,queue_type,position,status,registered_at)
                              VALUES(?,?,?,?,'main',(SELECT COALESCE(MAX(position),0)+1 FROM entries WHERE session_id=?),'excused',?)""",
                           (sid, uid, shown, user.username, sid, R.now_iso()))
            R.promote_waitlist(db, sid)
            if me and me["status"] == "current":
                reset_call(db, sid)
            answer = "سُجّل اعتذارك ♻️ بارك الله فيكِ.\nإن استطعتِ الحضور فاضغطي «أخذ دور»."
        elif action == "end":
            if s["status"] != "running" or not has_read(db, sid):
                raise R._Early("لم تُسجَّل أي قراءة بعد.")
            if not (staff or R.is_topic_staff(db, s["chat_id"], s["thread_id"], uid)):
                if not me or me["status"] not in ("waiting", "current", "done"):
                    raise R._Early("هذا الزر للمعلمة.")
                db.execute("INSERT OR IGNORE INTO auto_votes(session_id,user_id) VALUES(?,?)", (sid, uid))
                if db.execute("SELECT COUNT(*) FROM auto_votes WHERE session_id=?", (sid,)).fetchone()[0] < 2:
                    db.commit()
                    raise R._Early("هذا الزر للمعلمة. إن انتهت الحصة فعلًا، فضغطة طالبة أخرى تنهيها.")
            over = "ended" if s["phase"] not in ("wrap", "ended") and any(int(e["user_id"]) > 0 for e in waiting(db, sid)) else "finish"
            if over == "ended":                          # لم تُعرض أسماء من لم تُسجَّل قراءتهن بعد: لهن مهلة قبل التقرير
                db.execute("UPDATE entries SET status='done' WHERE session_id=? AND status='current'", (sid,))
                db.execute("UPDATE sessions SET phase='ended',phase_at=?,called_entry=NULL WHERE id=?", (R.now_iso(), sid))
            answer = "انتهت الحصة، بارك الله فيكِ."
        else:
            if teacher:
                raise R._Early("هذا الزر للطالبات، بارك الله فيكِ.")
            if me and me["status"] in ("current", "done"):
                raise R._Early("قراءتك مسجّلة ✅ بارك الله فيكِ.")
            if not me or me["status"] != "waiting":      # ليست في اللائحة: لم تأخذ دورًا، أو ألغته
                raise R._Early("التسجيل مغلق، واسمك ليس في اللائحة." if s["registration_closed"] else
                               "خذي دورك أولًا: اضغطي «✋ أخذ دور»، ثم اضغطي «أقرأ الآن» حين يأتي دورك.")
            if action == "forgot" and s["phase"] in ("wrap", "ended") or s["phase"] == "ended":
                shown = record(db, s, me, user, "done", 1)
                db.execute("UPDATE sessions SET phase_at=? WHERE id=?", (R.now_iso(), sid))
            else:
                if cur and s["status"] == "running" and s["phase"] == "reading" and _waited(s) < JUST_STARTED:
                    raise R._Early(f"بدأت «{cur['display_name'][:40]}» القراءة قبل قليل.\nاضغطي الزر حين تبدئين أنتِ القراءة.")
                first = next((e for e in waiting(db, sid) if int(e["user_id"]) > 0), None)
                if first and first["id"] != me["id"] and s["phase"] != "wrap":
                    if not confirmed(db, me, str(first["id"])):
                        raise R._Early(f"⚠️ ليس دورك بعد. الدور الآن لأختك «{first['display_name'][:40]}»، فنرجو احترام الترتيب.\n\nإن كانت غائبة أو أذنت لك المعلمة، فاضغطي مرة ثانية.")
                if cur:
                    db.execute("UPDATE entries SET status='done' WHERE id=?", (cur["id"],))
                    db.execute("INSERT INTO undo_log(session_id,entry_id,status) VALUES(?,?,'done')", (sid, cur["id"]))
                shown = record(db, s, me, user, "current")
                db.execute("UPDATE sessions SET status='running' WHERE id=?", (sid,))
                reset_call(db, sid)
            answer = "سُجّلت قراءتك ✅ بارك الله فيكِ."
        db.commit()
    await R.safe_answer(q, answer, action in ("leave", "sorry"))
    R.schedule_push(sid)
    if over:
        try:
            await (publish if over == "ended" else finish)(context, sid)
        except TelegramError:
            R.log.exception("تعذر إرسال رسالة نهاية الحصة")
        R.request_refresh(context, sid)
        return
    if shown:
        try:                                             # من قرأت أو اعتذرت فهي من طالبات الحصة؛ لا يؤثر فيه أي عطل
            import students_module
            students_module.add_member(s["course"], uid, shown, user.username, "roles")
        except Exception:
            R.log.exception("تعذر تسجيل انتماء الطالبة من الأدوار")
    try:
        await call_current(context, sid)
    except TelegramError:
        R.log.exception("تعذر إرسال رسالة الأدوار؛ يعيدها المؤقت")
    R.request_refresh(context, sid)
    if shown:
        try:
            await R._names().ask_if_needed(context, sid, user)
        except TelegramError:
            R.log.exception("تعذر سؤال الطالبة عن اسمها العربي")


# ───────────── المؤقت ─────────────
def _waited(s, now=None):
    return ((now or datetime.now(R.TZ)) - datetime.fromisoformat(s["phase_at"])).total_seconds() / 60 if s["phase_at"] else 0


async def tick_session(ctx, sid, now):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
        rows, started = waiting(db, sid), has_read(db, sid)
    c, waited = cfg(s), _waited(s, now)
    if s["status"] == "open":
        if s["auto_start"] and (now - datetime.fromisoformat(s["auto_start"])).total_seconds() / 60 > CLOSE_LATE:
            await _close_quietly(ctx, sid)                # كان البوت متوقفًا طوال الحصة
        elif is_due(s, now):
            await offer_ready(ctx, sid)
    elif s["status"] == "paused":
        if waited >= c["pause"]:
            await finish(ctx, sid, "cut")
    elif not s["phase"]:
        await call_current(ctx, sid)
    elif s["phase"] in ("wrap", "ended"):
        if waited >= (c["end"] if s["phase"] == "wrap" else ENDED_WAIT):
            await finish(ctx, sid)
    elif s["phase"] == "wait" and not started:
        if waited >= (CLOSE_LATE if s["auto_start"] else CLOSE_MANUAL):
            await _close_quietly(ctx, sid)
    elif not rows and waited >= c["nudge"] + c["end"]:      # قرأ كل من في اللائحة ولم يُضغط «انتهت الحصة»
        await finish(ctx, sid)
    elif rows and c["nudge"] <= waited < c["nudge"] + c["end"]:
        if not s["nudges"]:                              # قد تكون القارئة لم تنته: لا يتغير شيء إلا ظهور زر «انتهت الحصة»
            with closing(R.db_connect()) as db:
                db.execute("UPDATE sessions SET nudges=1 WHERE id=? AND phase=? AND phase_at=?", (sid, s["phase"], s["phase_at"])); db.commit()
            R.request_refresh(ctx, sid)
    elif waited >= c["nudge"] + c["end"]:
        with closing(R.db_connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            n = db.execute("UPDATE sessions SET phase='wrap',phase_at=?,called_entry=NULL WHERE id=? AND status='running' AND phase=? AND phase_at=?",
                           (now.isoformat(), sid, s["phase"], s["phase_at"])).rowcount
            if not n:
                return                                   # ضغطت طالبة في اللحظة نفسها
            db.execute("UPDATE entries SET status='done' WHERE session_id=? AND status='current'", (sid,)); db.commit()
        R.schedule_push(sid)
        try:
            await publish(ctx, sid)
        except Exception:
            with closing(R.db_connect()) as db:          # لم يصل السؤال: يُعاد، ولا يُنشر التقرير قبله
                db.execute("UPDATE sessions SET phase=?,phase_at=? WHERE id=? AND phase='wrap'", (s["phase"], s["phase_at"], sid)); db.commit()
            raise
        R.request_refresh(ctx, sid)


async def _close_quietly(ctx, sid):
    """لم تقرأ أي طالبة: لا تقرير ولا غياب، فلعل الحصة لم تُعقد."""
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if _close(sid, ""):
        R.schedule_push(sid); R.request_refresh(ctx, sid)
        await clear_ready(ctx, sid)
        await retire(ctx, s)


async def tick(ctx, now=None):
    now = now or datetime.now(R.TZ)
    await expire_asks(ctx, now)
    await R._names().expire(ctx, now)
    await R._names().sync(ctx)
    await R._edit().expire(ctx, now)
    with closing(R.db_connect()) as db:
        ids = [r[0] for r in db.execute("SELECT id FROM sessions WHERE auto=1 AND message_id IS NOT NULL AND status IN ('open','running','paused')")]   # ما لم تُنشر لائحته بعد لا يُنشر زر قراءته
    for sid in ids:
        try:
            await tick_session(ctx, sid, now)
            await lift(ctx, sid, now)
        except Exception:
            R.log.exception("تعذرت دورة الإدارة الآلية للجلسة %s", sid)


def rebase(db):
    """بعد إعادة تشغيل البوت تبدأ المُهل من جديد. والجلسة الجارية من الإصدار السابق: من نوديت ولم تُجب تعود إلى اللائحة."""
    db.execute("""UPDATE entries SET status='waiting' WHERE status='current' AND session_id IN
                  (SELECT id FROM sessions WHERE auto=1 AND status='running' AND phase='calling')""")
    db.execute("UPDATE sessions SET phase='',called_entry=NULL WHERE auto=1 AND status='running' AND phase IN ('calling','idle')")
    db.execute("UPDATE sessions SET phase_at=? WHERE auto=1 AND status IN ('running','paused')", (R.now_iso(),))
    # جلسة انقطع فتحها بإعادة التشغيل قبل نشر لائحتها: تُنهى كي لا تحجز المجموعة
    db.execute("UPDATE sessions SET status='finished',ended_at=? WHERE auto=1 AND message_id IS NULL AND status IN ('open','running','paused')", (R.now_iso(),))
    db.commit()


async def loop(ctx):
    with closing(R.db_connect()) as db:
        rebase(db)
    while True:
        await asyncio.sleep(TICK)
        try:
            await tick(ctx)
        except Exception:
            R.log.exception("فشلت دورة الإدارة الآلية")
