# -*- coding: utf-8 -*-
"""
Кросспостер Telegram-канал -> VK-группа (-> MAX, опционально).

Запускается в GitHub Actions. Секреты (env):
  CROSSPOST_TG_TOKEN  - токен бота-читателя канала
  CROSSPOST_CHANNEL_ID- @username канала
  VK_TOKEN            - ключ доступа сообщества VK
  VK_GROUP_ID         - числовой ID группы VK (без 'club' и минуса)
  MAX_TOKEN, MAX_CHAT_ID - опционально; без них MAX-часть молча пропускается

Особенность VK (актуально на конец 2026): ключ сообщества не может загружать
фото на стену (photos.getWallUploadServer -> ошибка 27, проблема
VKCOM/vk-api-schema#242). Поэтому: если загрузка фото не удалась - пост
публикуется текстом с припиской про Telegram. Когда VK починит метод,
фото начнут прикладываться автоматически без правок кода.
"""

import json
import os
import subprocess
import sys
import time

import requests

TG_API = "https://api.telegram.org"
VK_API = "https://api.vk.com/method"
VK_API_VERSION = "5.199"

TG_TOKEN = os.environ.get("CROSSPOST_TG_TOKEN", "").strip()
TG_CHANNEL = os.environ.get("CROSSPOST_CHANNEL_ID", "").strip()
VK_TOKEN = os.environ.get("VK_TOKEN", "").strip()
VK_GROUP_ID = os.environ.get("VK_GROUP_ID", "").strip()
MAX_TOKEN = os.environ.get("MAX_TOKEN", "").strip()
MAX_CHAT_ID = os.environ.get("MAX_CHAT_ID", "").strip()

STATE_FILE = "state.json"

# Приписка, добавляемая в VK-пост, когда фото выложить не удалось.
def photo_note(msg_id):
    channel = TG_CHANNEL.lstrip("@")
    return f"\n\n📷 Фото — в Telegram-канале: https://t.me/{channel}/{msg_id}"


class VKError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"VK error {code}: {msg}")
        self.code = code
        self.msg = msg


def tg_call(method, **params):
    r = requests.get(
        f"{TG_API}/bot{TG_TOKEN}/{method}",
        params=params,
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data}")
    return data["result"]



