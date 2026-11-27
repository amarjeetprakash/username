from __future__ import annotations

import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession


async def main() -> None:
    load_dotenv()
    api_id_raw = os.getenv("API_ID", "").strip()
    api_hash = os.getenv("API_HASH", "").strip()
    owner_phone = os.getenv("OWNER_PHONE", "").strip()
    session_path = Path(os.getenv("SESSION_PATH", "data/owner_session").strip())

    if not api_id_raw.isdigit() or not api_hash:
        raise SystemExit("Please set API_ID and API_HASH in your .env file first.")

    session_path.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(session_path), int(api_id_raw), api_hash)

    await client.start(phone=owner_phone or None)
    me = await client.get_me()
    print(f"\nSigned in as: {getattr(me, 'first_name', '')} (@{getattr(me, 'username', None)}) [ID: {me.id}]")
    print(f"Saved session file to: {session_path}.session")

    # Also export a StringSession if the user prefers storing it in .env
    string_session = StringSession.save(client.session)
    print("\nOptional TELETHON_SESSION value for .env:")
    print(string_session)
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
