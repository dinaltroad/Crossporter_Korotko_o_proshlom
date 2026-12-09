#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Кросспостер: Telegram-канал -> VK (стена группы) и MAX.

Как работает:
- каждые 5 минут GitHub Actions запускает этот скрипт;
- он спрашивает Telegram (getUpdates): есть ли новые посты канала;
- новые посты (включая альбомы) публикует в MAX и VK;
- позиция чтения хранится в state.json и коммитится в репозиторий.

Первый запуск: если state.json ещё нет, скрипт ТОЛЬКО запоминает текущую
позицию (старую историю канала не трогает) и завершается.

Доп. режим: python crossposter.py chats
   -> показать чаты/каналы, куда добавлен бот MAX (чтобы узнать chat_id).
"""

import os
import json
import sys
import subprocess
import requests

# ------------------- Конфиг (из секретов репозитория) -------------------

TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHANNEL = os.environ.get("TG_CHANNEL_ID", "")   # @username канала или -100...
VK_TOKEN = os.environ.get("VK_TOKEN", "")
VK_GROUP_ID = os.environ.get("VK_GROUP_ID", "")    # числовой ID группы, без минуса
MAX_TOKEN = os.environ.get("MAX_TOKEN", "")
MAX_CHAT_ID = os.environ.get("MAX_CHAT_ID", "")    # chat_id канала/чата в MAX

TG_API = f"https://api.telegram.org/bot{TG_TOKEN}"
MAX_API = "https://platform-api2.max.ru"
VK_API = "https://api.vk.com/method"
VK_V = "5.199"

STATE_FILE = "state.json"

# ------------------- Telegram -------------------

def tg(method: str, **params):
    r = requests.post(f"{TG_API}/{method}", json=params, timeout=40)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data}")
    return data["result"]

def get_new_posts(offset: int) -> list:
    """Возвращает channel_post-апдейты, начиная с offset."""
    return tg("getUpdates",
              offset=offset,
              timeout=10,
              allowed_updates=["channel_post"])

def is_our_channel(update: dict) -> bool:
    post = update.get("channel_post") or {}
    chat = post.get("chat") or {}
    if not chat:
        return False
    if TG_CHANNEL.startswith("@"):
        return (chat.get("username") or "") == TG_CHANNEL.lstrip("@")
    return str(chat.get("id")) == str(TG_CHANNEL)

def download_photo(file_id: str) -> bytes:
    info = tg("getFile", file_id=file_id)
    url = f"{TG_API}/file/bot{TG_TOKEN}/{info['file_path']}"
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return r.content

# ------------------- VK -------------------

def vk_call(method: str, **params):
    params.update({"access_token": VK_TOKEN, "v": VK_V})
    r = requests.post(f"{VK_API}/{method}", data=params, timeout=60)
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"VK {method}: {data['error']}")
    return data["response"]

def vk_upload_photo(photo_bytes: bytes) -> str:
    """Загружает фото на стену группы, возвращает строку attachment."""
    up = vk_call("photos.getWallUploadServer", group_id=VK_GROUP_ID)
    r = requests.post(up["upload_url"],
                      files={"photo": ("photo.jpg", photo_bytes, "image/jpeg")},
                      timeout=60)
    meta = r.json()
    saved = vk_call("photos.saveWallPhoto",
                    group_id=VK_GROUP_ID,
                    photo=meta["photo"], server=meta["server"], hash=meta["hash"])
    p = saved[0]
    return f"photo{p['owner_id']}_{p['id']}"

def vk_post(text: str, photos: list) -> None:
    attachments = []
    for b in photos:
        try:
            attachments.append(vk_upload_photo(b))
        except Exception as e:
            print(f"VK: фото не загрузилось — {e}")
    if attachments:
        try:
            vk_call("wall.post", owner_id=f"-{VK_GROUP_ID}", from_group=1,
                    message=text, attachments=",".join(attachments))
            return
        except Exception as e:
            print(f"VK: пост с фото не прошёл, пробую текстом — {e}")
    vk_call("wall.post", owner_id=f"-{VK_GROUP_ID}", from_group=1, message=text)
    print("VK: опубликовано.")

# ------------------- MAX -------------------

def max_send(text: str, photo_bytes_list: list) -> None:
    headers = {"Authorization": MAX_TOKEN, "Content-Type": "application/json"}

    def upload_image(b: bytes) -> str:
        r = requests.post(f"{MAX_API}/uploads", params={"type": "image"},
                          headers=headers, timeout=40)
        if not r.ok:  # на случай, если метод в этой версии принимает GET
            r = requests.get(f"{MAX_API}/uploads", params={"type": "image"},
                             headers=headers, timeout=40)
        r.raise_for_status()
        upload_url = r.json()["url"]
        r2 = requests.post(upload_url,
                           files={"data": ("photo.jpg", b, "image/jpeg")},
                           timeout=60)
        r2.raise_for_status()
        data = r2.json()
        token = data.get("token")
        if not token and data.get("photos"):
            token = next(iter(data["photos"].values()))["token"]
        if not token:
            raise RuntimeError(f"MAX upload: нет токена в ответе {data}")
        return token

    attachments = []
    for b in photo_bytes_list:
        try:
            attachments.append({"type": "image",
                                "payload": {"token": upload_image(b)}})
        except Exception as e:
            print(f"MAX: фото не загрузилось — {e}")

    def post_message(payload: dict) -> None:
        r = requests.post(f"{MAX_API}/messages", params={"chat_id": MAX_CHAT_ID},
                          headers=headers, json=payload, timeout=40)
        if not r.ok:
            raise RuntimeError(f"MAX messages: {r.status_code} {r.text[:300]}")

    try:
        post_message({"text": text, "attachments": attachments} if attachments
                     else {"text": text})
        print("MAX: опубликовано.")
        return
    except Exception as e:
        print(f"MAX: пост с фото не прошёл, пробую текстом — {e}")

    post_message({"text": text})

def max_list_chats():
    """Помощник: печатает чаты, куда добавлен бот MAX (для получения chat_id)."""
    r = requests.post(f"{MAX_API}/subscriptions",
                      headers={"Authorization": MAX_TOKEN}, timeout=40)
    print(r.status_code, r.text[:2000])

# ------------------- Состояние -------------------

def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"last_update_id": 0}

def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)

def git_commit(message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        print("(локальный запуск — коммит пропущен)")
        return
    try:
        subprocess.run(["git", "add", STATE_FILE], check=True)
        subprocess.run(["git", "commit", "-m", message], check=False)
        subprocess.run(["git", "push"], check=True)
    except Exception as e:
        print(f"⚠ git не сработал: {e}")

# ------------------- Основная логика -------------------

def group_albums(updates: list) -> list:
    """Альбом (несколько фото с одним media_group_id) склеивает в один пост."""
    posts = []
    albums = {}
    for upd in updates:
        post = upd["channel_post"]
        mgid = post.get("media_group_id")
        photos = [p.get("file_id") for p in post.get("photo", [])]
        if mgid and photos:
            entry = albums.setdefault(mgid, {"photos": [], "text": "",
                                             "update_ids": []})
            entry["photos"].extend(photos)
            entry["update_ids"].append(upd["update_id"])
            if post.get("caption"):
                entry["text"] = post["caption"]
            elif post.get("text"):
                entry["text"] = post["text"]
            continue
        posts.append({
            "text": post.get("text") or post.get("caption") or "",
            "photos": photos,
            "update_id": upd["update_id"],
        })
    for mgid, entry in albums.items():
        posts.append({
            "text": entry["text"],
            "photos": entry["photos"],
            "update_id": max(entry["update_ids"]),
        })
    posts.sort(key=lambda p: p["update_id"])
    return posts

def process_post(post: dict) -> None:
    text = post["text"].strip()
    photos = []
    for fid in post["photos"]:
        try:
            photos.append(download_photo(fid))
        except Exception as e:
            print(f"Фото {fid} не скачалось: {e}")
    if not text and not photos:
        return
    if not text:
        return  # чисто-фотографический пост без подписи не публикуем
    print(f"Публикую: {text[:80]!r} (фото: {len(photos)})")
    max_send(text, photos)
    vk_post(text, photos)

def run():
    state = load_state()
    offset = state["last_update_id"]

    if not offset:  # первый запуск — только запоминаем позицию
        updates = get_new_updates_any()
        last = max((u["update_id"] for u in updates), default=0)
        save_state({"last_update_id": last})
        git_commit("crossposter: первичная настройка (пропуск старой истории)")
        print(f"Первый запуск: запомнил позицию {last}, старые посты пропущены.")
        return

    updates = get_new_posts(offset + 1)
    ours = [u for u in updates if is_our_channel(u)]
    if not ours:
        print("Новых постов нет.")
        return

    for post in group_albums(ours):
        try:
            process_post(post)
        except Exception as e:
            print(f"⚠ Пост не опубликован, пропускаю: {e}")

    save_state({"last_update_id": max(u["update_id"] for u in ours)})
    git_commit(f"crossposter: обработано постов: {len(ours)}")

def get_new_updates_any() -> list:
    """Первичная настройка: забираем последний update_id (offset=-1)."""
    return tg("getUpdates", offset=-1, timeout=0, allowed_updates=["channel_post"])

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode == "chats":
        max_list_chats()
        return
    run()

if __name__ == "__main__":
    main()
