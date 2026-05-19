import asyncio
import io
import os
import re
import tempfile
from datetime import datetime

from dotenv import load_dotenv  
from telethon import TelegramClient, events  
from telethon.tl.types import User  
import webdav3.client as wc  

load_dotenv()

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
PHONE = os.environ["TG_PHONE"]

WEBDAV_URL = os.environ["WEBDAV_URL"]
WEBDAV_LOGIN = os.environ["WEBDAV_LOGIN"]
WEBDAV_PASSWORD = os.environ["WEBDAV_PASSWORD"]
VAULT_PATH = os.environ["VAULT_PATH"].rstrip("/")
TASKS_FOLDER = os.environ.get("TASKS_FOLDER", "Задачи")

COMMAND_RE = re.compile(r"^!задача(\s+.*)?$", re.IGNORECASE | re.DOTALL)
TASKS_RE = re.compile(r"^!задачи(\s+#\S+)?$", re.IGNORECASE)
DONE_RE = re.compile(r"^!готово(\s+\d+)?$", re.IGNORECASE)
MOVE_RE = re.compile(r"^!перенести$", re.IGNORECASE)
TAG_RE = re.compile(r"(#\S+)")
TASK_TEXT_RE = re.compile(r"\*\*Задача:\*\* (.+)", re.MULTILINE)
TASK_TAG_RE = re.compile(r"\*\*Тэг:\*\* (#\S+)", re.MULTILINE)
TASK_WHO_RE = re.compile(r"\*\*Кто поставил:\*\* (.+)", re.MULTILINE)
TASK_DONE_RE = re.compile(r"\*\*Выполнено\*\*")

client = TelegramClient("userbot_session", API_ID, API_HASH)


def get_webdav_client() -> wc.Client:
    return wc.Client({
        "webdav_hostname": WEBDAV_URL,
        "webdav_login": WEBDAV_LOGIN,
        "webdav_password": WEBDAV_PASSWORD,
    })


def extract_tag(text: str) -> tuple[str, str]:
    """Вернуть (тег или '', текст без тега)."""
    match = TAG_RE.search(text)
    if match:
        tag = match.group(1)
        clean = text[:match.start()] + text[match.end():]
        return tag, clean.strip()
    return "", text.strip()


def daily_filename(now: datetime) -> str:
    return now.strftime("%d.%m.%Y") + ".md"


def format_task_block(task_text: str, tag: str, who: str, now: datetime, comment: str = "") -> str:
    time_str = now.strftime("%H:%M:%S")
    date_str = now.strftime("%d.%m.%Y")
    tag_line = f"\n**Тэг:** {tag}" if tag else ""
    comment_line = f"\n**Комментарий:** {comment}" if comment else ""
    return f"""## {time_str} {date_str}

**Задача:** {task_text}
**Кто поставил:** {who}{tag_line}{comment_line}
"""


def daily_header(now: datetime) -> str:
    return f"# Задачи на {now.strftime('%d.%m.%Y')}\n\n"


async def get_sender_name(event) -> str:
    """Имя отправителя задачи (либо из реплая, либо собеседник в ЛС)."""
    # Если команда — реплай на чьё-то сообщение в группе
    if event.is_reply:
        replied = await event.get_reply_message()
        if replied and replied.sender:
            sender = replied.sender
            return _user_display_name(sender)

    # ЛС: собеседник (не мы сами)
    if not event.is_group:
        chat = await event.get_chat()
        if isinstance(chat, User):
            return _user_display_name(chat)

    # Группа без реплая — сам вызвавший
    me = await client.get_me()
    return _user_display_name(me)


def _user_display_name(user) -> str:
    if isinstance(user, User):
        parts = [user.first_name or "", user.last_name or ""]
        name = " ".join(p for p in parts if p).strip()
        return name or user.username or str(user.id)
    if hasattr(user, "title"):
        return user.title
    return str(user.id)


