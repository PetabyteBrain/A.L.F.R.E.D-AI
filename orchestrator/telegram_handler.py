"""Telegram bot (long polling — no public endpoint needed).

Identity = Telegram numeric user ID. Messages from anyone not in the registry are
dropped without a reply; only private chats are served.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ChatType
from telegram.ext import Application, CallbackQueryHandler, ContextTypes, MessageHandler, filters

from . import agent_core, db, sessions
from .config import settings
from .identity import registry, verification

log = logging.getLogger(__name__)

TG_LIMIT = 3500   # Markdown chars per message; leaves room for the HTML tags it turns into
_app: Application | None = None
_bot_username: str | None = None


def bot_username() -> str | None:
    return _bot_username


def _chunks(text: str) -> list[str]:
    out, buf = [], ""
    for para in text.split("\n"):
        while len(para) > TG_LIMIT:
            out.append(para[:TG_LIMIT])
            para = para[TG_LIMIT:]
        if len(buf) + len(para) + 1 > TG_LIMIT:
            out.append(buf)
            buf = para
        else:
            buf = f"{buf}\n{para}" if buf else para
    if buf:
        out.append(buf)
    return out or ["…"]


async def _send_md(send, text: str, **kw):
    """Send Markdown as Telegram HTML; if Telegram rejects the markup, send it as plain text."""
    from telegram.constants import ParseMode
    from telegram.error import BadRequest
    from .tg_format import md_to_html
    try:
        return await send(md_to_html(text), parse_mode=ParseMode.HTML, **kw)
    except BadRequest as e:
        log.warning("Telegram rejected formatted text (%s); sending plain", e)
        return await send(text, **kw)


async def _reply_md(msg, text: str) -> None:
    for part in _chunks(text):
        await _send_md(msg.reply_text, part, disable_web_page_preview=True)


async def _append_note(q, note: str) -> None:
    """Add a line under a message with buttons, keeping its formatting, and remove the buttons."""
    import html
    from telegram.constants import ParseMode
    with contextlib.suppress(Exception):
        await q.edit_message_text(f"{q.message.text_html}\n{html.escape(note)}", parse_mode=ParseMode.HTML,
                                  reply_markup=None)


async def _keep_typing(chat_id: int, stop: asyncio.Event, action: str = ChatAction.TYPING) -> None:
    while not stop.is_set():
        with contextlib.suppress(Exception):
            await _app.bot.send_chat_action(chat_id=chat_id, action=action)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=4.5)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not chat:
        return
    if chat.type != ChatType.PRIVATE:
        # Groups/channels are never served; log once per message and stay silent.
        registry._record_attempt("telegram", f"telegram:{user.id}", False, f"non-private chat {chat.type}")
        return

    person = registry.resolve("telegram", "telegram", str(user.id))
    if person is None:
        # The one exception to silence: an ID with a pending confirmation code (added on the
        # dashboard) sending that code. Everyone else still gets no reply at all.
        status, verified = verification.claim_telegram(str(user.id), msg.text or "")
        if status == "verified":
            first = verified.display_name.split()[0] if verified else ""
            await msg.reply_text(f"Thank you{', ' + first if first else ''}. This Telegram account is now "
                                 f"verified; {settings.assistant_name} at your service.")
        elif status == "wrong":
            await msg.reply_text("That isn't the code shown on the dashboard. Please send the 6-digit code "
                                 "exactly as shown.")
        else:
            log.info("Dropped Telegram message from unregistered id %s (@%s)", user.id, user.username)
        return

    session_id = sessions.telegram_session_for(person.id, str(chat.id))
    voice = msg.voice or msg.audio or msg.video_note
    extra = None
    attachments: list[dict] = []
    if msg.document or msg.photo:                  # a file to keep on the NAS (uploads.py)
        got = await _receive_file(msg, person)
        if got is None:
            return
        text, attachments = got
    elif voice:
        text = await _transcribe(msg, voice, person, session_id)
        if text is None:
            return
        extra = VOICE_NOTE_SYSTEM
    else:
        text = msg.text or msg.caption
        if not text:
            await msg.reply_text("I can read text and listen to voice messages; that one I can't open.")
            return
    db.log_activity("message", f"Telegram {'voice ' if voice else ''}from {person.display_name}: {text[:80]}",
                    person.id, session_id)

    stop = asyncio.Event()
    typing = asyncio.create_task(_keep_typing(chat.id, stop))
    try:
        reply = await agent_core.respond(person, "telegram", session_id, f"{VOICE_PREFIX}{text}" if voice else text,
                                         extra_system=extra, attachments=attachments or None)
    except Exception:
        log.exception("Agent failure for Telegram message")
        reply = "Something broke on my side. It's been logged."
    finally:
        stop.set()
        await typing

    from . import voice_replies
    asked = voice_replies.pop_request(session_id)
    if settings.speech_enabled and (voice or asked or voice_replies.is_on(person.id)):
        if await _reply_with_voice(msg, reply, person, session_id):
            return
    await _reply_md(msg, reply)


async def _receive_file(msg, person) -> tuple[str, list[dict]] | None:
    """Download a document/photo into the upload inbox; returns (text for the model, image blocks)."""
    from datetime import datetime
    from . import nas, uploads
    if not nas.enabled():
        await msg.reply_text("I can't keep files yet: the NAS isn't connected.")
        return None
    if msg.document:
        f, name, size = msg.document, msg.document.file_name or "file", msg.document.file_size or 0
    else:
        f = msg.photo[-1]                          # the largest size Telegram offers
        name, size = f"photo {datetime.now().strftime('%Y-%m-%d %H%M')}.jpg", f.file_size or 0
    if size > uploads.MAX_BYTES:
        await msg.reply_text("That file is too big for me (max 20 MB).")
        return None
    try:
        data = bytes(await (await f.get_file()).download_as_bytearray())
        up = uploads.add(person, name, data)
    except uploads.UploadError as e:
        await msg.reply_text(str(e))
        return None
    except Exception:
        log.exception("Telegram file download failed")
        await msg.reply_text("I couldn't download that file just now. Please try again.")
        return None
    blocks, extracted = uploads.model_attachments(up)
    return uploads.describe(up, (msg.caption or "").strip()) + extracted, blocks


# --- voice notes ---------------------------------------------------------------------------------
# Voice in -> transcribed -> normal reply -> sent back as a voice note too. Replies also go out as
# voice notes when asked for (reply_by_voice) or in voice mode (orchestrator/voice_replies.py).

VOICE_PREFIX = "(voice message) "
VOICE_MAX_SECONDS = 300
VOICE_NOTE_SYSTEM = ("The person sent a Telegram voice message (transcribed above). Your reply is sent back as a "
                     "voice message with the text as caption, so write it to be spoken: natural sentences, no "
                     "Markdown, lists, URLs or emoji, and keep it brief unless they asked for detail.")


async def _transcribe(msg, voice, person, session_id: str) -> str | None:
    from .stt_tts.base import active_name, out_of_credits, speech_module
    speech = speech_module()
    if not settings.speech_enabled:
        await msg.reply_text("Voice messages need speech recognition, which isn't set up. Please type instead.")
        return None
    seconds = getattr(voice, "duration", 0) or 0
    if seconds > VOICE_MAX_SECONDS or (voice.file_size or 0) > 20_000_000:
        await msg.reply_text("That recording is a bit long for me. Please keep voice messages under 5 minutes.")
        return None
    stop = asyncio.Event()
    typing = asyncio.create_task(_keep_typing(msg.chat_id, stop))
    try:
        f = await voice.get_file()
        data = bytes(await f.download_as_bytearray())
        mime = getattr(voice, "mime_type", None) or "audio/ogg"
        text, _lang = await speech.transcribe_file(data, "voice" + (".ogg" if "ogg" in mime else ".bin"), mime)
    except Exception:
        log.exception("Voice transcription failed")
        if out_of_credits():
            await msg.reply_text("I can't listen to voice messages at the moment: this month's speech allowance is "
                                 "used up. Please type instead.")
            return None
        await msg.reply_text("I couldn't listen to that one just now. Could you try again, or type it?")
        return None
    finally:
        stop.set()
        await typing
    from . import usage
    usage.record_stt(seconds, user_id=person.id, session_id=session_id, provider=active_name())
    if not text:
        await msg.reply_text("I couldn't make out any words in that. Could you try again?")
        return None
    return text


async def _reply_with_voice(msg, reply: str, person, session_id: str) -> bool:
    from . import voice_replies
    stop = asyncio.Event()
    rec = asyncio.create_task(_keep_typing(msg.chat_id, stop, ChatAction.RECORD_VOICE))
    try:
        spoken = await voice_replies.spoken_text(reply, user_id=person.id, session_id=session_id)
        audio = await voice_replies.synthesize(spoken, user_id=person.id, session_id=session_id)
    except Exception:
        log.exception("Voice reply synthesis failed")
        return False
    finally:
        stop.set()
        await rec
    if len(reply) <= voice_replies.CAPTION_MAX:
        await _send_md(lambda text, **kw: msg.reply_voice(voice=audio, caption=text, **kw), reply)
    else:
        await msg.reply_voice(voice=audio)
        await _reply_md(msg, reply)
    return True


async def send_to_user(user_id: int, text: str, note: str | None = None, record: bool = True,
                       buttons: list[list[tuple[str, str]]] | None = None, silent: bool | None = None,
                       voice: bool | None = None) -> None:
    """Proactive message to a registered person (tools, n8n callbacks, reminders).
    `buttons`: rows of (label, callback_data) shown under the last message part.
    `silent`: no notification sound; by default only during the person's quiet hours.
    `voice`: also send it as a voice note first; by default only while their voice mode is on."""
    from . import quiet, voice_replies
    if silent is None:
        silent = quiet.is_quiet(user_id)
    if voice is None:
        voice = voice_replies.is_on(user_id)
    if _app is None:
        raise RuntimeError("Telegram bot is not running.")
    tg = registry.telegram_for(user_id)
    if not tg:
        raise ValueError(f"User {user_id} has no verified Telegram ID in the registry.")
    session_id = sessions.telegram_session_for(user_id, tg)
    if voice and settings.speech_enabled:
        try:
            spoken = await voice_replies.spoken_text(text, user_id=user_id, session_id=session_id)
            audio = await voice_replies.synthesize(spoken, user_id=user_id, session_id=session_id)
            await _app.bot.send_voice(chat_id=int(tg), voice=audio, disable_notification=silent)
        except Exception:
            log.exception("Voice note for a proactive message failed; sending text only")
    parts = _chunks(text)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data) for label, data in row]
                                   for row in buttons]) if buttons else None
    for i, part in enumerate(parts):
        await _send_md(lambda text, **kw: _app.bot.send_message(chat_id=int(tg), text=text, **kw), part,
                       disable_web_page_preview=True, disable_notification=silent,
                       reply_markup=markup if i == len(parts) - 1 else None)
    if record:
        sessions.add_turn(session_id, "assistant", text)
    db.log_activity("message", f"Proactive Telegram message{f' ({note})' if note else ''}", user_id, session_id)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline buttons: reminders (rem:done|snooze:<id>) and task follow-ups (task:done|notyet:<id>)."""
    from . import reminders, tasks
    q = update.callback_query
    if not q or not q.from_user:
        return
    person = registry.resolve("telegram", "telegram", str(q.from_user.id))
    if person is None:
        return  # silent, like messages
    kind, _, rest = (q.data or "").partition(":")
    action, _, rid = rest.partition(":")
    if kind == "mtg":
        await _meeting_button(q, person, action, rid)
        return
    if kind == "apv" and action in ("yes", "no") and rid.isdigit():
        from . import approvals
        try:
            a = await approvals.decide(int(rid), person, action == "yes")
            note = {"approved": "✓ Approved", "rejected": "✕ Rejected", "failed": "Approved, but it failed"}[a["status"]]
            if a["status"] == "failed" and a.get("result"):
                note += f": {a['result']}"
        except approvals.ApprovalError as e:
            note = str(e)
        await q.answer(note[:190])
        await _append_note(q, note)
        return
    if kind == "brq" and action in ("yes", "no") and rid.isdigit():
        from . import boards
        try:
            r = await boards.decide_request(person, int(rid), action == "yes")
            note = f"✓ Accepted: {r.get('item_key') or ''}".strip() if r["status"] == "accepted" else "✕ Declined"
        except boards.BoardError as e:
            note = str(e)
        await q.answer(note[:190])
        await _append_note(q, note)
        return
    if kind == "scr" and action == "block" and rid.isdigit():
        from . import screening
        note = screening.block_from_button(int(rid), person)
        await q.answer(note)
        if person.can("screening.relay"):
            await _append_note(q, note)
        return
    if kind == "task" and rid.isdigit() and action in ("done", "notyet"):
        try:
            if action == "done":
                tasks.complete(int(rid), person)
                note = "✓ Done, thank you"
            else:
                t = tasks.not_yet(int(rid), person)
                note = f"Noted. I'll ask again {t['follow_up_local']}" if t["follow_up_local"] else "Noted"
        except tasks.TaskError as e:
            await q.answer(str(e))
            return
        await q.answer(note)
        await _append_note(q, note)
        return
    if kind != "rem" or not rid.isdigit() or action not in ("done", "snooze"):
        await q.answer()
        return
    try:
        row = reminders.acknowledge(int(rid), person, snooze_minutes=10 if action == "snooze" else 0)
    except reminders.ReminderError as e:
        await q.answer(str(e), show_alert=False)
        return
    note = "✓ Done" if action == "done" else f"⏳ Snoozed until {row['due_local'][-5:]}"
    await q.answer(note)
    await _append_note(q, note)
    db.log_activity("task", f"{person.display_name}: reminder #{rid} {action}", user_id=person.id)


