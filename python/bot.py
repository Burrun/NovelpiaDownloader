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

from novelpia_dl import config, textproc
from novelpia_dl.client import Novelpia
from novelpia_dl.epub import find_existing

HERE = Path(__file__).resolve().parent


def load_env(path):
    if path.exists():
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.strip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


load_env(HERE / ".env")
config.load()  # sets NOVELPIA_PROXY for the bot's own title lookups
TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_IDS", "").split(",") if x.strip()}
OUTPUT_DIR = os.path.expanduser(os.environ.get("OUTPUT_DIR", "/home/ubuntu/webdav"))
API = f"https://api.telegram.org/bot{TOKEN}"
MAX_UPLOAD = 50 * 1024 * 1024  # Bot API upload limit
CACHE_DIR = os.path.expanduser("~/.cache/novelpia")
GAP = (300, 600)  # seconds between novels, like the CLI queue's 5–10 min break

jobs = queue.Queue()
current = {}  # job the worker is running, filled from the downloader's output; read by /status
rest_until = 0.0  # end of the break between novels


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

▶ 이어받기 (자동)
• 범위 없이 보낸 소설이 저장 폴더에 이미 있으면 새 화만 받아 기존 EPUB 뒤에 붙임
• 예: 제목 1~200.epub 있음 → 201화부터 받아 제목 1~215.epub (기존 파일 삭제)
• 중간에 빠진 화가 있으면 함께 받아 제자리에 넣음
• 새 화 없으면 '이미 최신' 알림만, 대기 시간 없이 다음으로
• 범위 지정(12345:1-50)이나 --txt는 이어받기 없이 따로 저장

▶ 참고
• 여러 개 보내면 차례대로 받고, 소설 사이 5~10분 쉼
• 시작·완료 때 알림, 완료되면 파일 전송
• 50MB 넘으면 파일 대신 저장 위치 안내
• /status — 진행 상황·내 대기열 보기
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
    """Returns False when nothing was downloaded (already up to date)."""
    existing = None
    if ":" not in novel and "--txt" not in flags:  # whole novel: only fetch EPs newer than the saved EPUB
        flags = [*flags, "--update"]
        try:  # title finds EPUBs made elsewhere, which lack the novel number
            title = textproc.novel_title(Novelpia().novel_page(novel))
        except Exception:
            title = None
        existing, stems = find_existing(OUTPUT_DIR, novel, title)
    if existing:
        eps = {int(s) for s in stems if s.isdigit()}
        top = max(eps, default=0)
        gaps = top - min(eps, default=1) + 1 - len(eps)
        current["resume"] = top + 1
        send(chat, f"🔄 {novel} 이어받기 — 기존 파일 있음\n{existing.name}\n{top + 1}화부터 받음"
                   + (f"\n🧩 중간에 빠진 {gaps}화도 채움" if gaps else ""))
    else:
        send(chat, f"⏬ {novel} 다운로드 시작")
    p = subprocess.Popen(
        [sys.executable, "-m", "novelpia_dl", novel, *flags, "--foreground",  # the bot keeps its own queue
         "-o", OUTPUT_DIR, "--cache-dir", CACHE_DIR],
        cwd=HERE, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "COLUMNS": "10000", "PYTHONUNBUFFERED": "1"},  # no wrapping; lines as they come
    )
    lines = []
    for line in p.stdout:
        lines.append(line)
        track(line.strip())
    p.wait()
    out = "".join(lines)
    latest = re.findall(r"Up to date (.+)", out)
    if latest:
        send(chat, f"✅ {novel} 이미 최신 — 받을 화 없음\n{Path(latest[-1].strip()).name}")
        return False
    saved = re.findall(r"Saved (.+)", out)
    if not saved:
        tail = "\n".join(out.replace("\r", "\n").strip().splitlines()[-5:])
        send(chat, f"❌ {novel} 실패 (exit {p.returncode})\n{tail}")
        return
    path = Path(saved[-1].strip())
    note = "" if p.returncode == 0 else "\n⚠️ 일부 화 실패 (부분 저장)"
    added = re.findall(r"Appended (\d+) chapter", out)
    if added:
        note = f"\n📚 새 {added[-1]}화 이어붙임" + note
    if path.stat().st_size > MAX_UPLOAD:
        send(chat, f"✅ {path.name}\n50MB 초과라 전송 불가. 저장 위치: {path}{note}")
        return
    with path.open("rb") as f:
        r = api("sendDocument", timeout=600, data={"chat_id": chat, "caption": f"✅ 완료{note}"},
                files={"document": (path.name, f)})
    if not r.get("ok"):
        send(chat, f"✅ {path.name} 저장됨, 전송 실패: {r.get('description')}\n저장 위치: {path}")


