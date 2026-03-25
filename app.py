from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Form, Response, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
import uvicorn
import os
import asyncio
from typing import Optional

from database import db
from bot_manager import bot_manager
import telebot.types as tg_types


@asynccontextmanager
async def lifespan(application: FastAPI):
    # Startup
    if db.get_config().get("is_running", False):
        bot_manager.start_bot()
    yield
    # Shutdown
    bot_manager.stop_bot()


app = FastAPI(lifespan=lifespan)

os.makedirs("templates", exist_ok=True)
templates = Jinja2Templates(directory="templates")


# ─────────────────────────────────────────────────────────────
# MAIN DASHBOARD
# ─────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, search: Optional[str] = None):
    config = db.get_config()
    stats = db.get_all_stats()

    if search:
        users, groups = db.search_items(search)
    else:
        users = db.get_all_users()
        groups = db.get_all_groups()

    context = {
        "request": request,
        "config": config,
        "stats": stats,
        "users": users,
        "groups": groups,
        "search_query": search,
        "logs": db.get_recent_logs(30),
        "extra_info": db.get_extra_group_info(),
        "warnings_board": db.get_warnings_leaderboard(),
    }
    return templates.TemplateResponse(request=request, name="dashboard.html", context=context)


# ─────────────────────────────────────────────────────────────
# API: LIVE STATS (JSON for JS polling)
# ─────────────────────────────────────────────────────────────

@app.get("/api/stats")
async def api_stats():
    stats = db.get_all_stats()
    config = db.get_config()
    stats["is_running"] = config.get("is_running", False)
    stats["bot_alive"] = bot_manager.bot is not None
    return JSONResponse(content=stats)


@app.get("/api/logs")
async def api_logs(limit: int = 30):
    return JSONResponse(content=db.get_recent_logs(limit))


# ─────────────────────────────────────────────────────────────
# API: DATABASE DOWNLOAD
# ─────────────────────────────────────────────────────────────

@app.get("/api/download_db")
async def download_db():
    db_path = os.path.join("database", "manager.db")
    if not os.path.exists(db_path):
        return Response(content="Database file not found", status_code=404)
    with open(db_path, "rb") as f:
        content = f.read()
    return Response(
        content=content,
        media_type="application/x-sqlite3",
        headers={"Content-Disposition": "attachment; filename=manager.db"}
    )


# ─────────────────────────────────────────────────────────────
# API: BOT TOGGLE
# ─────────────────────────────────────────────────────────────

