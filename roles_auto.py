"""الإدارة الآلية للأدوار: ينادي البوت الطالبات بالترتيب دون ضغط من المعلمة.

مفعّلة في كل الجلسات، ومُددها من اللوحة (صفحة تشغيل الأدوار). البوت لا يسمع التلاوة، فيعتمد على زرين: «أنا حاضرة» و«أنهيت دوري».
الحالة كلها محفوظة في قاعدة الأدوار، فلا تضيع بإعادة تشغيل البوت.

المراحل (sessions.phase): calling نداء ينتظر الحضور | reading تقرأ | idle انتهت اللائحة | paused توقف مؤقت.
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
from telegram.error import Forbidden, TelegramError

import roles_module as R

DEFAULTS = {"present": 2, "nudge": 15, "close": 10, "pause": 15}      # بالدقائق
EMPTY_CLOSE = 30            # حصة بدأت ولم تسجّل فيها أي طالبة: تُغلق بعد هذه المدة
ANSWER_WAIT = 3             # سُئل «هل انتهت قراءتها؟» ولم يجب أحد: يُسجَّل دورها وتُنادى التالية
STILL_MORE = 5              # أُجيب «ما زالت تقرأ»: يُعاد السؤال بعد هذه المدة
SILENT_CALLS = 3            # نداءات متتالية بلا أي جواب: يتوقف النداء ويُسأل «هل ما زالت الحصة مستمرة؟»
REMIND_AGAIN = 15          # تذكير ثانٍ للمعلمة إن مرّ هذا الوقت على الموعد ولم تبدأ
CLOSE_LATE = 60             # لم تبدأ المعلمة بعد هذه المدة من الموعد: تُغلق اللائحة بلا تقرير ولا غياب
ASK_EXPIRES = 120           # سؤال «هل سيكون أخذ أدوار؟» بلا جواب: يُحذف بعد هذه المدة من بداية المجلس
CLOSE_MANUAL = 180          # والمثل لجلسة فُتحت بـ /roles_open ولا موعد لها
TICK = 5.0
STUDENT_ACTIONS = {"ready", "here", "fin", "still", "gone", "back", "over", "leave"}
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


def mark(db, sid, course, start=None, times=""):
    """يدير البوت كل جلسة. ويُستثنى تكرار الحصة نفسها في مجموعة ثانية، كي لا ينادي طالبتين معًا."""
    stamp = start.isoformat() if start else None
    if start and db.execute("SELECT 1 FROM sessions WHERE auto=1 AND course=? AND auto_start=? AND id<>?", (course, stamp, sid)).fetchone():
        return False
    db.execute("UPDATE sessions SET auto=1,auto_start=?,auto_cfg=? WHERE id=?",
               (stamp, json.dumps({**minutes(), "times": times}, ensure_ascii=False), sid))
    return True


def cfg(s):
    try:
        return {**DEFAULTS, **json.loads(s["auto_cfg"] or "{}")}
    except ValueError:
        return dict(DEFAULTS)


def minutes_ar(n):
    return "دقيقة" if n == 1 else "دقيقتين" if n == 2 else f"{n} دقائق" if n <= 10 else f"{n} دقيقة"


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


def student_text(db, s):
    rows, c = active_rows(db, s["id"]), cfg(s)
    lines = [*R.SCHOOL_HEADER, f"\u200f🎙️ <b>أدوار {html.escape(s['course'])}</b>"]
    if s["status"] in ("open", "running", "paused") and not s["registration_closed"]:
        lines += ["", "\u200f<b>كيف تأخذين دورك؟</b>",
                  "\u200f1️⃣ اضغطي الزر الأخضر «أخذ دور».",
                  "\u200f2️⃣ انتظري حتى نناديك باسمك.",
                  "\u200f3️⃣ اضغطي «أنا حاضرة»، ثم اقرئي."]
    lines += ["", R.STAR_DIVIDER, f"\u200f📋 <b>لائحة الأدوار ({len(rows)})</b>" if rows else "\u200f📋 لائحة الأدوار فارغة الآن.", ""]
    for i, e in enumerate(rows, 1):       # سطر فارغ بين الأسماء: قراءة أسهل على الهاتف
        now = e["status"] == "current"
        lines += [f"\u200f{'🔔' if now else '🌹'} {i}. <b>{html.escape(e['display_name'])}</b>" + (" ← دورها الآن" if now else ""), ""]
    done = db.execute("SELECT display_name FROM entries WHERE session_id=? AND status='done' ORDER BY position", (s["id"],)).fetchall()
    if done:
        lines += [f"\u200f✅ <b>أتممن:</b> {'، '.join(html.escape(r['display_name']) for r in done)}", ""]
    lines += [R.STAR_DIVIDER]
    state = {"open": "يبدأ النداء حين تكون المعلمة مستعدة." + (f"\n\u200fموعد الحصة:\n{c['times']}" if c.get("times") else ""),
             "running": "الأدوار جارية.", "paused": "توقفت الحصة قليلًا، انتظرن.", "finished": "انتهت الحصة، بارك الله فيكنّ."}
    if s["registration_closed"] and s["status"] in ("open", "running"):
        lines += ["\u200f🔒 أُغلق التسجيل."]
    lines += [f"\u200f⏰ {state.get(s['status'], 'الجلسة في المراجعة.')}"]
    return "\n".join(lines)


def student_keyboard(s):
    if s["status"] not in ("open", "running", "paused"):
        return None
    rows = [] if s["registration_closed"] else [[R.btn("✋ أخذ دور", f"roles:join:{s['id']}", "success")]]
    return InlineKeyboardMarkup(rows + [[R.btn("❌ إلغاء دوري", f"roles:leave:{s['id']}", "danger")]])


def _who(e, mention=True):
    name = html.escape(e["display_name"])
    return f'<a href="tg://user?id={int(e["user_id"])}">{name}</a>' if mention and int(e["user_id"]) > 0 else name


def _join_rows(s, style=None):
    """زر «أخذ دور» في رسائل النداء والقراءة ونهاية اللائحة، لا في الأسئلة ولا في التوقف: أزرارها أجوبتها وحدها. بلا لون حيث يوجد زر أخضر آخر يُطلب ضغطه."""
    return [] if s["registration_closed"] else [[R.btn("✋ أخذ دور", f"roles:join:{s['id']}", style)]]


def _gone_btn(sid):
    return [R.btn("📶 انقطعت الحصة", f"roles:gone:{sid}")]          # في سؤال «هل انتهت قراءتها؟» وحده، كي لا يُفهم في كل دور أن الحصة انتهت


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


async def _send(ctx, s, text, rows=None):
    """يرسل رسالة الدور الجديدة ويحفظها، ويطوي سابقتها كي لا يبقى في المجموعة نداء قديم."""
    msg = await ctx.bot.send_message(s["chat_id"], text, parse_mode=ParseMode.HTML,
                                     reply_markup=InlineKeyboardMarkup(rows) if rows else None, **R.session_scope(s))
    with closing(R.db_connect()) as db:
        entry = _session(db, s["id"])["called_entry"]
        db.execute("UPDATE sessions SET call_message_id=?,call_message_entry=? WHERE id=?", (msg.message_id, entry, s["id"])); db.commit()
    await retire(ctx, s)


async def retire(ctx, s):
    """النداء المنتهي يُحذف: نتيجته في اللائحة ثم في التقرير. s: صف الجلسة كما كان قبل الرسالة الجديدة."""
    if s["call_message_id"]:
        await _delete(ctx, s["chat_id"], s["call_message_id"])


def _missed_line(db, s, cur):
    """من لم تجب النداء السابق: يُذكر ذلك في النداء التالي كي تعلم أنها ستُنادى ثانية."""
    e = db.execute("SELECT * FROM entries WHERE id=? AND status='waiting' AND misses>0", (s["call_message_entry"],)).fetchone()
    return f"\n\n\u200f⏳ لم تجب {_who(e, False)}، وسنناديها مرة أخرى." if e and cur and e["id"] != cur["id"] else ""


async def _strip(ctx, chat_id, message_id):
    try:
        await ctx.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except TelegramError:
        pass                                            # حُذفت الرسالة أو لا أزرار فيها


def reset_call(db, sid):
    """يُستدعى عند كل تغيّر للدور الحالي، فيُعاد النداء مرة واحدة أيًّا كان من سبق إليه: الزر أم المؤقت."""
    db.execute("UPDATE sessions SET called_entry=NULL,phase='',nudges=0 WHERE id=? AND auto=1", (sid,))
    db.execute("DELETE FROM auto_votes WHERE session_id=?", (sid,))


async def call_current(ctx, sid):
    """ينادي صاحبة الدور الحالي. الحجز في القاعدة يسبق الإرسال، فلا يتكرر النداء."""
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        s = _session(db, sid)
        if not s or not s["auto"] or s["status"] != "running":
            return
        cur = R.advance(db, sid)
        if cur and s["called_entry"] == cur["id"] and s["phase"] in ("calling", "reading") or (not cur and s["phase"] == "idle"):
            db.commit(); return
        manual = bool(cur) and int(cur["user_id"]) < 0           # أُضيفت بالاسم: لا حساب لها تضغط به «أنا حاضرة»
        phase = "idle" if not cur else "reading" if manual else "calling"
        db.execute("UPDATE sessions SET called_entry=?,phase=?,phase_at=?,nudges=0 WHERE id=?",
                   (cur["id"] if cur else None, phase, R.now_iso(), sid))
        db.commit()
        rows = active_rows(db, sid)
        any_entry = db.execute("SELECT 1 FROM entries WHERE session_id=?", (sid,)).fetchone()
        s = _session(db, sid)
        missed = _missed_line(db, s, cur)
    c = cfg(s)
    try:
        if not cur:
            text = (f"\u200f🌸 انتهت لائحة الأدوار.\n\u200fمن تأخرت وتريد القراءة فلتضغط «أخذ دور» خلال {minutes_ar(c['close'])}." if any_entry else
                    "\u200f🌸 بدأت الحصة، ولم تسجّل أي طالبة بعد.\n\u200f👇 من تريد القراءة فلتضغط الزر الأخضر.")
            await _send(ctx, s, text + "\n\n\u200f👑 معلمتنا الفاضلة\n\u200fإن انتهت الحصة فاضغطي الزر الأحمر.",
                        _join_rows(s, "success") + [[R.btn("⏹ انتهت الحصة", f"roles:over:{sid}", "danger")]])
        else:
            following = next((e for e in rows if e["id"] != cur["id"]), None)
            await R.send_sticker_event(ctx, s, "next")
            if manual:
                await _send(ctx, s, _reading_text(cur, following) + missed, _reading_rows(s, cur))
            else:
                second = "\n\u200f(النداء الثاني والأخير)" if cur["misses"] else ""
                await _send(ctx, s, f"\u200f🔔 <b>حان دورك</b>{second}\n\n\u200f🌹 <b>{_who(cur)}</b> 🌹\n\n\u200f👇 اضغطي الزر الأخضر الآن.\n"
                            f"\u200fننتظرك {minutes_ar(c['present'])}." + _next_line(following) + missed,
                            [[R.btn("✅ أنا حاضرة", f"roles:here:{sid}:{cur['user_id']}", "success")], *_join_rows(s)])
    except Forbidden:
        R.log.error("مُنع البوت من الإرسال؛ أُغلقت الجلسة %s", sid)
        _close(sid, "")
    except Exception:
        with closing(R.db_connect()) as db:              # لم يصل النداء: لا يُحتسب على الطالبة، ويُعاد في الدورة التالية
            db.execute("UPDATE sessions SET called_entry=NULL,phase='' WHERE id=?", (sid,)); db.commit()
        raise


def _next_line(e):
    return f"\n\n\u200fتستعد بعدها: {html.escape(e['display_name'])}" if e else ""


def _reading_text(cur, following):
    how = ("بعد أن تنهي قراءتها، اضغطي عنها الزر الأزرق." if int(cur["user_id"]) < 0 else "بعد أن تنهي قراءتك، اضغطي الزر الأزرق.")
    return f"\u200f🎙️ تقرأ الآن\n\n\u200f🌹 <b>{_who(cur, False)}</b> 🌹\n\n\u200f👇 {how}" + _next_line(following)


def _reading_rows(s, cur):
    label = "🏁 انتهت قراءتها" if int(cur["user_id"]) < 0 else "🏁 أنهيت دوري"
    return [[R.btn(label, f"roles:fin:{s['id']}:{cur['user_id']}", "primary")], *_join_rows(s)]


def ready_stage(s, now=None):
    """0 قبل الموعد (لا تظهر رسالة المعلمة)، 1 عند الموعد، 2 بعد مدة التذكير الثاني."""
    late = ((now or datetime.now(R.TZ)) - datetime.fromisoformat(s["auto_start"])).total_seconds() / 60
    return 2 if late >= REMIND_AGAIN else 1 if late >= 0 else 0


async def offer_ready(ctx, sid):
    """عند فتح التسجيل: قبل الموعد لا شيء، والمؤقت يرسل الزر عند الموعد. وما لا موعد له يظهر زره فورًا."""
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    stage = ready_stage(s) if s["auto_start"] else 0
    if stage or not s["auto_start"]:
        await ready_message(ctx, sid, stage)


async def ready_message(ctx, sid, stage=0):
    """رسالة المعلمة الوحيدة، بزر واحد. تُحذف سابقتها فلا تبقى إلا واحدة، وتُحذف كلها عند البدء."""
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if s["status"] != "open":
        return
    await load_teachers()
    ids = teacher_ids(s)
    title = "معلمتنا الفاضلة"
    if stage and ids:                    # إشعار باسمها عند الموعد
        title = f'<a href="tg://user?id={ids[0]}">{title}</a>'
    head = {0: "", 1: "\u200f⏰ حان موعد الحصة.\n\n"}.get(stage, "\u200f⏰ ما زلنا ننتظر بدء الحصة.\n\n")
    msg = await ctx.bot.send_message(
        s["chat_id"], f"{head}\u200f👑 <b>{title}</b>\n\n\u200fحين تستعدين اضغطي هذا الزر، فينادي البوت الطالبات بالترتيب.",
        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[R.btn("▶️ أنا مستعدة، ابدأ النداء", f"roles:ready:{sid}", "primary")], *_join_rows(s, "success")]),
        **R.session_scope(s))
    with closing(R.db_connect()) as db:
        db.execute("UPDATE sessions SET ready_message_id=?,ready_stage=? WHERE id=?", (msg.message_id, stage, sid)); db.commit()
    if s["ready_message_id"]:
        await _delete(ctx, s["chat_id"], s["ready_message_id"])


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


def all_silent(db, sid, streak):
    """لا جواب من أحد: ثلاثة نداءات متتالية، أو نودي على كل من في اللائحة (اثنتين فأكثر) فلم تجب واحدة."""
    rows = active_rows(db, sid)
    return bool(rows) and (streak >= SILENT_CALLS or streak >= 2 and len(rows) >= 2 and all(e["misses"] for e in rows))


async def silence_question(ctx, sid):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if s["status"] == "paused":
        await _send(ctx, s, f"\u200f🌸 <b>هل ما زالت الحصة مستمرة؟</b>\n\n\u200fنادينا الطالبات ولم يصلنا جواب، فتوقف النداء مؤقتًا. أدواركنّ محفوظة.\n\n"
                    f"\u200fإن لم يصل جواب خلال {minutes_ar(cfg(s)['pause'])} أنهى البوت الحصة ونشر التقرير.",
                    [[R.btn("✅ نعم، مستمرة", f"roles:back:{sid}", "success")], [R.btn("⏹ لا، انتهت الحصة", f"roles:over:{sid}", "danger")]])


async def pause_notice(ctx, sid):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if s["status"] == "paused":
        await _send(ctx, s, f"\u200f📶 <b>توقفت الحصة قليلًا.</b>\n\u200fانتظرن من فضلكنّ، فأدواركنّ محفوظة.\n\n"
                    f"\u200fإن لم تُستأنف الحصة خلال {minutes_ar(cfg(s)['pause'])} أنهاها البوت ونشر التقرير.",
                    [[R.btn("▶️ عادت الحصة", f"roles:back:{sid}", "success")], [R.btn("⏹ انتهت الحصة", f"roles:over:{sid}", "danger")]])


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
def _vote(db, sid, uid):
    """يسجّل بلاغ طالبة، ويعيد True إن اتفقت عليه طالبتان (أو الوحيدة المسجّلة)؛ فلا تكفي ضغطة خاطئة."""
    db.execute("INSERT OR IGNORE INTO auto_votes(session_id,user_id) VALUES(?,?)", (sid, uid))
    votes = db.execute("SELECT COUNT(*) FROM auto_votes WHERE session_id=?", (sid,)).fetchone()[0]
    size = db.execute("SELECT COUNT(*) FROM entries WHERE session_id=? AND user_id>0 AND status IN ('waiting','current','done')",
                      (sid,)).fetchone()[0]
    return votes >= min(2, size)


async def student_action(update, context, action, sid, arg):
    q = update.callback_query
    uid = q.from_user.id
    manager = uid in R.ADMIN_IDS or await R.is_chat_admin(context.bot, q.message.chat.id, uid) or await is_lesson_teacher(sid, uid)
    then, alert = None, True
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        s = _session(db, sid)
        if not s or not s["auto"] or q.message.chat.id != s["chat_id"]:
            raise R._Early("هذا الزر لم يعد يعمل.")
        if s["status"] not in ("open", "running", "paused"):
            raise R._Early("انتهت الحصة، بارك الله فيكِ.")
        me = db.execute("SELECT * FROM entries WHERE session_id=? AND user_id=?", (sid, uid)).fetchone()
        known = manager or bool(me and me["status"] in ("waiting", "current", "done"))
        cur = R.current_entry(db, sid)
        if action == "ready":
            if s["status"] != "open":
                raise R._Early("بدأت الأدوار بالفعل.")
            due = not s["auto_start"] or datetime.now(R.TZ) >= datetime.fromisoformat(s["auto_start"])
            if not manager and not (due and me and me["status"] == "waiting"):
                raise R._Early("هذا الزر للمعلمة. لأخذ دور اضغطي الزر الأخضر «أخذ دور».")
            if manager or _vote(db, sid, uid):          # معلمة لا يعرفها البوت أو لا تستطيع الضغط: تكفي طالبتان بعد الموعد
                R.apply_manager_action(db, s, "start")
                then, answer = "call", "بدأ النداء، بارك الله فيكِ."
            else:
                answer = "هذا الزر للمعلمة. إن كانت الحصة قد بدأت فعلًا، فضغطة طالبة أخرى تبدأ النداء."
        elif action == "leave":
            if not me or me["status"] not in ("waiting", "current"):
                raise R._Early("ليس لك دور مسجّل.")
            db.execute("UPDATE entries SET status=? WHERE id=?", ("cancelled" if s["status"] == "open" else "excused", me["id"]))
            R.promote_waitlist(db, sid)
            if me["status"] == "current":
                reset_call(db, sid)
                then = "call" if s["status"] == "running" else None
            answer = "أُلغي دورك. إن غيّرتِ رأيك فاضغطي «أخذ دور» من جديد."
        elif action == "gone":
            if s["status"] != "running":
                raise R._Early("الحصة متوقفة بالفعل، انتظري قليلًا.")
            if not known:
                raise R._Early("هذا الزر للمسجّلات في الأدوار.")
            if manager or _vote(db, sid, uid):
                R.apply_manager_action(db, s, "hold")
                then, answer = "pause", "توقفت الحصة مؤقتًا، ودورك محفوظ."
            else:
                answer = "وصلت ملاحظتك. إن ضغطت طالبة أخرى الزر نفسه توقفت الحصة مؤقتًا."
        elif action == "over" and s["status"] == "running" and s["phase"] == "idle" and not cur:
            if not manager:                              # لا حاجة إلى بديل عنها: يغلقها البوت وحده بعد دقائق
                raise R._Early("هذا الزر للمعلمة فقط. لأخذ دور اضغطي الزر الأخضر «أخذ دور».")
            then, answer = "end", "انتهت الحصة، بارك الله فيكِ."
        elif action == "over":
            if s["status"] != "paused":
                raise R._Early("الحصة مستمرة.")
            if not known:
                raise R._Early("هذا الزر للمسجّلات في الأدوار.")
            if manager or _vote(db, sid, uid):
                then, answer = "over", "انتهت الحصة، بارك الله فيكنّ."
            else:
                answer = "وصلت ملاحظتك. إن ضغطت طالبة أخرى الزر نفسه انتهت الحصة ونُشر التقرير."
        elif action == "back":
            if s["status"] != "paused":
                raise R._Early("الحصة مستمرة.")
            if not known:
                raise R._Early("هذا الزر للمسجّلات في الأدوار.")
            R.apply_manager_action(db, s, "resume")
            then, answer = "call", "تستمر الحصة الآن."
        else:                                            # here | fin | still: تخص صاحبة الدور
            if s["status"] == "paused":
                raise R._Early("الحصة متوقفة مؤقتًا، انتظري قليلًا.")
            if not cur or str(cur["user_id"]) != arg or cur["id"] != s["called_entry"]:
                place = place_of(db, sid, uid)
                raise R._Early(f"هذا الزر لدور مضى. ترتيبك الآن: {place}، وسنناديك باسمك." if place else "هذا الزر لدور مضى.")
            helper = known and (int(cur["user_id"]) < 0 or s["nudges"] > 0)      # بعد التذكير يكفي أن تجيب إحدى المسجّلات
            if uid != cur["user_id"] and not (manager or (action != "here" and helper)):
                place = place_of(db, sid, uid)
                raise R._Early(f"هذا الزر لـ«{cur['display_name'][:40]}» الآن. " + (f"ترتيبك: {place}، وسنناديك باسمك." if place else
                               "لأخذ دور اضغطي الزر الأخضر «أخذ دور» في رسالة التسجيل."))
            db.execute("UPDATE sessions SET silent=0 WHERE id=?", (sid,))
            if action == "fin":
                R.apply_manager_action(db, s, "done")
                then, answer = "call", "بارك الله فيكِ، سُجّل دورك." if uid == cur["user_id"] else "تم."
            else:
                if action == "here" and s["phase"] == "reading":
                    raise R._Early("سُجّل حضورك. اقرئي، ثم اضغطي «أنهيت دوري».")
                back = 0 if action == "here" else max(0, cfg(s)["nudge"] - STILL_MORE)
                db.execute("UPDATE sessions SET phase='reading',phase_at=?,nudges=0,silent=0 WHERE id=?",
                           ((datetime.now(R.TZ) - timedelta(minutes=back)).isoformat(), sid))
                then, answer = "read", "تفضلي بالقراءة. بعدها اضغطي الزر الأزرق «أنهيت دوري»." if action == "here" else "حسنًا، ننتظر."
        db.commit()
        following = next((e for e in active_rows(db, sid) if not cur or e["id"] != cur["id"]), None)
    await R.safe_answer(q, answer, alert)
    R.schedule_push(sid)
    R.request_refresh(context, sid)
    try:
        if then == "read":
            await R.edit_message_safe(context.bot, chat_id=s["chat_id"], message_id=q.message.message_id, text=_reading_text(cur, following),
                                      parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(_reading_rows(s, cur)))
        elif then == "call":
            await clear_ready(context, sid)
            await call_current(context, sid)
        elif then == "pause":
            await pause_notice(context, sid)
        elif then == "over":
            await finish(context, sid, "teacher" if manager else "cut")
        elif then == "end":                              # اكتملت اللائحة: نهاية عادية لا قطع للحصة
            await finish(context, sid)
    except TelegramError:
        R.log.exception("تعذر إرسال رسالة الأدوار؛ يعيدها المؤقت")


# ───────────── المؤقت ─────────────
async def tick_session(ctx, sid, now):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
        cur = R.current_entry(db, sid)
        any_entry = db.execute("SELECT 1 FROM entries WHERE session_id=?", (sid,)).fetchone()
    c = cfg(s)
    waited = (now - datetime.fromisoformat(s["phase_at"])).total_seconds() / 60 if s["phase_at"] else 0
    if s["status"] == "open":
        late = (now - datetime.fromisoformat(s["auto_start"] or s["created_at"])).total_seconds() / 60
        if late > (CLOSE_LATE if s["auto_start"] else CLOSE_MANUAL):
            if _close(sid, ""):
                R.schedule_push(sid); R.request_refresh(ctx, sid)
                await clear_ready(ctx, sid)
        elif s["auto_start"]:
            stage = ready_stage(s, now)
            if stage > s["ready_stage"]:
                await ready_message(ctx, sid, stage)
    elif s["status"] == "paused":
        if waited >= c["pause"]:
            await finish(ctx, sid, "cut")
    elif s["phase"] == "idle" and not cur:
        if waited >= (c["close"] if any_entry else max(c["close"], EMPTY_CLOSE)):
            await finish(ctx, sid)
    elif not cur or s["called_entry"] != cur["id"]:
        await call_current(ctx, sid)
    elif s["phase"] == "calling" and waited >= c["present"]:
        with closing(R.db_connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            fresh, now_cur = _session(db, sid), R.current_entry(db, sid)
            if fresh["status"] != "running" or fresh["phase"] != "calling" or not now_cur or now_cur["id"] != cur["id"]:
                return                                   # أجابت أو تغيّر الدور في اللحظة نفسها
            db.execute("UPDATE entries SET misses=misses+1 WHERE id=?", (cur["id"],))
            R.apply_manager_action(db, fresh, "absent" if cur["misses"] else "defer")
            db.execute("UPDATE sessions SET silent=silent+1 WHERE id=?", (sid,)); db.commit()
            quiet = all_silent(db, sid, fresh["silent"] + 1)
            if quiet:
                R.apply_manager_action(db, _session(db, sid), "hold")
        R.schedule_push(sid); R.request_refresh(ctx, sid)
        if not quiet:
            await call_current(ctx, sid)
            return
        try:
            await silence_question(ctx, sid)
        except Exception:                                # لم يصل السؤال: لا تبقى الحصة متوقفة دون علمهن
            with closing(R.db_connect()) as db:
                R.apply_manager_action(db, _session(db, sid), "resume")
            raise
    elif s["phase"] == "reading" and s["nudges"]:
        if waited < ANSWER_WAIT:
            return
        with closing(R.db_connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            fresh, now_cur = _session(db, sid), R.current_entry(db, sid)
            if fresh["status"] != "running" or not fresh["nudges"] or not now_cur or now_cur["id"] != cur["id"]:
                return                                   # وصل الجواب في اللحظة نفسها
            R.apply_manager_action(db, fresh, "done")
        R.schedule_push(sid); R.request_refresh(ctx, sid)
        await call_current(ctx, sid)
    elif s["phase"] == "reading" and waited >= c["nudge"]:
        with closing(R.db_connect()) as db:
            db.execute("UPDATE sessions SET nudges=nudges+1,phase_at=? WHERE id=? AND phase='reading' AND called_entry=?", (R.now_iso(), sid, cur["id"]))
            db.commit()
        await _send(ctx, s, f"\u200f⏰ <b>هل انتهت قراءة {_who(cur)}؟</b>\n\n\u200f👇 يمكن لأي طالبة مسجّلة أن تجيب.\n"
                    f"\u200fإن لم يصل جواب خلال {minutes_ar(ANSWER_WAIT)} ننادي التالية.",
                    [[R.btn("✅ نعم، انتهت", f"roles:fin:{sid}:{cur['user_id']}", "success")],
                     [R.btn("🎙️ لا، ما زالت تقرأ", f"roles:still:{sid}:{cur['user_id']}")], _gone_btn(sid)])


async def tick(ctx, now=None):
    now = now or datetime.now(R.TZ)
    await expire_asks(ctx, now)
    await R._names().expire(ctx, now)
    await R._names().sync(ctx)
    with closing(R.db_connect()) as db:
        ids = [r[0] for r in db.execute("SELECT id FROM sessions WHERE auto=1 AND status IN ('open','running','paused')")]
    for sid in ids:
        try:
            await tick_session(ctx, sid, now)
        except Exception:
            R.log.exception("تعذرت دورة الإدارة الآلية للجلسة %s", sid)


def rebase(db):
    """بعد إعادة تشغيل البوت تبدأ المُهل من جديد، فلا تُحسب مدة التوقف على الطالبات."""
    db.execute("UPDATE sessions SET phase_at=? WHERE auto=1 AND status IN ('running','paused')", (R.now_iso(),))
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
