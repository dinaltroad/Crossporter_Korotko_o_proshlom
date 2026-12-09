#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Кросспостер: Telegram-канал -> VK (+ опционально MAX).
Запускается по cron в GitHub Actions. Каждый запуск:
  1. опрашивает Telegram (getUpdates) на новые посты канала;
  2. группирует фотоальбомы (media_group_id) в один пост;
  3. публикует в VK (обязательно) и MAX (только если заданы MAX_TOKEN и MAX_CHAT_ID);
  4. обновляет state.json и коммитит его в репозиторий.
Режим "chats": python crossposter.py chats — напечатать список чатов MAX-бота.
"""

import json
import os
import subprocess
import sys
import time

import requests

TG_API = "https://api.telegram.org"
MAX_API = "https://platform-api2.max.ru"

TG_TOKEN = os.environ.get("CROSSPOST_TG_TOKEN", "")
TG_CHANNEL = os.environ.get("CROSSPOST_CHANNEL_ID", "")
VK_TOKEN = os.environ.get("VK_TOKEN", "")
VK_GROUP_ID = os.environ.get("VK_GROUP_ID", "")
MAX_TOKEN = os.environ.get("MAX_TOKEN", "")
MAX_CHAT_ID = os.environ.get("MAX_CHAT_ID", "")

STATE_FILE = "state.json"
USE_MAX = bool(MAX_TOKEN and MAX_CHAT_ID)


def tg(method, **params):
    r = requests.post(f"{TG_API}/bot{TG_TOKEN}/{method}", json=params, timeout=60)
    r.raise_for_status()
    return r.json()


def download_photo(file_id):
    """Скачивает фото из Telegram. Правильный URL: /file/bot<token>/<file_path>."""
    info = tg("getFile", file_id=file_id)
    file_path = info.get("result", {}).get("file_path", "")
    if not file_path:
        raise RuntimeError("getFile не вернул file_path")
    url = f"{TG_API}/file/bot{TG_TOKEN}/{file_path}"
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    return r.content


def vk_api(method, **params):
    params["access_token"] = VK_TOKEN
    params["v"] = "5.199"
    r = requests.post(f"https://api.vk.com/method/{method}", data=params, timeout=60)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"VK {method}: {data['error'].get('error_msg')}")
    return data.get("response")


def vk_upload_photo(content):
    """Загружает одно фото на сервер VK и возвращает attachment-строку."""
    up = vk_api("photos.getWallUploadServer", group_id=VK_GROUP_ID)
    upload_url = up["upload_url"]
    r = requests.post(
        upload_url,
        files={"photo": ("photo.jpg", content, "image/jpeg")},
        timeout=120,
    )
    r.raise_for_status()
    d = r.json()
    saved = vk_api(
        "photos.saveWallPhoto",
        group_id=VK_GROUP_ID,
        photo=d["photo"],
        server=d["server"],
        hash=d["hash"],
    )
    if not saved:
        raise RuntimeError("saveWallPhoto вернул пустой ответ")
    p = saved[0]
    return f"photo{p['owner_id']}_{p['id']}"


def vk_publish(text, photos):
    attachments = []
    for content in photos:
        attachments.append(vk_upload_photo(content))
    vk_api(
        "wall.post",
        owner_id=f"-{VK_GROUP_ID}",
        from_group=1,
        message=text,
        attachments=",".join(attachments),
    )


def max_publish(text, photos):
    """Публикация в MAX. Вызывается только при USE_MAX."""
    headers = {"Authorization": f"Bearer {MAX_TOKEN}"}
    attachments = []
    for content in photos:
        r = requests.post(
            f"{MAX_API}/photos",
            params={"chat_id": MAX_CHAT_ID},
            headers=headers,
            files={"data": ("photo.jpg", content, "image/jpeg")},
            timeout=120,
        )
        r.raise_for_status()
        d = r.json()
        token = (d.get("photo") or {}).get("token")
        if token:
            attachments.append({"type": "image", "token": token})
    payload = {"chat_id": MAX_CHAT_ID, "text": text}
    if attachments:
        payload["attachments"] = attachments
    r = requests.post(f"{MAX_API}/messages", json=payload, headers=headers, timeout=60)
    r.raise_for_status()


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"initialized": False, "last_update_id": 0, "last_post_id": 0}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def commit_state():
    subprocess.run(["git", "add", STATE_FILE], check=True)
    subprocess.run(["git", "commit", "-m", "crossposter: обновление state.json"], check=True)
    subprocess.run(["git", "push"], check=True)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "chats":
        if not MAX_TOKEN:
            print("MAX_TOKEN не задан — запустите с переменной окружения MAX_TOKEN")
            return
        r = requests.get(
            f"{MAX_API}/chats",
            headers={"Authorization": f"Bearer {MAX_TOKEN}"},
            timeout=60,
        )
        print(r.status_code)
        print(r.text)
        return

    if not TG_TOKEN or not TG_CHANNEL:
        print("Нет CROSSPOST_TG_TOKEN или CROSSPOST_CHANNEL_ID")
        sys.exit(1)
    if not VK_TOKEN or not VK_GROUP_ID:
        print("Нет VK_TOKEN или VK_GROUP_ID")
        sys.exit(1)

    state = load_state()
    offset = state.get("last_update_id", 0) + 1 if state.get("last_update_id") else None

    data = tg("getUpdates", timeout=0, allowed_updates=["channel_post"],
              offset=offset if offset else 1)
    updates = data.get("result", [])
    if not state.get("initialized"):
        # Первый запуск: запоминаем всё текущее и не публикуем старую историю.
        max_upd_id = max((u["update_id"] for u in updates), default=0)
        max_post_id = 0
        for u in updates:
            cp = u.get("channel_post") or {}
            mid = cp.get("message_id")
            if mid and mid > max_post_id:
                max_post_id = mid
        if max_upd_id or max_post_id:
            state.update({"initialized": True, "last_update_id": max_upd_id,
                          "last_post_id": max_post_id})
        else:
            state.update({"initialized": True, "last_update_id": 0, "last_post_id": 0})
        save_state(state)
        commit_state()
        print("Первый запуск: запомнил позицию, старые посты пропущены.")
        return

    # Собираем посты и альбомы.
    posts = []  # список: {"post_id": int, "text": str, "photos": [file_id], "update_id": int}
    by_group = {}
    for u in updates:
        if u["update_id"] <= state.get("last_update_id", 0):
            continue
        cp = u.get("channel_post")
        if not cp:
            continue
        mid = cp.get("message_id", 0)
        if mid <= state.get("last_post_id", 0):
            continue
        text = cp.get("text") or cp.get("caption") or ""
        photo_file_ids = [
            p["file_id"] for p in cp.get("photo", []) if isinstance(p, dict) and "file_id" in p
        ]
        group = cp.get("media_group_id")
        if group:
            entry = by_group.setdefault(group, {"post_id": mid, "text": text,
                                                "photos": [],
                                                "update_id": u["update_id"]})
            entry["post_id"] = max(entry["post_id"], mid)
            entry["text"] = entry["text"] or text
            entry["photos"].extend(photo_file_ids)
            entry["update_id"] = max(entry["update_id"], u["update_id"])
        else:
            posts.append({"post_id": mid, "text": text, "photos": photo_file_ids,
                          "update_id": u["update_id"]})

    for group in sorted(by_group):
        posts.append(by_group[group])
    posts.sort(key=lambda p: p["post_id"])

    if not posts:
        print("Новых постов нет.")
        return

    published = 0
    for p in posts:
        text = p["text"]
        photos = []
        for fid in p["photos"]:
            try:
                photos.append(download_photo(fid))
            except Exception as e:
                print(f"Фото {fid[:20]}… не скачалось: {e}")
        if not text and not photos:
            print(f"Пост {p['post_id']}: пустой, пропускаю.")
        else:
            print(f"Публикую: {text[:80]!r} (фото: {len(photos)})")
            ok = False
            last_err = None
            for attempt in (1, 2):
                try:
                    vk_publish(text, photos)
                    ok = True
                    break
                except Exception as e:
                    last_err = e
                    if attempt == 1:
                        time.sleep(3)
            if ok:
                published += 1
                print("VK: опубликовано.")
                if USE_MAX:
                    try:
                        max_publish(text, photos)
                        print("MAX: опубликовано.")
                    except Exception as e:
                        print(f"MAX: не получилось — {e} (VK-пост не пострадал)")
            else:
                print(f"⚠ Пост не опубликован в VK: {last_err}")

        # Позиция сдвигается в любом случае, чтобы не зациклиться на сбойном посте.
        state["last_post_id"] = max(state.get("last_post_id", 0), p["post_id"])
        state["last_update_id"] = max(state.get("last_update_id", 0), p["update_id"])

    save_state(state)
    commit_state()
    print(f"Обработано постов: {len(posts)}, опубликовано: {published}.")


if __name__ == "__main__":
    main()
