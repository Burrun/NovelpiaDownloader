"""Telegram bot: send a Novelpia link or number, get the EPUB back when it's done.

Settings come from .env next to this file:
    TELEGRAM_TOKEN=123456:ABC...
    ALLOWED_IDS=111111,222222      # Telegram user IDs allowed to use the bot
    OUTPUT_DIR=/home/ubuntu/webdav # optional
Login and pacing come from config.json, same as the CLI.
"""
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent


def load_env(path):
    if path.exists():
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.strip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


load_env(HERE / ".env")
TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_IDS", "").split(",") if x.strip()}
OUTPUT_DIR = os.path.expanduser(os.environ.get("OUTPUT_DIR", "/home/ubuntu/webdav"))
API = f"https://api.telegram.org/bot{TOKEN}"
MAX_UPLOAD = 50 * 1024 * 1024  # Bot API upload limit
GAP = (300, 600)  # seconds between novels, like the CLI queue's 5–10 min break

jobs = queue.Queue()


def api(method, timeout=30, **kwargs):
    return requests.post(f"{API}/{method}", timeout=timeout, **kwargs).json()


def send(chat, text):
    api("sendMessage", data={"chat_id": chat, "text": text})


def parse_novels(text):
    """Novel URLs, numbers, or NUMBER:FROM-TO ranges in a message."""
    found = []
    for token in text.split():
        m = re.search(r"novelpia\.com/novel/(\d+(?::[\d-]*)?)", token)
        token = m.group(1) if m else token
        if re.fullmatch(r"\d+(?::\d*-\d*)?", token):
            found.append(token)
        elif re.fullmatch(r"\d+:\d+", token):  # 12345:65 → just EP 65
            found.append(f"{token}-{token.split(':')[1]}")
    return found


FLAG = re.compile(r"--(txt|no-images|no-webp|notice|bonus=(never|always)|interval=\d+(\.\d+)?)")
HELP = """📚 노벨피아 다운로드 봇

▶ 소설 지정
• https://novelpia.com/novel/12345 — 전체 (링크 뒤에 :1-50 등도 가능)
• 12345 — 전체
• 12345:1-50 — 1~50화
• 12345:10- — 10화부터 끝까지
• 12345:-30 — 처음부터 30화까지
• 12345:65 — 65화만

▶ 옵션 (그 메시지의 소설 전부에 적용)
• --txt — TXT로 받기 (기본 EPUB)
• --no-images — 표지·삽화 빼기 (용량↓)
• --no-webp — 삽화 원본 유지 (기본: WebP 변환으로 용량↓)
• --notice — 작가 공지 포함
• --bonus=never — BONUS화 빼기
• --bonus=always — BONUS화 항상 포함
• --interval=62 — 화 사이 대기(초), 기본 약 22

▶ 예시
12345:65 --txt
12345 67890:1-50 --no-images
https://novelpia.com/novel/12345 --interval=62

▶ 참고
• 여러 개 보내면 차례대로 받고, 소설 사이 5~10분 쉼
• 시작·완료 때 알림, 완료되면 파일 전송
• 50MB 넘으면 파일 대신 저장 위치 안내
• /help — 이 도움말"""


def parse_flags(text):
    """Returns (downloader flags, unknown -- tokens)."""
    flags, unknown = [], []
    for token in text.split():
        if not token.startswith("--"):
            continue
        token = "--txt" if token == "--text" else token
        (flags if FLAG.fullmatch(token) else unknown).append(token)
    return flags, unknown


def run(chat, novel, flags):
    send(chat, f"⏬ {novel} 다운로드 시작")
    p = subprocess.run(
        [sys.executable, "-m", "novelpia_dl", novel, *flags, "-o", OUTPUT_DIR],
        cwd=HERE, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, env={**os.environ, "COLUMNS": "10000"},  # keep rich from wrapping the path
    )
    saved = re.findall(r"Saved (.+)", p.stdout)
    if not saved:
        tail = "\n".join(p.stdout.replace("\r", "\n").strip().splitlines()[-5:])
        send(chat, f"❌ {novel} 실패 (exit {p.returncode})\n{tail}")
        return
    path = Path(saved[-1].strip())
    note = "" if p.returncode == 0 else "\n⚠️ 일부 화 실패 (부분 저장)"
    if path.stat().st_size > MAX_UPLOAD:
        send(chat, f"✅ {path.name}\n50MB 초과라 전송 불가. 저장 위치: {path}{note}")
        return
    with path.open("rb") as f:
        r = api("sendDocument", timeout=600, data={"chat_id": chat, "caption": f"✅ 완료{note}"},
                files={"document": (path.name, f)})
    if not r.get("ok"):
        send(chat, f"✅ {path.name} 저장됨, 전송 실패: {r.get('description')}\n저장 위치: {path}")


def worker():
    while True:
        chat, novel, flags = jobs.get()
        try:
            run(chat, novel, flags)
        except Exception as e:
            send(chat, f"❌ {novel} 오류: {e}")
        if not jobs.empty():
            time.sleep(random.uniform(*GAP))


def handle(message):
    chat = message["chat"]["id"]
    user = message.get("from", {}).get("id")
    if user not in ALLOWED:
        send(chat, f"권한이 없습니다. 관리자에게 이 ID를 보내주세요: {user}")
        return
    text = message.get("text") or ""
    if text.split()[:1] in (["/start"], ["/help"]):
        send(chat, HELP)
        return
    novels = parse_novels(text)
    flags, unknown = parse_flags(text)
    if unknown:
        send(chat, f"모르는 옵션: {' '.join(unknown)}\n\n{HELP}")
        return
    if not novels:
        send(chat, HELP)
        return
    for novel in novels:
        waiting = jobs.qsize()
        jobs.put((chat, novel, flags))
        send(chat, f"📥 {novel} {' '.join(flags)} 대기열 추가" + (f" (앞에 {waiting}개 대기)" if waiting else ""))


def main():
    threading.Thread(target=worker, daemon=True).start()
    api("setMyCommands", json={"commands": [{"command": "help", "description": "사용법·옵션 보기"}]})
    offset = None
    print("bot started", flush=True)
    while True:
        try:
            r = requests.get(f"{API}/getUpdates", params={"timeout": 50, "offset": offset}, timeout=60).json()
        except requests.RequestException as e:
            print(f"getUpdates failed: {e}", flush=True)
            time.sleep(5)
            continue
        if not r.get("ok"):
            print(f"getUpdates error: {r.get('description')}", flush=True)
            time.sleep(30)
            continue
        for update in r["result"]:
            offset = update["update_id"] + 1
            if "message" in update:
                try:
                    handle(update["message"])
                except Exception as e:
                    print(f"handle failed: {e}", flush=True)


if __name__ == "__main__":
    main()