@app.post("/api/toggle")
async def toggle_bot(request: Request):
    config = db.get_config()
    current_status = config.get("is_running", False)
    new_status = not current_status
    db.update_config("is_running", new_status)

    if new_status:
        bot_manager.start_bot()
        db.log_event("🚀 Bot launched via dashboard")
    else:
        bot_manager.stop_bot()
        db.log_event("🛑 Bot stopped via dashboard")

    return RedirectResponse(url="/", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: SETTINGS
# ─────────────────────────────────────────────────────────────

@app.post("/api/settings")
async def update_settings(
    request: Request,
    bot_token: str = Form(""),
    owner_username: str = Form("")
):
    owner_username = owner_username.strip().replace("@", "")
    token = bot_token.strip()

    if token:
        db.update_config("bot_token", token)
    if owner_username:
        db.update_config("owner_username", owner_username)

    db.log_event(f"⚙️ Config updated: owner={owner_username}")

    config = db.get_config()
    if config.get("is_running", False):
        bot_manager.restart_bot()

    return RedirectResponse(url="/?success=SettingsSaved", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: BROADCAST
# ─────────────────────────────────────────────────────────────

@app.post("/api/broadcast")
async def broadcast(
    message: str = Form(""),
    target: str = Form("users")
):
    if not bot_manager.bot:
        return RedirectResponse(url="/?error=BotNotRunning", status_code=303)

    try:
        if target == "users":
            targets = list(db.get_all_users().keys())
        else:
            targets = list(db.get_all_groups().keys())

        count: int = 0
        for tid in targets:
            try:
                bot_manager.bot.send_message(
                    int(tid),
                    f"📢 <b>ADMIN BROADCAST</b>\n\n{message}",
                    parse_mode="HTML"
                )
                count = count + 1
                await asyncio.sleep(0.05)
            except Exception:
                pass

        db.log_event(f"📢 Broadcast sent to {count} {target}")
        return RedirectResponse(url=f"/?success=BroadcastSentTo{count}", status_code=303)
    except Exception as e:
        err_msg = str(e).replace(" ", "_")
        return RedirectResponse(url=f"/?error=BroadcastFailed:{err_msg}", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: GROUP SCANNER
# ─────────────────────────────────────────────────────────────

@app.post("/api/scan_group")
async def scan_group(group_id: str = Form("")):
    if not bot_manager.bot:
        return RedirectResponse(url="/?error=BotNotRunning", status_code=303)

    try:
        chat_id = int(group_id.strip())
        chat = bot_manager.bot.get_chat(chat_id)
        member_count = bot_manager.bot.get_chat_member_count(chat_id)
        bot_member = bot_manager.bot.get_chat_member(chat_id, bot_manager.bot.get_me().id)

        # Update our database with the real name and member count
        db.ensure_group(chat_id, name=getattr(chat, 'title', 'Unknown'))
        db.update_group_setting(chat_id, 'member_count', member_count)

        info = (f"Title: {chat.title} | Type: {chat.type} | "
                f"Members: {member_count} | Bot Status: {bot_member.status}")
        db.log_event(f"🔍 Scanned group: {chat.title} ({chat_id}) — {member_count} members")
        return RedirectResponse(url=f"/?success=ScanComplete:_{info}", status_code=303)
    except Exception as e:
        err_msg = str(e).replace(" ", "_")
        return RedirectResponse(url=f"/?error=ScanFailed:{err_msg}", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: INTELLIGENCE SYNC
# ─────────────────────────────────────────────────────────────

@app.post("/api/sync_data")
async def sync_data(background_tasks: BackgroundTasks):
    if not bot_manager.bot:
        return RedirectResponse(url="/?error=BotNotRunning", status_code=303)

    background_tasks.add_task(perform_sync)
    return RedirectResponse(url="/?success=SyncStartedInBackground", status_code=303)


async def perform_sync():
    try:
        groups = list(db.get_all_groups().keys())
        users = list(db.get_all_users().keys())

        for gid in groups:
            try:
                chat = bot_manager.bot.get_chat(int(gid))
                member_count = bot_manager.bot.get_chat_member_count(int(gid))
                db.ensure_group(gid, name=getattr(chat, 'title', None))
                db.update_group_setting(gid, 'member_count', member_count)
                db.log_event(f"✅ Synced: {getattr(chat, 'title', gid)}")
            except Exception as e:
                db.log_event(f"⚠️ Sync failed ({gid}): {str(e)[:60]}")
            await asyncio.sleep(0.5)

        db.log_event(f"🧠 Intelligence sync complete — {len(groups)} groups, {len(users)} users")
    except Exception as e:
        import logging
        logging.error(f"Background Sync Error: {e}")


# ─────────────────────────────────────────────────────────────
# API: MANUAL ADD
# ─────────────────────────────────────────────────────────────

@app.post("/api/manual_add")
async def manual_add(
    type: str = Form(""),
    id: str = Form(""),
    name: str = Form("")
):
    try:
        int(id.strip())  # validate numeric
    except ValueError:
        return RedirectResponse(url="/?error=InvalidIDFormat", status_code=303)

    try:
        if type == "user":
            db.ensure_user(id.strip(), name=name or "Unknown")
            db.log_event(f"➕ Manually added user {id} ({name})")
        elif type == "group":
            db.ensure_group(id.strip(), name=name or "Unknown Group")
            db.log_event(f"➕ Manually added group {id} ({name})")
        else:
            return RedirectResponse(url="/?error=InvalidType", status_code=303)
        return RedirectResponse(url="/?success=AddedManually", status_code=303)
    except Exception as e:
        err_msg = str(e).replace(" ", "_")
        return RedirectResponse(url=f"/?error=AddFailed:{err_msg}", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: DELETE ENTRY
# ─────────────────────────────────────────────────────────────

@app.post("/api/delete_entry")
async def delete_entry(
    type: str = Form(""),
    id: str = Form("")
):
    try:
        if type == "user":
            db.delete_user(id)
            db.log_event(f"🗑️ Deleted user {id}")
        elif type == "group":
            db.delete_group(id)
            db.log_event(f"🗑️ Deleted group {id}")
        return RedirectResponse(url="/?success=DeletedSuccessfully", status_code=303)
    except Exception as e:
        err_msg = str(e).replace(" ", "_")
        return RedirectResponse(url=f"/?error=DeleteFailed:{err_msg}", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: RESET WARNINGS
# ─────────────────────────────────────────────────────────────

@app.post("/api/reset_warnings")
async def reset_warnings(user_id: str = Form("")):
    try:
        db.reset_warnings(user_id.strip())
        db.log_event(f"🔄 Warnings reset for user {user_id}")
        return RedirectResponse(url="/?success=WarningsReset", status_code=303)
    except Exception as e:
        err_msg = str(e).replace(" ", "_")
        return RedirectResponse(url=f"/?error=ResetFailed:{err_msg}", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: CLEAR LOGS
# ─────────────────────────────────────────────────────────────

@app.post("/api/clear_logs")
async def clear_logs():
    db.clear_logs()
    db.log_event("🧹 Logs cleared by admin")
    return RedirectResponse(url="/?success=LogsCleared", status_code=303)


# ─────────────────────────────────────────────────────────────
# API: REMOTE ACTION
# ─────────────────────────────────────────────────────────────

@app.post("/api/remote_action")
async def remote_action(
    request: Request,
    group_id: str = Form(""),
    user_id: str = Form(""),
    action: str = Form("")
):
    if not bot_manager.bot:
        return RedirectResponse(url="/?error=BotNotRunning", status_code=303)

    try:
        chat_id = int(group_id.strip())
        target_id = int(user_id.strip())

        if action == "ban":
            bot_manager.bot.ban_chat_member(chat_id, target_id)
            message = "UserBanned"
            db.log_event(f"🔨 Remote ban: user {target_id} in group {chat_id}")
        elif action == "kick":
            bot_manager.bot.ban_chat_member(chat_id, target_id)
            bot_manager.bot.unban_chat_member(chat_id, target_id)
            message = "UserKicked"
            db.log_event(f"👢 Remote kick: user {target_id} in group {chat_id}")
        elif action == "promote":
            bot_manager.bot.promote_chat_member(
                chat_id, target_id,
                can_change_info=True, can_post_messages=True, can_edit_messages=True,
                can_delete_messages=True, can_invite_users=True, can_restrict_members=True,
                can_pin_messages=True, can_promote_members=False
            )
            message = "UserPromoted"
            db.log_event(f"⏫ Remote promote: user {target_id} in group {chat_id}")
        elif action == "mute":
            bot_manager.bot.restrict_chat_member(
                chat_id, target_id,
                permissions=tg_types.ChatPermissions(can_send_messages=False)
            )
            message = "UserMuted"
            db.log_event(f"🔇 Remote mute: user {target_id} in group {chat_id}")
        elif action == "unmute":
            bot_manager.bot.restrict_chat_member(
                chat_id, target_id,
                permissions=tg_types.ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                )
            )
            message = "UserUnmuted"
            db.log_event(f"🔊 Remote unmute: user {target_id} in group {chat_id}")
        else:
            return RedirectResponse(url="/?error=InvalidAction", status_code=303)

        return RedirectResponse(url=f"/?success={message}", status_code=303)
    except Exception as e:
        err_msg = str(e).replace(" ", "_")
        return RedirectResponse(url=f"/?error=RemoteActionFailed:{err_msg}", status_code=303)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
