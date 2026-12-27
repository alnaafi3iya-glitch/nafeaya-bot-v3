"""الإدارة الآلية للأدوار: ينادي البوت الطالبات بالترتيب دون ضغط من المعلمة.

تُفعَّل لكل حصة من اللوحة (صفحة تشغيل الأدوار). البوت لا يسمع التلاوة، فيعتمد على زرين: «أنا حاضرة» و«أنهيت دوري».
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

DEFAULTS = {"present": 2, "nudge": 10, "close": 10, "pause": 15}      # بالدقائق
EMPTY_CLOSE = 30            # حصة بدأت ولم تسجّل فيها أي طالبة: تُغلق بعد هذه المدة
MAX_NUDGES = 3              # تذكيرات بلا جواب قبل إنهاء الجلسة
LATE_START = 60             # بوت عاد بعد الموعد بأكثر من هذا: لا ينادي أحدًا متأخرًا
TICK = 5.0
STUDENT_ACTIONS = {"here", "fin", "still", "gone", "back", "leave"}
END_NOTE = {"teacher": "أنهت المعلمة الحصة.", "cut": "توقفت الحصة ولم تُستأنف، فأُغلقت اللائحة.",
            "silent": "لم يصل جواب على تذكيرات البوت، فأُغلقت اللائحة."}


# ───────────── الإعداد ─────────────
def config_for(course):
    """مُدد الإدارة الآلية إن فُعّلت لهذه الحصة في اللوحة، وإلا None. تُقرأ من آخر إعدادات جُلبت."""
    m = (R._settings_cache["data"] or {}).get("manage")
    if not isinstance(m, dict) or R._norm_course(course) not in [R._norm_course(c) for c in m.get("courses") or []]:
        return None
    out = {}
    for k, d in DEFAULTS.items():
        try:
            out[k] = max(1, min(120, int(m.get(k, d))))
        except (TypeError, ValueError):
            out[k] = d
    return out


def mark(db, sid, course, start=None, times=""):
    """يجعل جلسة جديدة آلية إن كانت حصتها كذلك. حصة تُرسل إلى عدة مجموعات يدير البوت أولاها، كي لا ينادي طالبتين معًا."""
    cfg = config_for(course)
    if not cfg:
        return False
    stamp = start.isoformat() if start else None
    if start and db.execute("SELECT 1 FROM sessions WHERE auto=1 AND course=? AND auto_start=? AND id<>?", (course, stamp, sid)).fetchone():
        return False
    db.execute("UPDATE sessions SET auto=1,auto_start=?,auto_cfg=? WHERE id=?",
               (stamp, json.dumps({**cfg, "times": times}, ensure_ascii=False), sid))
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
    if not s or not s["auto"] or not R.panel_enabled():
        return False
    if time.monotonic() - _teachers["at"] > 300 or not _teachers["map"]:
        try:
            _teachers["map"] = await asyncio.to_thread(_fetch_teachers)
        except Exception as exc:
            R.log.warning("تعذر جلب معرّفات المعلمات: %s", exc)
        _teachers["at"] = time.monotonic()
    names = [R._norm_course(p.split(" — ")[0]) for p in (s["teacher"] or "").split("👑")]
    return any(n and _teachers["map"].get(n) == user_id for n in names)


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
                  "\u200f1️⃣ اضغطي الزر الأخضر «أخذ دور» مرة واحدة.",
                  "\u200f2️⃣ انتظري حتى نناديك باسمك.",
                  "\u200f3️⃣ اضغطي «أنا حاضرة»، ثم اقرئي.",
                  "\u200f4️⃣ بعد القراءة اضغطي «أنهيت دوري»."]
    lines += ["", f"\u200f📋 <b>المسجّلات ({len(rows)}):</b>" if rows else "\u200f📋 لم تسجّل أي طالبة بعد."]
    lines += [f"\u200f{i}. {html.escape(e['display_name'])}" + (" 🔔" if e["status"] == "current" else "") for i, e in enumerate(rows, 1)]
    state = {"open": ("تبدأ الأدوار مع بداية الحصة." + (f"\n{c['times']}" if c.get("times") else "")) if s["auto_start"]
             else "تبدأ الأدوار حين تبدؤها المعلمة.",
             "running": "الأدوار جارية.", "paused": "توقفت الحصة قليلًا، انتظرن.", "finished": "انتهت الحصة، بارك الله فيكنّ."}
    if s["registration_closed"] and s["status"] in ("open", "running"):
        lines += ["", "\u200f🔒 أُغلق التسجيل."]
    lines += ["", f"\u200f⏰ {state.get(s['status'], 'الجلسة في المراجعة.')}"]
    return "\n".join(lines)


def student_keyboard(s):
    if s["status"] not in ("open", "running", "paused"):
        return None
    rows = [] if s["registration_closed"] else [[R.btn("✋ أخذ دور", f"roles:join:{s['id']}", "success")]]
    return InlineKeyboardMarkup(rows + [[R.btn("❌ إلغاء دوري", f"roles:leave:{s['id']}", "danger")]])


def manager_text(db, s):
    cur = R.current_entry(db, s["id"])
    state = {"open": "التسجيل مفتوح" + ("، وتبدأ الأدوار وحدها في موعد الحصة" if s["auto_start"] else "، اضغطي «ابدئي الآن» عند بدء الحصة"),
             "running": "الأدوار جارية", "paused": "متوقفة مؤقتًا", "finished": "انتهت"}.get(s["status"], s["status"])
    return "\n".join([*R.SCHOOL_HEADER, "\u200f👩‍🏫 <b>خاص بالمعلمة</b>", R.FLORAL_DIVIDER,
                      f"\u200f🤖 البوت ينادي الطالبات في <b>{html.escape(s['course'])}</b>، فلا يلزمك ضغط شيء.",
                      "\u200fاستعملي هذه الأزرار عند الحاجة فقط.", "",
                      f"\u200f🔔 الحالة: <b>{state}</b>",
                      f"\u200f🎙️ الدور الحالي: <b>{html.escape(cur['display_name']) if cur else '—'}</b>"])


def manager_keyboard(s, undo=None):
    sid = s["id"]
    stop = [R.btn("⏹ إنهاء الحصة الآن", f"roles:stopask:{sid}", "danger")]
    if s["status"] == "open":
        return InlineKeyboardMarkup([[R.btn("▶️ ابدئي الآن", f"roles:start:{sid}", "primary")], stop])
    if s["status"] == "paused":
        return InlineKeyboardMarkup([[R.btn("▶️ متابعة الحصة", f"roles:resume:{sid}", "success")], stop])
    if s["status"] != "running":
        return None
    rows = [[R.btn("✅ اكتمل الدور", f"roles:done:{sid}", "success"), R.btn("⏭ غائبة", f"roles:absent:{sid}")]]
    if undo:
        rows.append([R.btn(f"↩️ تراجع: {undo['display_name'][:24]} ({R.UNDO_AR[undo['status']]})", f"roles:undo:{sid}:{undo['user_id']}")])
    return InlineKeyboardMarkup(rows + [[R.btn("📶 توقف مؤقت (مشكلة في النت)", f"roles:hold:{sid}", "primary")], stop])


def confirm_stop_keyboard(sid):
    return InlineKeyboardMarkup([[R.btn("⏹ نعم، أنهي الحصة وانشري التقرير", f"roles:stop:{sid}", "danger")],
                                 [R.btn("↩️ لا، رجوع", f"roles:stopno:{sid}")]])


def _who(e, mention=True):
    name = html.escape(e["display_name"])
    return f'<a href="tg://user?id={int(e["user_id"])}">{name}</a>' if mention and int(e["user_id"]) > 0 else name


def _gone_btn(sid):
    return [R.btn("📶 المعلمة غير متصلة", f"roles:gone:{sid}")]


# ───────────── الرسائل المتغيرة ─────────────
def _session(db, sid):
    return db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()


async def _send(ctx, s, text, rows=None):
    """يرسل رسالة الدور الجديدة ويحفظها، ويزيل أزرار سابقتها كي لا يبقى في المجموعة إلا زر واحد صالح."""
    old = s["call_message_id"]
    msg = await ctx.bot.send_message(s["chat_id"], text, parse_mode=ParseMode.HTML,
                                     reply_markup=InlineKeyboardMarkup(rows) if rows else None, **R.session_scope(s))
    with closing(R.db_connect()) as db:
        db.execute("UPDATE sessions SET call_message_id=? WHERE id=?", (msg.message_id if rows else None, s["id"])); db.commit()
    if old:
        await _strip(ctx, s["chat_id"], old)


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
    c = cfg(s)
    try:
        if not cur:
            text = (f"\u200f🌸 انتهت لائحة الأدوار.\n\u200fمن تأخرت وتريد القراءة فلتضغط «أخذ دور» خلال {minutes_ar(c['close'])}." if any_entry else
                    "\u200f🌸 بدأت الحصة، ولم تسجّل أي طالبة بعد.\n\u200f👇 من تريد القراءة فلتضغط الزر الأخضر.")
            await _send(ctx, s, text, None if s["registration_closed"] else [[R.btn("✋ أخذ دور", f"roles:join:{sid}", "success")]])
        else:
            following = next((e for e in rows if e["id"] != cur["id"]), None)
            await R.send_sticker_event(ctx, s, "next")
            if manual:
                await _send(ctx, s, _reading_text(cur, following), _reading_rows(sid, cur))
            else:
                second = "\n\u200f(النداء الثاني والأخير)" if cur["misses"] else ""
                await _send(ctx, s, f"\u200f🔔 <b>حان دورك يا {_who(cur)}</b>{second}\n\n\u200f👇 اضغطي الزر الأخضر الآن.\n"
                            f"\u200fننتظرك {minutes_ar(c['present'])}." + _next_line(following),
                            [[R.btn("✅ أنا حاضرة", f"roles:here:{sid}:{cur['user_id']}", "success")], _gone_btn(sid)])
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
    return f"\u200f🎙️ <b>تقرأ الآن: {_who(cur, False)}</b>\n\n\u200f👇 {how}" + _next_line(following)


def _reading_rows(sid, cur):
    label = "🏁 انتهت قراءتها" if int(cur["user_id"]) < 0 else "🏁 أنهيت دوري"
    return [[R.btn(label, f"roles:fin:{sid}:{cur['user_id']}", "primary")], _gone_btn(sid)]


async def pause_notice(ctx, sid):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if s["status"] == "paused":
        await _send(ctx, s, f"\u200f📶 <b>توقفت الحصة قليلًا.</b>\n\u200fانتظرن من فضلكنّ، فأدواركنّ محفوظة.\n\n"
                    f"\u200fإن لم تعد المعلمة خلال {minutes_ar(cfg(s)['pause'])} تنتهي الحصة.\n\u200f👇 حين تعود اضغطن هذا الزر.",
                    [[R.btn("▶️ عادت المعلمة", f"roles:back:{sid}", "success")]])


async def after_finish(ctx, sid):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
        db.execute("UPDATE sessions SET call_message_id=NULL WHERE id=?", (sid,)); db.commit()
    if s["call_message_id"]:
        await _strip(ctx, s["chat_id"], s["call_message_id"])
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
        if action == "leave":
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
                raise R._Early("الحصة متوقفة بالفعل، انتظري عودة المعلمة.")
            if not known:
                raise R._Early("هذا الزر للمسجّلات في الأدوار.")
            db.execute("INSERT OR IGNORE INTO auto_votes(session_id,user_id) VALUES(?,?)", (sid, uid))
            votes = db.execute("SELECT COUNT(*) FROM auto_votes WHERE session_id=?", (sid,)).fetchone()[0]
            size = db.execute("SELECT COUNT(*) FROM entries WHERE session_id=? AND user_id>0 AND status IN ('waiting','current','done')", (sid,)).fetchone()[0]
            if manager or votes >= min(2, size):
                R.apply_manager_action(db, s, "hold")
                then, answer = "pause", "توقفت الحصة مؤقتًا، ودورك محفوظ."
            else:
                answer = "وصلت ملاحظتك. إن ضغطت طالبة أخرى الزر نفسه توقفت الحصة مؤقتًا."
        elif action == "back":
            if s["status"] != "paused":
                raise R._Early("الحصة مستمرة.")
            if not known:
                raise R._Early("هذا الزر للمسجّلات في الأدوار.")
            R.apply_manager_action(db, s, "resume")
            then, answer = "call", "تستمر الحصة الآن."
        else:                                            # here | fin | still: تخص صاحبة الدور
            if s["status"] == "paused":
                raise R._Early("الحصة متوقفة مؤقتًا، انتظري عودة المعلمة.")
            if not cur or str(cur["user_id"]) != arg or cur["id"] != s["called_entry"]:
                place = place_of(db, sid, uid)
                raise R._Early(f"هذا الزر لدور مضى. ترتيبك الآن: {place}، وسنناديك باسمك." if place else "هذا الزر لدور مضى.")
            helper = known and (int(cur["user_id"]) < 0 or s["nudges"] > 0)      # بعد التذكير يكفي أن تجيب إحدى المسجّلات
            if uid != cur["user_id"] and not (manager or (action != "here" and helper)):
                place = place_of(db, sid, uid)
                raise R._Early(f"هذا الزر لـ«{cur['display_name'][:40]}» الآن. " + (f"ترتيبك: {place}، وسنناديك باسمك." if place else
                               "لأخذ دور اضغطي الزر الأخضر «أخذ دور» في رسالة التسجيل."))
            if action == "fin":
                R.apply_manager_action(db, s, "done")
                then, answer = "call", "بارك الله فيكِ، سُجّل دورك." if uid == cur["user_id"] else "تم."
            else:
                if action == "here" and s["phase"] == "reading":
                    raise R._Early("سُجّل حضورك. اقرئي، ثم اضغطي «أنهيت دوري».")
                db.execute("UPDATE sessions SET phase='reading',phase_at=?,nudges=0 WHERE id=?", (R.now_iso(), sid))
                then, answer = "read", "تفضلي بالقراءة. بعدها اضغطي الزر الأزرق «أنهيت دوري»." if action == "here" else "حسنًا، ننتظر."
        db.commit()
        following = next((e for e in active_rows(db, sid) if not cur or e["id"] != cur["id"]), None)
    await R.safe_answer(q, answer, alert)
    R.schedule_push(sid)
    R.request_refresh(context, sid)
    if then == "read":
        await R.edit_message_safe(context.bot, chat_id=s["chat_id"], message_id=q.message.message_id, text=_reading_text(cur, following),
                                  parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(_reading_rows(sid, cur)))
    elif then == "call":
        await call_current(context, sid)
    elif then == "pause":
        await pause_notice(context, sid)


# ───────────── المؤقت ─────────────
async def tick_session(ctx, sid, now):
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
        cur = R.current_entry(db, sid)
        any_entry = db.execute("SELECT 1 FROM entries WHERE session_id=?", (sid,)).fetchone()
    c = cfg(s)
    waited = (now - datetime.fromisoformat(s["phase_at"])).total_seconds() / 60 if s["phase_at"] else 0
    if s["status"] == "open":
        if not s["auto_start"]:
            return
        late = (now - datetime.fromisoformat(s["auto_start"])).total_seconds() / 60
        if late > LATE_START:
            if _close(sid, ""):
                R.schedule_push(sid); R.request_refresh(ctx, sid)
        elif late >= 0:
            with closing(R.db_connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                fresh = _session(db, sid)
                if fresh["status"] != "open":
                    return
                R.apply_manager_action(db, fresh, "start")
            R.schedule_push(sid); R.request_refresh(ctx, sid)
            await call_current(ctx, sid)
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
        R.schedule_push(sid); R.request_refresh(ctx, sid)
        await call_current(ctx, sid)
    elif s["phase"] == "reading" and waited >= c["nudge"]:
        if s["nudges"] >= MAX_NUDGES:
            await finish(ctx, sid, "silent")
            return
        with closing(R.db_connect()) as db:
            db.execute("UPDATE sessions SET nudges=nudges+1,phase_at=? WHERE id=? AND phase='reading' AND called_entry=?", (R.now_iso(), sid, cur["id"]))
            db.commit()
        await _send(ctx, s, f"\u200f⏰ <b>هل انتهت قراءة {_who(cur)}؟</b>\n\n\u200f👇 يمكن لأي طالبة مسجّلة أن تجيب.",
                    [[R.btn("✅ نعم، انتهت", f"roles:fin:{sid}:{cur['user_id']}", "success")],
                     [R.btn("🎙️ لا، ما زالت تقرأ", f"roles:still:{sid}:{cur['user_id']}")], _gone_btn(sid)])


async def tick(ctx, now=None):
    now = now or datetime.now(R.TZ)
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