async def _meeting_button(q, person, invite_id: str, op: str) -> None:
    """Meeting invite buttons: mtg:<invite>:t<n> (tick/untick), mtg:<invite>:send, mtg:<invite>:none."""
    from . import meetings
    if not invite_id.isdigit():
        await q.answer()
        return
    try:
        if op.startswith("t") and op[1:].isdigit():
            res = meetings.toggle(int(invite_id), person, int(op[1:]))
            await q.answer("Ticked" if int(op[1:]) in res["invite"]["accepted"] else "Unticked")
            markup = InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data) for label, data in row]
                                           for row in meetings._buttons(res["meeting"], res["invite"])])
            with contextlib.suppress(Exception):
                await q.edit_message_reply_markup(reply_markup=markup)
            return
        inv = db.query_one("SELECT meeting_id, accepted_json FROM meeting_invites WHERE id = ? AND user_id = ?",
                           (int(invite_id), person.id))
        if not inv:
            raise meetings.MeetingError("This invitation isn't yours.")
        if op == "send" and inv["accepted_json"] in ("[]", ""):
            await q.answer("Tick the times that work first, or tap None work.")
            return
        await meetings.answer(inv["meeting_id"], person, None, none_work=(op == "none"))
    except meetings.MeetingError as e:
        await q.answer(str(e))
        return
    note = "Thanks, I'll let you know once it's settled." if op == "send" else "Noted: none of these work."
    await q.answer(note)
    await _append_note(q, note)


async def start() -> None:
    global _app, _bot_username
    if not settings.telegram_enabled:
        log.warning("TELEGRAM_BOT_TOKEN not set — Telegram channel disabled.")
        db.set_health("telegram", False, "not configured")
        return
    _app = Application.builder().token(settings.telegram_bot_token).concurrent_updates(True).build()
    _app.add_handler(CallbackQueryHandler(on_button))
    _app.add_handler(MessageHandler(filters.ALL, on_message))
    await _app.initialize()
    await _app.start()
    await _app.updater.start_polling(allowed_updates=["message", "callback_query"])
    me = await _app.bot.get_me()
    _bot_username = me.username
    db.set_health("telegram", True, f"polling as @{me.username}")
    log.info("Telegram bot @%s polling", me.username)


async def stop() -> None:
    global _app
    if _app is None:
        return
    with contextlib.suppress(Exception):
        await _app.updater.stop()
        await _app.stop()
        await _app.shutdown()
    _app = None


async def health() -> tuple[bool, str]:
    if _app is None:
        return False, "not running" if settings.telegram_enabled else "not configured"
    try:
        me = await _app.bot.get_me()
        return True, f"polling as @{me.username}"
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]