def track(line):
    """Update `current` from one line of downloader output."""
    if m := re.match(r"› (\d+) chapter\(s\) selected", line):
        current["total"] = int(m.group(1))
    elif line.startswith("› ") and "title" not in current:  # first info line: "› Title · Author"
        current["title"] = line[2:].rsplit(" · ", 1)[0]
    elif m := re.match(r"([✓✗]) ((?:EP\.|BONUS |\[공지\]).*?)(?:  \(.*\))?$", line):
        current["ok" if m.group(1) == "✓" else "fail"] += 1
        current["last"] = m.group(2)


def fmt_time(s):
    s = int(s)
    return f"{s // 3600}시간 {s % 3600 // 60}분" if s >= 3600 else f"{s // 60}분 {s % 60}초" if s >= 60 else f"{s}초"


def status_text(chat):
    lines = ["📊 진행 상황", ""]
    job = dict(current)
    if job and job["chat"] != chat:
        lines.append("👥 다른 사용자 작업 진행 중")
    elif job:
        lines.append(f"▶ {job['title']} ({job['novel']})" if "title" in job else f"▶ {job['novel']}")
        if "resume" in job:
            lines.append(f"🔄 {job['resume']}화부터 이어받기")
        total, done = job.get("total"), job["ok"] + job["fail"]
        if total is None:
            lines.append("📃 화 목록 불러오는 중…")
        else:
            filled = round(16 * done / total) if total else 16
            lines.append(f"{'█' * filled}{'░' * (16 - filled)} {done}/{total}화 ({done * 100 // max(total, 1)}%)")
            elapsed = time.time() - job["started"]
            eta = f" · 남은 약 {fmt_time(elapsed / done * (total - done))}" if done else ""
            lines.append(f"✓ {job['ok']}  ✗ {job['fail']} · 경과 {fmt_time(elapsed)}{eta}")
        if "last" in job:
            lines.append(f"📖 {job['last']}")
    elif rest_until > time.time():
        lines.append(f"☕ 다음 작품까지 {fmt_time(rest_until - time.time())} 쉬는 중")
    else:
        lines.append("💤 진행 중인 작업 없음")

    with jobs.mutex:
        waiting = list(jobs.queue)
    mine = [(novel, flags) for c, novel, flags in waiting if c == chat]
    lines.append("")
    if mine:
        lines.append(f"⏳ 내 대기열 {len(mine)}개")
        lines += [f"{i}. {novel} {' '.join(flags)}".rstrip() for i, (novel, flags) in enumerate(mine, 1)]
    else:
        lines.append("⏳ 내 대기열 비어 있음")
    if others := len(waiting) - len(mine):
        lines.append(f"👥 다른 사용자 대기 {others}개")
    return "\n".join(lines)


def worker():
    global rest_until
    while True:
        chat, novel, flags = jobs.get()
        downloaded = True
        current.update(chat=chat, novel=novel, ok=0, fail=0, started=time.time())
        try:
            downloaded = run(chat, novel, flags) is not False
        except Exception as e:
            send(chat, f"❌ {novel} 오류: {e}")
        current.clear()
        if downloaded and not jobs.empty():
            gap = random.uniform(*GAP)
            rest_until = time.time() + gap
            time.sleep(gap)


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
    if text.split()[:1] == ["/status"]:
        send(chat, status_text(chat))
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
    api("setMyCommands", json={"commands": [{"command": "status", "description": "진행 상황·내 대기열"},
                                       {"command": "help", "description": "사용법·옵션 보기"}]})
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