def vk_call(method, **params):
    r = requests.post(
        f"{VK_API}/{method}",
        params={"access_token": VK_TOKEN, "v": VK_API_VERSION, **params},
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        err = data["error"]
        raise VKError(err.get("error_code", -1), err.get("error_msg", ""))
    return data.get("response")


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


def commit_state(message):
    subprocess.run(["git", "add", STATE_FILE], check=True)
    subprocess.run(["git", "commit", "-m", message], check=True)
    subprocess.run(["git", "push"], check=True)


def fetch_channel_posts():
    """Собирает channel_post из свежих апдейтов бота, подтверждая их offset'ом."""
    posts = []
    offset = None
    for _ in range(20):
        params = {"timeout": 0, "allowed_updates": json.dumps(["channel_post"])}
        if offset:
            params["offset"] = offset
        batch = tg_call("getUpdates", **params)
        if not batch:
            break
        for u in batch:
            cp = u.get("channel_post")
            if cp:
                posts.append(cp)
        offset = max(u["update_id"] for u in batch) + 1
    return posts


def download_photo(file_id, path):
    info = tg_call("getFile", file_id=file_id)
    file_path = info.get("file_path")
    if not file_path:
        raise RuntimeError(f"getFile не вернул file_path для {file_id}")
    url = f"{TG_API}/file/bot{TG_TOKEN}/{file_path}"
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    with open(path, "wb") as f:
        f.write(r.content)
    return path


def upload_photo_to_vk(path, group_id):
    """Загружает фото на стену VK, возвращает 'photo{owner}_{id}'."""
    up = vk_call("photos.getWallUploadServer", group_id=group_id)
    upload_url = up["upload_url"]
    with open(path, "rb") as f:
        r = requests.post(upload_url, files={"photo": f}, timeout=60)
    r.raise_for_status()
    up_data = r.json()
    if "error" in up_data:
        raise RuntimeError(f"Загрузка фото на сервер VK: {up_data['error']}")
    saved = vk_call(
        "photos.saveWallPhoto",
        group_id=group_id,
        server=str(up_data["server"]),
        photo=up_data["photo"],
        hash=up_data["hash"],
    )
    item = saved[0]
    return "photo{}_{}".format(item["owner_id"], item["id"])


def post_to_vk(text, attachments):
    last_err = None
    for attempt in (1, 2):
        try:
            vk_call(
                "wall.post",
                owner_id=-int(VK_GROUP_ID),
                from_group=1,
                message=text,
                attachments=",".join(attachments),
            )
            print("VK: опубликовано" + (" (с фото)" if attachments else " (текст)"))
            return True
        except (VKError, requests.RequestException) as e:
            last_err = e
            print(f"VK: попытка {attempt} не прошла: {e}")
            if attempt == 1:
                time.sleep(3)
    print(f"⚠ Пост не опубликован в VK: {last_err}")
    return False


def publish_in_vk(caption, photo_paths, msg_id=None):
    """Пытается опубликовать пост с фото; при отказе загрузки фото - текстом."""
    group_id = int(VK_GROUP_ID)
    attachments = []
    if photo_paths:
        try:
            for p in photo_paths:
                try:
                    attachments.append(upload_photo_to_vk(p, group_id))
                except VKError as e:
                    if e.code == 27:
                        # Метод закрыт для ключа сообщества - фото не выложить вовсе.
                        print(
                            "VK: загрузка фото недоступна для ключа сообщества "
                            f"(ошибка 27). Публикую текстом. {e}"
                        )
                        attachments = []
                        break
                    raise
        except (VKError, RuntimeError, requests.RequestException) as e:
            print(f"VK: фото не загрузились ({e}), публикую текстом")
            attachments = []

    text = (caption or "").strip()
     note = photo_note(msg_id) if msg_id else "\n\n📷 Фото смотрите в нашем Telegram-канале"
    if not attachments:
        text = (text + note).strip() if text else note.strip()
    if not text:
        text = "📷 Новая запись из Telegram-канала"
    return post_to_vk(text, attachments)


def shorten(s, n=80):
    return s if len(s) <= n else s[: n - 1] + "…"


def process_post(cp):
    msg_id = cp["message_id"]
    text = cp.get("text") or cp.get("caption") or ""
    photos = sorted(cp.get("photo", []), key=lambda p: p.get("file_size") or 0)

    photo_paths = []
    for i, ph in enumerate(photos):
        try:
            photo_paths.append(
                download_photo(ph["file_id"], f"/tmp/photo_{msg_id}_{i}.jpg")
            )
        except Exception as e:
            print(f"Фото {ph.get('file_id', '?')} не скачалось: {e}")

    print(f"Публикую: {shorten(text.replace(chr(10), ' '))} (фото: {len(photo_paths)})")

    ok = publish_in_vk(text, photo_paths, msg_id)

    # MAX публикуем только если заданы оба секрета; без них молча пропускаем.
    if MAX_TOKEN and MAX_CHAT_ID:
        try:
            r = requests.post(
                "https://platform-api.max.ru/messages",
                params={"access_token": MAX_TOKEN, "chat_id": MAX_CHAT_ID},
                json={"text": text},
                timeout=30,
            )
            r.raise_for_status()
            print("MAX: опубликовано")
        except Exception as e:
            print(f"⚠ MAX: не опубликовано: {e}")

    return ok


def main():
    if not TG_TOKEN or not TG_CHANNEL:
        print("Нет CROSSPOST_TG_TOKEN или CROSSPOST_CHANNEL_ID")
        sys.exit(1)
    if not VK_TOKEN or not VK_GROUP_ID:
        print("Нет VK_TOKEN или VK_GROUP_ID")
        sys.exit(1)

    state = load_state()
    if state is None:
        state = {}

    initialized = bool(state.get("initialized"))
    # Понимаем и новый формат (last_post_id), и старый (offset).
    last_post_id = int(state.get("last_post_id") or state.get("offset") or 0)

    posts = fetch_channel_posts()

    if not initialized:
        if posts:
            last_post_id = max(p["message_id"] for p in posts)
        state = {"initialized": True, "last_post_id": last_post_id}
        save_state(state)
        commit_state("crossposter: первичная настройка (пропуск старой истории)")
        print(
            f"Первый запуск: запомнил позицию {last_post_id}, "
            "старые посты пропущены."
        )
        return

    fresh = [p for p in posts if p["message_id"] > last_post_id]
    fresh.sort(key=lambda p: p["message_id"])

    published = 0
    for cp in fresh:
        if process_post(cp):
            published += 1

    if fresh:
        state = {
            "initialized": True,
            "last_post_id": max(p["message_id"] for p in fresh),
        }
        save_state(state)
        commit_state("crossposter: обновление state.json")

    print(f"Обработано постов: {len(fresh)}, опубликовано: {published}.")



if __name__ == "__main__":
    main()