def _append_task_sync(task_block: str, now: datetime) -> None:
    dav = get_webdav_client()
    remote_dir = f"{VAULT_PATH}/{TASKS_FOLDER}"

    if not dav.check(remote_dir):
        dav.mkdir(remote_dir)

    filename = daily_filename(now)
    remote_path = f"{remote_dir}/{filename}"

    if dav.check(remote_path):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".md") as tmp:
            tmp_path = tmp.name
        try:
            dav.download_sync(remote_path=remote_path, local_path=tmp_path)
            with open(tmp_path, "r", encoding="utf-8") as f:
                existing = f.read()
            updated = existing.rstrip("\n") + "\n\n---\n\n" + task_block
        finally:
            os.unlink(tmp_path)
    else:
        updated = daily_header(now) + task_block

    dav.upload_to(io.BytesIO(updated.encode("utf-8")), remote_path)


async def append_task_to_daily(task_block: str, now: datetime) -> None:
    await asyncio.to_thread(_append_task_sync, task_block, now)


def _read_daily_sync(now: datetime) -> str:
    dav = get_webdav_client()
    remote_path = f"{VAULT_PATH}/{TASKS_FOLDER}/{daily_filename(now)}"
    if not dav.check(remote_path):
        return ""
    with tempfile.NamedTemporaryFile(delete=False, suffix=".md") as tmp:
        tmp_path = tmp.name
    try:
        dav.download_sync(remote_path=remote_path, local_path=tmp_path)
        with open(tmp_path, "r", encoding="utf-8") as f:
            return f.read()
    finally:
        os.unlink(tmp_path)


def _write_daily_sync(content: str, now: datetime) -> None:
    dav = get_webdav_client()
    remote_path = f"{VAULT_PATH}/{TASKS_FOLDER}/{daily_filename(now)}"
    dav.upload_to(io.BytesIO(content.encode("utf-8")), remote_path)


def parse_tasks(content: str, tag_filter: str = "") -> list[dict]:
    blocks = re.split(r"\n---\n", content)
    tasks = []
    for idx, block in enumerate(blocks):
        m_text = TASK_TEXT_RE.search(block)
        if not m_text:
            continue
        m_tag = TASK_TAG_RE.search(block)
        m_who = TASK_WHO_RE.search(block)
        done = bool(TASK_DONE_RE.search(block))
        tag = m_tag.group(1) if m_tag else ""
        if tag_filter and tag.lower() != tag_filter.lower():
            continue
        tasks.append({
            "text": m_text.group(1).strip(),
            "tag": tag,
            "who": m_who.group(1).strip() if m_who else "",
            "done": done,
            "block_idx": idx,
        })
    return tasks


def mark_block_done(content: str, block_idx: int) -> str:
    blocks = re.split(r"\n---\n", content)
    blocks[block_idx] = blocks[block_idx].rstrip("\n") + "\n**Выполнено**\n"
    return "\n---\n".join(blocks)


@client.on(events.NewMessage(outgoing=True))
async def handle_task(event):
    if not event.raw_text:
        return
    match = COMMAND_RE.match(event.raw_text)
    if not match:
        return

    raw_args = (match.group(1) or "").strip()
    tag, inline_text = extract_tag(raw_args)

    comment = ""
    if event.is_reply:
        replied = await event.get_reply_message()
        task_text = replied.raw_text.strip() if (replied and replied.raw_text) else ""
        comment = inline_text  # текст после команды становится комментарием
    else:
        task_text = inline_text

    if not task_text:
        await event.edit("⚠️ Укажи текст задачи или ответь на сообщение.")
        return

    now = datetime.now()
    who = await get_sender_name(event)
    task_block = format_task_block(task_text, tag, who, now, comment)

    try:
        await append_task_to_daily(task_block, now)
        await event.edit("Принято")
    except Exception as e:
        await event.respond(f"❌ Ошибка при сохранении: {e}")


