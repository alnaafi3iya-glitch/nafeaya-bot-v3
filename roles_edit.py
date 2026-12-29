"""تعديل التقرير بعد نشره: للمعلمة والمسؤولة وحدهما، من زر تحت التقرير نفسه.

يُنشر التقرير دون انتظار أحد، وكل تعديل يُطبَّق فورًا على الرسالة نفسها وعلى اللوحة.
"""
import html
from contextlib import closing
from datetime import datetime, timedelta

from telegram import ForceReply, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError

import roles_module as R

EDIT_HOURS = 24
MAX_NAMES = 90                       # حد أزرار الرسالة الواحدة في تيليغرام 100
STATES = (("done", "✅ قرأت"), ("partial", "🔄 لم تكمل"), ("excused", "♻️ معتذرة"), ("absent", "❌ غائبة"))
ACTIONS = {"ed", "edp", "eds", "edd", "eda", "edx"}
ASK = "اكتبي اسم الطالبة ردًّا على هذه الرسالة."


def open_button(sid):
    return InlineKeyboardMarkup([[R.btn("✏️ تعديل (للمعلمة)", f"roles:ed:{sid}")]])


def names_keyboard(db, sid):
    rows = db.execute("SELECT * FROM entries WHERE session_id=? ORDER BY registered_at,id LIMIT ?", (sid, MAX_NAMES)).fetchall()
    return InlineKeyboardMarkup([*[[R.btn(f"{R._mark_kind(e)} {R._hand(e)}{e['display_name'][:40]}", f"roles:edp:{sid}:{e['id']}")] for e in rows],
                                 [R.btn("➕ إضافة طالبة", f"roles:eda:{sid}")], [R.btn("✔️ انتهيت من التعديل", f"roles:edx:{sid}", "success")]])


def states_keyboard(sid, e):
    b = [R.btn(label, f"roles:eds:{sid}:{e['id']}-{key}") for key, label in STATES]
    rows = [[R.btn(f"👤 {e['display_name'][:50]}", f"roles:edp:{sid}:{e['id']}")], b[:2], b[2:]]
    if int(e["user_id"]) < 0:
        rows.append([R.btn("🗑 حذف الاسم", f"roles:edd:{sid}:{e['id']}", "danger")])
    return InlineKeyboardMarkup([*rows, [R.btn("↩️ رجوع إلى الأسماء", f"roles:ed:{sid}")]])


async def allowed(bot, s, uid):
    """معلمة الحصة، أو المسؤولة: من قائمة الإدارة أو من مشرفات المجموعة."""
    with closing(R.db_connect()) as db:
        if R.is_topic_staff(db, s["chat_id"], s["thread_id"], uid):
            return True
    return await R._auto().is_lesson_teacher(s["id"], uid) or await R.is_chat_admin(bot, s["chat_id"], uid)


def expired(s, now=None):
    return not s["ended_at"] or (now or datetime.now(R.TZ)) - datetime.fromisoformat(s["ended_at"]) > timedelta(hours=EDIT_HOURS)


def _session(db, sid):
    return db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()


