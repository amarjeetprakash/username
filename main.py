from __future__ import annotations

import asyncio
import logging
import os
import signal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.bot import build_application
from src.config import Settings
from src.db import AssignmentStore
from src.fragment_adapter import UsernameLifecycleAdapter
from src.service import AssignmentService
from src.telethon_client import TelethonService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def run_bot() -> None:
    settings = Settings.from_env()
    store = AssignmentStore(settings.db_path)
    telethon = TelethonService(settings)
    adapter = UsernameLifecycleAdapter(
        settings, webhook_url=os.getenv("FRAGMENT_WEBHOOK_URL", "")
    )

    bot_username_holder = {"username": ""}

    async def notify_via_bot(user_id: int, text: str, button_url: str | None = None) -> bool:
        markup = (
            InlineKeyboardMarkup([[InlineKeyboardButton("Open on Fragment", url=button_url)]])
            if button_url
            else None
        )
        try:
            await app.bot.send_message(chat_id=user_id, text=text, reply_markup=markup)
            return True
        except Exception as exc:
            logger.debug("Bot notification failed for %s: %s", user_id, exc)
            return False

    service = AssignmentService(
        settings=settings,
        store=store,
        telethon=telethon,
        adapter=adapter,
        bot_username_getter=lambda: bot_username_holder["username"],
        notify_telegram_user=notify_via_bot,
    )

    app = build_application(settings, service)

    await telethon.start()
    await app.initialize()
    me = await app.bot.get_me()
    bot_username_holder["username"] = me.username or ""
    logger.info("Bot API connected as @%s", bot_username_holder["username"])

    service.scheduler.start()
    restored = await service.scheduler.restore_active_jobs()
    logger.info("Restored %d active expiry timer(s).", restored)

    await app.start()
    assert app.updater is not None
    await app.updater.start_polling(drop_pending_updates=True)
    logger.info("Bot is running. Press Ctrl+C to stop.")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows event loops do not support add_signal_handler for SIGTERM/SIGINT
            pass

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("Shutting down...")
        service.scheduler.shutdown()
        if app.updater.running:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await telethon.stop()
        store.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        pass