@client.on(events.NewMessage(outgoing=True, pattern=TASKS_RE))
async def handle_tasks_list(event):
    now = datetime.now()
    raw = event.raw_text.strip()
    tag_match = re.search(r"#\S+", raw)
    tag_filter = tag_match.group(0) if tag_match else ""

    content = await asyncio.to_thread(_read_daily_sync, now)
    if not content:
        await event.edit(f"Задач на сегодня нет.")
        return

    tasks = parse_tasks(content, tag_filter)
    if not tasks:
        label = f" с тегом {tag_filter}" if tag_filter else ""
        await event.edit(f"Задач{label} на сегодня нет.")
        return

    lines = [f"📋 Задачи на {now.strftime('%d.%m.%Y')}" + (f" {tag_filter}" if tag_filter else "") + ":"]
    for i, t in enumerate(tasks, 1):
        status = "✅" if t["done"] else "⬜"
        tag_str = f" {t['tag']}" if t["tag"] else ""
        who_str = f" — {t['who']}" if t["who"] else ""
        lines.append(f"{status} {i}. {t['text']}{tag_str}{who_str}")

    await event.edit("\n".join(lines))


@client.on(events.NewMessage(outgoing=True, pattern=DONE_RE))
async def handle_done(event):
    num_match = DONE_RE.match(event.raw_text).group(1)
    now = datetime.now()

    if num_match:
        # !готово 3 — по номеру из любого чата
        num = int(num_match.strip())
        content = await asyncio.to_thread(_read_daily_sync, now)
        if not content:
            await event.edit("❌ Файл задач на сегодня не найден.")
            return
        tasks = parse_tasks(content)
        if num < 1 or num > len(tasks):
            await event.edit(f"❌ Задачи №{num} нет. Всего задач: {len(tasks)}.")
            return
        task = tasks[num - 1]
        if task["done"]:
            await event.edit(f"Задача №{num} уже выполнена.")
            return
        updated = mark_block_done(content, task["block_idx"])
        await asyncio.to_thread(_write_daily_sync, updated, now)
        await event.edit(f"✅ Задача №{num} выполнена: {task['text'][:50]}")
    else:
        # !готово — реплай на "Принято"
        if not event.is_reply:
            await event.edit("⚠️ Ответь на 'Принято' или укажи номер: !готово 3")
            return
        replied = await event.get_reply_message()
        if not replied or replied.raw_text != "Принято":
            await event.edit("⚠️ Можно отмечать только сообщения 'Принято'.")
            return
        msg_time = replied.date.astimezone().strftime("%H:%M")
        content = await asyncio.to_thread(_read_daily_sync, now)
        if not content:
            await event.edit("❌ Файл задач на сегодня не найден.")
            return
        tasks = parse_tasks(content)
        task = next((t for t in tasks if msg_time in content.split("\n---\n")[t["block_idx"]] and not t["done"]), None)
        if not task:
            await event.edit("❌ Задача не найдена или уже выполнена.")
            return
        updated = mark_block_done(content, task["block_idx"])
        await asyncio.to_thread(_write_daily_sync, updated, now)
        await event.edit("✅ Выполнено")


@client.on(events.NewMessage(outgoing=True, pattern=MOVE_RE))
async def handle_move(event):
    from datetime import timedelta
    now = datetime.now()
    tomorrow = now + timedelta(days=1)

    content = await asyncio.to_thread(_read_daily_sync, now)
    if not content:
        await event.edit("Задач на сегодня нет.")
        return

    tasks = parse_tasks(content)
    pending = [t for t in tasks if not t["done"]]
    if not pending:
        await event.edit("Все задачи выполнены, переносить нечего.")
        return

    # Добавить каждую в завтрашний файл
    for t in pending:
        block = format_task_block(t["text"], t["tag"], t["who"], tomorrow)
        await asyncio.to_thread(_append_task_sync, block, tomorrow)

    # Пометить все как перенесённые в одном проходе по блокам
    pending_indices = {t["block_idx"] for t in pending}
    blocks = re.split(r"\n---\n", content)
    for idx in pending_indices:
        blocks[idx] = blocks[idx].rstrip("\n") + "\n**Перенесено**\n"
    updated = "\n---\n".join(blocks)

    await asyncio.to_thread(_write_daily_sync, updated, now)
    await event.edit(f"Перенесено задач на {tomorrow.strftime('%d.%m.%Y')}: {len(pending)}")


async def main():
    await client.start(phone=PHONE)
    me = await client.get_me()
    print(f"Запущен как: {me.first_name} (@{me.username})")
    print("Слушаю команды !задача ...")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