async def show(ctx, sid, keyboard, message_id=None):
    with closing(R.db_connect()) as db:
        s, text = _session(db, sid), R.report_text(db, sid)
    await R.edit_message_safe(ctx.bot, chat_id=s["chat_id"], message_id=message_id or s["report_message_id"], text=text,
                              parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def action(update, context, act, sid, arg):
    q = update.callback_query
    uid = q.from_user.id
    with closing(R.db_connect()) as db:
        s = _session(db, sid)
    if not s or q.message.chat.id != s["chat_id"] or s["status"] != "finished":
        raise R._Early("هذا الزر لم يعد يعمل.")
    if not await allowed(context.bot, s, uid):
        raise R._Early("هذا الزر للمعلمة والمسؤولة فقط.")
    if expired(s):
        raise R._Early(f"انتهت مدة التعديل ({EDIT_HOURS} ساعة).")
    changed, answer = False, None
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        if act in ("edp", "eds", "edd"):
            eid, _, state = arg.partition("-")
            e = db.execute("SELECT * FROM entries WHERE id=? AND session_id=?", (eid, sid)).fetchone()
            if not e:
                raise R._Early("لم يعد هذا الاسم في التقرير.")
        if act == "eds":
            if state not in dict(STATES):
                raise R._Early("زر غير صالح.")
            db.execute("UPDATE entries SET status=?,late=0,partial=0 WHERE id=?", (state, e["id"])); changed = True
            answer = f"{e['display_name'][:60]}: {dict(STATES)[state]}"
        elif act == "edd":
            if int(e["user_id"]) >= 0:
                raise R._Early("لا يُحذف إلا من أضيفت بالاسم.")
            db.execute("DELETE FROM entries WHERE id=?", (e["id"],)); changed = True
            answer = "حُذف الاسم."
        keyboard = states_keyboard(sid, e) if act == "edp" else open_button(sid) if act == "edx" else names_keyboard(db, sid)
        db.commit()
    await R.safe_answer(q, answer)
    if act == "eda":
        await ask_name(context, s, q.from_user)
        return
    if changed:
        R.schedule_push(sid)
        R.request_refresh(context, sid)
    await show(context, sid, keyboard, q.message.message_id)


async def ask_name(ctx, s, user, note=""):
    msg = await ctx.bot.send_message(
        s["chat_id"], f'\u200f👑 <a href="tg://user?id={int(user.id)}">{html.escape(user.full_name or "معلمتنا الفاضلة")}</a>\n\n\u200f✍️ {note}<b>{ASK}</b>',
        parse_mode=ParseMode.HTML, reply_markup=ForceReply(selective=True, input_field_placeholder="اسم الطالبة"), **R.session_scope(s))
    with closing(R.db_connect()) as db:
        old = _session(db, s["id"])["add_ask_id"]
        db.execute("UPDATE sessions SET add_ask_id=? WHERE id=?", (msg.message_id, s["id"])); db.commit()
    if old:
        await R._auto()._delete(ctx, s["chat_id"], old)


async def on_reply(update, context):
    """جواب المعلمة باسم الطالبة. غيره من الردود لا يعنينا."""
    m, user = update.effective_message, update.effective_user
    to = getattr(m, "reply_to_message", None)
    if not to or not user or not getattr(m, "text", None):
        return
    chat = update.effective_chat.id
    with closing(R.db_connect()) as db:
        s = db.execute("SELECT * FROM sessions WHERE chat_id=? AND add_ask_id=?", (chat, to.message_id)).fetchone()
    if not s or expired(s) or not await allowed(context.bot, s, user.id):
        return
    name, note = " ".join(m.text.split()), ""
    with closing(R.db_connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        if not 2 <= len(name) <= 60:
            note = "لم يُقبل الاسم: من حرفين إلى 60 حرفًا.\n"
        elif name in {" ".join(r["display_name"].split()) for r in db.execute("SELECT display_name FROM entries WHERE session_id=?", (s["id"],))}:
            note = f"«{html.escape(name)}» في التقرير، فعدّلي حالتها من الأسماء. ولإضافة غيرها:\n"
        else:
            new = db.execute("""INSERT INTO entries(session_id,user_id,display_name,username,queue_type,position,status,registered_at)
                          VALUES(?,(SELECT MIN(0,COALESCE(MIN(user_id),0))-1 FROM entries WHERE session_id=?),?,NULL,'main',
                                 (SELECT COALESCE(MAX(position),0)+1 FROM entries WHERE session_id=?),'done',?)""",
                       (s["id"], s["id"], name, s["id"], R.now_iso())).lastrowid
            db.execute("UPDATE sessions SET add_ask_id=NULL WHERE id=?", (s["id"],))
            # تُسأل عن حالتها فورًا: قد تكون قرأت أو اعتذرت أو لم تكمل. وإلى أن تختار تُعدّ ممن قرأن
            keyboard = states_keyboard(s["id"], db.execute("SELECT * FROM entries WHERE id=?", (new,)).fetchone())
        db.commit()
    await R._auto()._delete(context, chat, m.message_id)
    if note:
        await ask_name(context, s, user, note)
        return
    await R._auto()._delete(context, chat, to.message_id)
    R.schedule_push(s["id"])
    R.request_refresh(context, s["id"])
    await show(context, s["id"], keyboard)


async def expire(ctx, now):
    """بعد انتهاء المدة يُزال الزر والسؤال المعلّق، ويبقى التقرير."""
    with closing(R.db_connect()) as db:
        rows = [s for s in db.execute("SELECT * FROM sessions WHERE report_message_id IS NOT NULL AND status='finished'") if expired(s, now)]
        db.executemany("UPDATE sessions SET report_message_id=NULL,add_ask_id=NULL WHERE id=?", [(s["id"],) for s in rows]); db.commit()
    for s in rows:
        try:
            await ctx.bot.edit_message_reply_markup(chat_id=s["chat_id"], message_id=s["report_message_id"], reply_markup=None)
        except TelegramError:
            pass
        if s["add_ask_id"]:
            await R._auto()._delete(ctx, s["chat_id"], s["add_ask_id"])
