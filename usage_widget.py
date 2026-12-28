"""
AI Usage Widget - Claude / GPT(Codex) 사용량 한도를 화면에 항상 표시하는 파스텔 카드 위젯.
RunCat처럼 픽셀 고양이가 달리며, 5시간 한도를 많이 쓸수록 빨리 달리고 100%면 잠든다.

데이터 소스: Win-CodexBar CLI (codexbar-cli.exe usage -p both --json)
  - 인증/토큰 갱신은 Win-CodexBar가 처리하므로 이 위젯은 결과만 읽는다.

조작:
  - 드래그: 위치 이동 (자동 저장)
  - 우상단 ↻: 즉시 새로고침, ✕: 종료
  - 우클릭: 메뉴 (새로고침 / 미니 모드 / 설정... / 종료). 나머지 옵션은 설정 창의 탭
              (표시 / 서비스 / 캐릭터 / 알림 / 창 동작 / 문제 해결 / 정보)
  - 마우스를 올리면 각 요소 설명(툴팁). 첫 실행 때 조작법 안내 팝업 1회
  - 클릭 통과 모드: 다른 창이 활성일 땐 마우스가 위젯을 통과. 바탕화면이 활성이거나 Ctrl을 누른 동안만 조작 가능

기능:
  - 80% 도달, 100% 도달, 한도 리셋 시 카드 하단에 알림 배너 + (선택) 알림음
  - Claude의 Fable 전용 주간 한도를 작은 막대로 표시
  - 전체화면 앱(영상/게임/발표) 감지 시 자동 숨김, 종료되면 복귀
  - 적응형 폴링: 사용률이 오르는 중이면 60초, 멈춰 있으면 180→300초, 조회 실패면 2배씩 물러남(최대 10분)
  - 조회 실패 시 마지막 값을 평소처럼 컬러로 유지, 10분 넘게 갱신 안 되면 "N분 전 값" 표시, 1시간 넘으면 회색
  - 카드 본체는 값이 바뀔 때만 다시 그리고, 매 틱에는 고양이만 얹음 (CPU 절약)
  - 자동 업데이트: 하루 1회 GitHub Releases 확인 → 새 버전이면 팝업, 클릭하면 내려받아 교체 후 재시작
"""

import ctypes
import functools
import io
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.messagebox as messagebox
import urllib.request
import winsound
import zipfile
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageTk

# 모니터 배율은 위젯이 직접 처리한다(Per-Monitor): 놓인 모니터의 배율(dpi_scale)만큼 키워 그린다.
# GDI 배율 모드(v1.9.9)는 주 모니터 배율로 그린 걸 배율 낮은 모니터에서 축소해 메뉴 글자 획이 사라졌다.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)   # PROCESS_PER_MONITOR_DPI_AWARE
except Exception:  # noqa: BLE001
    pass

import logging
from logging.handlers import RotatingFileHandler

VERSION = "1.10.1"
FROZEN = getattr(sys, "frozen", False)          # PyInstaller exe로 실행 중
EXE_NAME = "AIUsageWidget.exe"
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
INSTALL_DIR = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "ai-usage-widget"   # exe 설치 위치 (installer.py와 같음)
if FROZEN:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
LOG_PATH = (INSTALL_DIR if FROZEN else APP_DIR) / "widget.log"
logging.basicConfig(handlers=[RotatingFileHandler(LOG_PATH, maxBytes=200_000, backupCount=1, encoding="utf-8")],
                    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("widget")


def acquire_single_instance():
    """이미 떠 있으면 False (Windows 이름 있는 뮤텍스)."""
    ctypes.windll.kernel32.CreateMutexW(None, False, r"Local\AIUsageWidget")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


# ---------------------------------------------------------------- 설정
CODEXBAR_CLI = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "CodexBar" / "codexbar-cli.exe"
# Gemini 한도는 Antigravity CLI(agy)를 직접 실행해서 읽는다. 로그인 토큰을 꺼내 쓰는 방식(CodexBar의 antigravity 조회 포함)은 구글 약관이 막는다.
AGY_CLI = Path(os.environ["LOCALAPPDATA"]) / "agy" / "bin" / "agy.exe"
AGY_TIMEOUT = 45
GEMINI_SEC = 290                      # 주간 한도라 천천히 오름 → 5분에 한 번이면 충분
# 적응형 폴링: 사용률이 오르는 중이면 빠르게, 멈춰 있으면 느리게, 조회 실패면 물러남
BOOT_DELAY_SEC = 120                  # 부팅 자동 실행(--boot) 시 첫 조회까지 대기
REFRESH_FAST = 60                     # 직전 조회보다 5시간 사용률이 올랐을 때
REFRESH_SEC = 180                     # 변화 없을 때 기본 주기 (60초 고정이면 Anthropic 조회 API가 일시 차단함)
REFRESH_IDLE = 300                    # IDLE_AFTER번 연속 변화 없으면
IDLE_AFTER = 6
BACKOFF_MAX = 600                     # 조회 실패 시 간격을 2배씩 늘리되 이 값까지
STALE_WARN_MIN = 10                   # 갱신이 이 분수 넘게 안 되면 "N분 전 값"으로 표시
CLI_TIMEOUT = 90
ANIM_MS = 100                         # 애니메이션 틱
COVER_MS = 25                         # 작업표시줄에 덮였는지 확인하는 주기 (미니 모드)
BANNER_SEC = 90                       # 알림 배너 유지 시간
STALE_AFTER_SEC = 3600                # 마지막 성공 후 이 시간이 지나야 회색(오래된 값) 처리
CONFIG_PATH = APP_DIR / "widget_state.json"
CODEX_AUTH = Path.home() / ".codex" / "auth.json"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"     # Codex CLI가 쓰는 공개 클라이언트 ID (비밀 아님)
CODEX_REFRESH_MIN_SEC = 3600
UPDATE_REPO = "jeonyounghyun/ai-usage-widget"
UPDATE_API = os.environ.get("AIW_UPDATE_API") or f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"   # 환경변수는 업데이트 테스트용
RELEASES_API = f"https://api.github.com/repos/{UPDATE_REPO}/releases?per_page=30"
UPDATE_CHECK_SEC = 24 * 3600          # 자동 업데이트 확인 주기
UPDATE_FILES = ("usage_widget.py", "toast.ps1", "toggle_widget.bat", "install.bat", "install.ps1", "configure_codexbar.ps1",
                "relogin.bat", "connect_gpt.bat", "uninstall.bat", "doctor.py", "doctor.bat", "README.md", "LICENSE",
                "처음_읽어주세요.html")
HERE = APP_DIR
SHOW_FLAG = HERE / "show.flag"          # 바로가기가 "이미 켜져 있음"을 알리는 신호 파일 → 위젯을 앞으로
QUIT_FLAG = HERE / "quit.flag"          # 설치/제거 창이 "꺼져 달라"는 신호 파일
STARTUP_DIR = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
STARTUP_BAT = STARTUP_DIR / "ai-usage-widget.bat"
FONT_DIR = Path("C:/Windows/Fonts")

# 팔레트 (파스텔). 테마에 따라 apply_theme()가 아래 전역을 바꿔 끼운다.
CHROMA = "#8c8c8c"        # 투명 처리용 키 색 (둥근 모서리 바깥)
THEMES = {
    #         카드,       테두리,    글자,      연한 글자,  트랙,      오래된 값,  버튼,      GPT 강조색, 메뉴 강조
    "light": ("#fff8f1", "#f0e1d2", "#4a3f3a", "#a3928a", "#f2e7dd", "#d9cfc7", "#f6eadf", "#4a4a4a", "#ffe9d6"),
    "dark":  ("#2b2826", "#3e3835", "#f1e9e2", "#a59a92", "#3f3936", "#6b625d", "#3a3431", "#e6e2dc", "#4a423e"),
}
CARD = CARD_EDGE = INK = INK_SOFT = TRACK = C_STALE = BTN_BG = MENU_HL = ""
C_OK, C_WARN, C_BAD = "#7fd1a8", "#f8c66d", "#f58c8c"
PROVIDERS_ALL = [
    # key, 표시명, 강조색, 고양이 몸색, 고양이 무늬색
    ("claude", "Claude", "#f28c6b", "#f4a460", "#d98a3f"),
    ("codex", "GPT", "#4a4a4a", "#d3cfc9", "#7d7d7d"),   # OpenAI 브랜드(흑백)에 맞춰 차콜 + 연회색 고양이
    ("gemini", "Gemini", "#4c7fe0", "#b9cdf3", "#6b8fd6"),
]
THEME_NOW = "light"


def windows_is_dark():
    """Windows 앱 테마가 어두운지 (설정 → 개인 설정 → 색)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def apply_theme(name):
    """'light' / 'dark' 팔레트를 전역에 적용. 바뀌었으면 True."""
    global CARD, CARD_EDGE, INK, INK_SOFT, TRACK, C_STALE, BTN_BG, MENU_HL, THEME_NOW
    changed = name != THEME_NOW
    CARD, CARD_EDGE, INK, INK_SOFT, TRACK, C_STALE, BTN_BG, gpt_accent, MENU_HL = THEMES[name]
    PROVIDERS_ALL[1] = ("codex", "GPT", gpt_accent, "#d3cfc9", "#7d7d7d")
    THEME_NOW = name
    return changed


apply_theme("light")
PROVIDERS = list(PROVIDERS_ALL)   # 현재 표시 중인 제공자 (apply_layout이 갱신)
WINDOWS = [("primary", "5시간"), ("secondary", "7일")]

# 레이아웃 (논리 px). 카드는 SS배 슈퍼샘플링 후 축소, 고양이는 원본 도트.
SS = 2
SEC_W = 278                # 제공자 한 칸 너비 (카드)
MINI_SEC_W = 142           # 제공자 한 칸 너비 (미니)
W, H = 4 + SEC_W * 2, 126
RADIUS = 16
MINI_W, MINI_H = MINI_SEC_W * 2, 40   # 작업표시줄 미니 모드 크기 (라벨 1줄 + 퍼센트 1줄)
MINI_NUM_Y = 26                       # 미니 모드 퍼센트 줄의 세로 중심


def resolve_theme(setting):
    return ("dark" if windows_is_dark() else "light") if setting == "auto" else setting


def shown_flags(state):
    """설정에서 표시할 제공자. Gemini는 따로 고르지 않았으면 Antigravity CLI가 깔려 있을 때만 켠다."""
    return {"claude": state.get("show_claude", True), "codex": state.get("show_gpt", True),
            "gemini": state.get("show_gemini", AGY_CLI.exists())}


def apply_layout(flags):
    """표시할 제공자에 맞춰 카드/미니 폭을 다시 계산한다. 모두 끄면 Claude는 남긴다."""
    global PROVIDERS, W, MINI_W
    flags = dict(flags)
    if not any(flags.values()):
        flags["claude"] = True
    PROVIDERS = [p for p in PROVIDERS_ALL if flags.get(p[0], True)]
    n = max(1, len(PROVIDERS))
    W = 4 + SEC_W * n
    MINI_W = MINI_SEC_W * n
GAUGE = 56
RING_W = 7
TIME_RING_W = 2            # 도넛 안쪽 '시간 경과' 얇은 링
IDLE_REST_SEC = 10 * 60    # 사용률이 이만큼 안 오르면 캐릭터가 서서 쉼
IDLE_SLEEP_SEC = 30 * 60   # 이만큼 안 오르면 잠
STRETCH_SEC = 20           # 리셋 직후 기지개 시간

# ---------------------------------------------------------------- 픽셀 고양이 (18x12, 옆모습 달리기)
# b=몸, s=무늬, e=눈, p=귀 안쪽, m=입, '-'=감은 눈
CAT_BODY = [
    "............b...b.",
    "............bpbpb.",
    "............bbbbb.",
    "...........bbbbbbb",
    "b..........bbeebbb",
    ".b........bbbeebbb",
    "..bb...bbbbbbbbmb.",
    "....bbbbbsbbbbbbb.",
    "....bbbbbbbsbbbb..",
    "....bbbsbbbbbbbb..",
]
CAT_LEGS = [
    ["...bb......bb.....", "..bb........bb...."],
    [".....bb..bb.......", ".....bb..bb......."],
    ["......bb.bb.......", ".................."],
    ["......bb..bb......", ".....bb....bb....."],
]
CAT_BOUNCE = [0, -1, -2, -1]   # 프레임별 몸 높이(도트 단위)
CAT_SLEEP_BODY = [r.replace("e", "-") for r in CAT_BODY]
CAT_SLEEP_LEGS = ["....bbbbbbbbbbbb..", ".................."]
CAT_PX = 2  # 위젯 고양이 도트 크기 (논리 px)
CAT_PX_POPUP = 3  # 알림 팝업 고양이 도트 크기

# 미니 모드용 얼굴 아이콘 (11x9). 달릴 땐 위아래로 까딱, 잠들면 눈 감음
CAT_HEAD = [
    ".b.......b.",
    ".bb.....bb.",
    ".bpb...bpb.",
    ".bbbbbbbbb.",
    "bbbbbbbbbbb",
    "bbeebbbeebb",
    "bbbbbbbbbbb",
    "bbbbmbmbbbb",
    ".bbbbbbbbb.",
]
CAT_HEAD_SLEEP = [r.replace("e", "-") for r in CAT_HEAD]
CAT_HEAD_BOB = [0, -1, 0, 1]
CAT_PX_MINI = 2

# 마우스를 올리면 나오는 설명
TIPS = {
    "title": "{name} 사용량. 색: 초록 50% 미만 · 노랑 50~80% · 빨강 80% 이상",
    "title_codex": "GPT 사용량 = Codex·ChatGPT Work 에이전트 한도 (일반 채팅은 한도가 없어 해당 없음). 색: 초록 <50% · 노랑 50~80% · 빨강 80%+",
    "title_gemini": "Gemini 사용량 = Antigravity의 Gemini 모델 한도 (Antigravity CLI가 알려주는 값). 색: 초록 <50% · 노랑 50~80% · 빨강 80%+",
    "primary": "5시간 창: 최근 5시간 동안 쓴 비율. 100%가 되면 표시된 시각에 0%로 리셋\n안쪽 얇은 회색 링 = 창의 시간이 얼마나 지났는지 (사용률보다 앞서 있으면 여유)",
    "secondary": "7일 창: 최근 7일 동안 쓴 비율. 5시간 창과 별도로 계산",
    "fable": "Fable 모델 전용 주간 한도. 7일 전체 한도보다 먼저 차는 경우가 많음",
    "pace": "소진 예측: 지금 속도면 리셋 전에 한도가 남을지(여유), 모자랄지(부족 예상)",
    "status": "마지막 조회 시각. '1분 갱신' = 사용량이 오르는 중이라 자주 조회. 'N분 전 값' = 조회가 계속 실패해 옛 값을 보여주는 중",
    "mini": "5시간 · 7일 사용률. 더블클릭하면 큰 카드로, 좌우 드래그로 위치 이동",
}

# 캐릭터 스타일: "smooth"(부드러운 벡터 고양이, 기본) / "pixel"(도트) / "none"
CHAR_STYLES = [("smooth", "부드러운 고양이"), ("black", "검은 고양이"), ("calico", "삼색 고양이"),
               ("dog", "강아지"), ("rabbit", "토끼"), ("blob", "젤리"),
               ("pixel", "도트 고양이"), ("none", "없음")]
CHAR_DEFAULT = "smooth"
# 내 캐릭터: 설치 폴더의 my_character\ 에 PNG(투명 배경)를 두면 메뉴에 '내 캐릭터'가 생긴다. 배포본에는 그림이 없다.
#   body0~3.png (전신 걷기 4프레임, 44:34 비율) / head0~3.png (미니 얼굴, 22:24) / body_sleep.png, head_sleep.png (선택)
#   없는 프레임은 0번으로 대신한다.
CUSTOM_CHAR_DIR = APP_DIR / "my_character"


@functools.lru_cache(maxsize=64)
def custom_sprite(kind, frame, size):
    """my_character 폴더의 그림을 size로 줄여 돌려준다. 그림이 없으면 None."""
    for name in (f"{kind}{frame}.png" if frame != "sleep" else f"{kind}_sleep.png", f"{kind}0.png"):
        f = CUSTOM_CHAR_DIR / name
        if f.exists():
            return Image.open(f).convert("RGBA").resize(size, Image.LANCZOS)
    return None
# 부드러운 캐릭터 색 (몸, 무늬, 볼터치) - Claude는 주황 계열, GPT는 흑백 계열
SMOOTH_COLORS = {
    "smooth": {"claude": ("#f6b27a", "#e08c4a", "#ffb7c5"), "codex": ("#d9d5cf", "#7d7d7d", "#ffc9d4"), "gemini": ("#bcd0f5", "#6b8fd6", "#ffc9d4")},
    "black":  {"claude": ("#4a4240", "#2b2523", "#f29ab0"), "codex": ("#3d3d3d", "#1f1f1f", "#f0a4b8"), "gemini": ("#38425c", "#1f2638", "#f0a4b8")},
    "calico": {"claude": ("#fff4e6", "#e08c4a", "#ffb7c5"), "codex": ("#f4f1ec", "#5a5a5a", "#ffc9d4"), "gemini": ("#f3f6fd", "#6b8fd6", "#ffc9d4")},
    "dog":    {"claude": ("#f3c68f", "#c98a4a", "#ffb7c5"), "codex": ("#e6e2dc", "#6f6f6f", "#ffc9d4"), "gemini": ("#c9d8f6", "#6b8fd6", "#ffc9d4")},
    "rabbit": {"claude": ("#fbe3cf", "#f2a37c", "#ffb7c5"), "codex": ("#efece8", "#8a8a8a", "#ffc9d4"), "gemini": ("#dfe8fb", "#86a3de", "#ffc9d4")},
    "blob":   {"claude": ("#f6a986", "#e07d58", "#ffd1c2"), "codex": ("#c9c5bf", "#7d7d7d", "#eadfd8"), "gemini": ("#a9c2f2", "#6b8fd6", "#dfe6fb")},
}


# ---------------------------------------------------------------- 유틸
def pct_color(p):
    if p is None:
        return C_STALE
    if p >= 80:
        return C_BAD
    if p >= 50:
        return C_WARN
    return C_OK


def window_elapsed(win, now=None):
    """창(5시간/7일)에서 시간이 얼마나 지났는지 0~1. 리셋 시각이나 창 길이를 모르면 None."""
    try:
        ra, mins = win.get("resets_at"), win.get("window_minutes")
        if not ra or not mins:
            return None
        t = datetime.fromisoformat(ra.replace("Z", "+00:00"))
        remain = (t - (now or datetime.now(timezone.utc))).total_seconds() / 60
        return max(0.0, min(1.0, 1 - remain / mins))
    except (ValueError, TypeError):
        return None


def fmt_remaining(resets_at, pct=None):
    if not resets_at:
        return "다음 사용 시 시작" if pct is not None and pct <= 0 else ""
    try:
        t = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
    except ValueError:
        return ""
    sec = int((t - datetime.now(timezone.utc)).total_seconds())
    if sec <= 0:
        return "리셋됨"
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}일 {h}시간 후"
    if h:
        return f"{h}시간 {m}분 후"
    return f"{m}분 후"


HIDE5_KEY = {"claude": "hide_claude5h", "codex": "hide_gpt5h"}   # 제공자별 '5시간 숨기기' 설정 이름


def shown_windows(u, hide5=False):
    """표시할 창 목록. 5시간 창이 없거나 숨김 설정이면(주간 한도만 있는 요금제) 7일 창만."""
    return [w for w in WINDOWS if (u.get(w[0]) and not (hide5 and w[0] == "primary")) or not u.get("secondary")]


def main_window(u):
    """캐릭터·갱신 간격이 따라가는 대표 창: 5시간 창, 없으면 7일 창."""
    return u.get("primary") or u.get("secondary") or {}


def fmt_short(resets_at):
    """미니 모드용 짧은 남은 시간: 2h29m / 29m. 시각이 없거나 지났으면 빈 문자열."""
    try:
        sec = int((datetime.fromisoformat(resets_at.replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds())
    except (AttributeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    h, m = divmod(sec // 60, 60)
    if h >= 24:
        return f"{h // 24}d{h % 24}h"
    return f"{h}h{m:02d}m" if h else f"{m}m"


def fetch_usage(keys=("claude", "codex")):
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    prov_arg = "both" if len(keys) > 1 else keys[0]
    out = subprocess.run(
        # --source oauth: 토큰 파일만 읽음. auto면 브라우저 쿠키 DB를 뒤지고 실패 시 claude CLI를 직접 실행하는데,
        # 그게 Claude 데스크톱 시작/업데이트와 "파일 사용 중" 충돌을 일으킬 수 있어 막는다.
        [str(CODEXBAR_CLI), "usage", "-p", prov_arg, "--source", "oauth", "--json", "--no-color"],
        capture_output=True, text=True, timeout=CLI_TIMEOUT, creationflags=flags,
        encoding="utf-8", errors="replace",
    )
    if out.returncode != 0 and not out.stdout.strip():
        raise RuntimeError(out.stderr.strip()[-200:] or f"exit {out.returncode}")
    result, errors = {}, {}
    for item in json.loads(out.stdout):
        prov = item.get("provider")
        if not prov:
            continue
        usage = item.get("usage") or {}
        pace = item.get("pace") or {}
        if (usage.get("primary") or {}).get("window_minutes", 0) >= 1440 and not usage.get("secondary"):
            # 주간 한도만 있는 요금제(예: GPT Pro): 주간 창이 5시간 칸 자리로 오면 7일 칸으로 옮긴다
            usage["secondary"] = usage.pop("primary")
            if "primary" in pace:
                pace["secondary"] = pace.pop("primary")
        if usage:
            usage["_pace"] = pace
            result[prov] = usage
        else:
            errors[prov] = item.get("error") or "no data"
    return result, errors


def parse_gemini(d, now=None):
    """`agy usage --json` 출력 → CodexBar와 같은 모양. agy는 '남은 비율'을 주므로 쓴 비율로 뒤집는다. 못 읽은 창은 뺀다."""
    usage, pace = {}, {}
    now = now or datetime.now(timezone.utc)
    for g in (((d.get("command") or {}).get("data") or {}).get("groups") or []):
        if "gemini" not in (g.get("name") or "").lower():
            continue                      # Claude·GPT 묶음은 Antigravity 안의 별도 한도
        for b in g.get("buckets") or []:
            left, w = b.get("remaining_fraction"), f"{b.get('window', '')} {b.get('id', '')}".lower()
            # 5시간 창은 아직 실제 출력을 못 봤다(주간 한도만 있는 계정으로 확인) → 이름에 5h/five/hour가 있으면 5시간으로 본다
            key, mins = (("secondary", 10080) if "week" in w else
                         ("primary", 300) if any(t in w for t in ("5h", "five", "hour")) else (None, 0))
            if key is None or not isinstance(left, (int, float)):
                continue
            pct = min(100.0, max(0.0, (1 - left) * 100))
            win = {"used_percent": pct, "window_minutes": mins}
            if b.get("reset_time"):
                win["resets_at"] = b["reset_time"]
                gone = window_elapsed(win, now)
                if gone is not None and gone >= 0.03:       # 창이 막 시작됐을 땐 예측이 튀어서 뺀다
                    delta = pct - gone * 100
                    pace[key] = {"willLastToReset": delta <= 0,
                                 "stage": "ahead" if delta > 6 else "behind" if delta < -6 else "ontrack"}
            usage[key] = win
    if not usage:
        raise RuntimeError("Gemini 한도를 출력에서 찾지 못함")
    return dict(usage, login_method="Antigravity", updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), _pace=pace)


def fetch_gemini():
    out = subprocess.run([str(AGY_CLI), "usage", "--json"], capture_output=True, stdin=subprocess.DEVNULL, timeout=AGY_TIMEOUT,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[-200:] or f"exit {out.returncode}")
    return parse_gemini(json.loads(out.stdout))


TOAST_PS1 = APP_DIR / "toast.ps1"
TOAST_SRC = r"""param([string]$Title, [string]$Body)
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$t = [System.Security.SecurityElement]::Escape($Title)
$b = [System.Security.SecurityElement]::Escape($Body)
$xml = "<toast><visual><binding template=`"ToastGeneric`"><text>$t</text><text>$b</text></binding></visual></toast>"
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show([Windows.UI.Notifications.ToastNotification]::new($doc))
"""


def notify_windows(title, body):
    """Windows 알림 센터 토스트. 백그라운드 스레드에서 PowerShell 호출 (창 없음)."""
    def run():
        try:
            flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(TOAST_PS1),
                            "-Title", title, "-Body", body], creationflags=flags, timeout=20,
                           capture_output=True)
        except Exception:  # noqa: BLE001
            log.exception("toast failed")
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- 자동 업데이트 (GitHub Releases)
def _ver_tuple(v):
    return tuple(int(x) for x in v.strip().lstrip("v").split(".") if x.isdigit())


def check_update():
    """최신 릴리즈 조회. 새 버전이면 (version, zip_url), 아니면 None. 실패 시 예외."""
    req = urllib.request.Request(UPDATE_API, headers={"User-Agent": f"ai-usage-widget/{VERSION}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8"))
    tag = d.get("tag_name", "")
    if _ver_tuple(tag) <= _ver_tuple(VERSION):
        return None
    for a in d.get("assets", []):
        if a.get("name", "").endswith(".zip"):
            return tag.lstrip("v"), a["browser_download_url"]
    return None


def codex_token_expired():
    """~/.codex/auth.json 접근 토큰의 만료 여부 (JWT exp, 네트워크 없음). 파일이 없거나 못 읽으면 None."""
    try:
        import base64
        tok = json.load(open(CODEX_AUTH, encoding="utf-8"))["tokens"]["access_token"]
        seg = tok.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg))["exp"] < time.time() + 60
    except Exception:  # noqa: BLE001
        return None


def refresh_codex_token():
    """Codex 접근 토큰은 10일마다 만료되는데 CodexBar는 갱신하지 않는다(Codex 앱을 켤 때까지 'Authentication required').
    Codex CLI와 같은 방식으로 refresh_token으로 새 토큰을 받아 auth.json에 써 준다. 성공 True."""
    d = json.load(open(CODEX_AUTH, encoding="utf-8"))
    t = d.get("tokens") or {}
    if not t.get("refresh_token"):
        return False
    body = json.dumps({"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                       "client_id": CODEX_CLIENT_ID, "scope": "openid profile email"}).encode()
    req = urllib.request.Request("https://auth.openai.com/oauth/token", data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": f"ai-usage-widget/{VERSION}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        res = json.loads(r.read().decode("utf-8"))
    t["access_token"] = res["access_token"]
    if res.get("refresh_token"):
        t["refresh_token"] = res["refresh_token"]
    if res.get("id_token"):
        t["id_token"] = res["id_token"]
    d["tokens"] = t
    d["last_refresh"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    tmp = CODEX_AUTH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    os.replace(tmp, CODEX_AUTH)
    return True


def release_notes_between(old_ver, new_ver):
    """old_ver 초과 ~ new_ver 이하 릴리즈의 (버전, 노트) 목록 (오래된 순). 실패 시 예외."""
    req = urllib.request.Request(RELEASES_API, headers={"User-Agent": f"ai-usage-widget/{VERSION}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        rel = json.loads(r.read().decode("utf-8"))
    out = []
    for d in rel:
        v = d.get("tag_name", "").lstrip("v")
        if _ver_tuple(old_ver) < _ver_tuple(v) <= _ver_tuple(new_ver):
            out.append((v, (d.get("body") or "").strip()))
    return sorted(out, key=lambda x: _ver_tuple(x[0]))


def _retry(fn, tries=20, wait=0.5):
    """파일 잠금(백신 검사 등)으로 PermissionError가 나면 잠시 뒤 다시 시도."""
    for i in range(tries):
        try:
            return fn()
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait)


def apply_update(zip_url, target_dir):
    """ZIP을 받아 target_dir의 프로그램 파일을 교체한다 (설정/로그는 건드리지 않음)."""
    req = urllib.request.Request(zip_url, headers={"User-Agent": f"ai-usage-widget/{VERSION}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        blob = r.read()
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        names = z.namelist()
        if "usage_widget.py" not in names:
            raise RuntimeError("zip에 usage_widget.py가 없음")
        if FROZEN:
            if EXE_NAME not in names:
                raise RuntimeError(f"zip에 {EXE_NAME}가 없음")
            cur = Path(target_dir) / EXE_NAME
            new = cur.with_suffix(".new")
            with z.open(EXE_NAME) as src, open(new, "wb") as out:
                shutil.copyfileobj(src, out)
            old = cur.with_suffix(".old")
            _retry(lambda: old.exists() and old.unlink())
            _retry(lambda: os.replace(cur, old))   # 실행 중인 exe는 덮어쓸 수 없지만 이름은 바꿀 수 있다
            _retry(lambda: os.replace(new, cur))   # 방금 쓴 파일은 백신이 몇 초 잡고 있을 수 있어 재시도
            return True
        for n in names:
            base = n.replace("\\", "/")
            if base in UPDATE_FILES or base.startswith("docs/"):
                dest = Path(target_dir) / base
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(n) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
    return True


def extra_window(usage, keyword):
    """extra_rate_windows에서 id/title에 keyword가 들어간 창을 찾는다 (예: Fable 전용 주간)."""
    for ew in usage.get("extra_rate_windows") or []:
        text = f"{ew.get('id', '')} {ew.get('title', '')}".lower()
        if keyword in text:
            return ew.get("window") or {}
    return {}


def pace_hint(usage, wkey):
    """CLI의 pace 정보를 한 줄 힌트로. (문구, 색) 또는 None."""
    p = (usage.get("_pace") or {}).get(wkey) or {}
    if not p:
        return None
    pct = ((usage.get(wkey) or {}).get("used_percent"))
    if pct is not None and pct >= 100:
        return None
    if p.get("willLastToReset") is False:
        return "부족 예상", C_BAD
    stage = p.get("stage", "")
    if stage in ("farahead", "ahead"):
        return "빠듯", C_WARN
    return "여유", C_OK


def font(name, size, scale=SS):
    for f in (name, "malgunbd.ttf", "malgun.ttf"):
        p = FONT_DIR / f
        if p.exists():
            return ImageFont.truetype(str(p), int(size * scale))
    return ImageFont.load_default()


# ---------------------------------------------------------------- Win32: 전체화면 감지 / 화면 범위
_user32 = ctypes.windll.user32

# 64비트에서 HWND/포인터 인자가 32비트 int로 잘리지 않도록 시그니처 명시 (없으면 SetWindowPos(HWND_TOPMOST)가 조용히 실패)
_HWND = wintypes.HWND
_user32.GetForegroundWindow.restype = _HWND
_user32.GetAncestor.argtypes = [_HWND, wintypes.UINT]
_user32.GetAncestor.restype = _HWND
_user32.SetWindowPos.argtypes = [_HWND, _HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.GetWindowLongW.argtypes = [_HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = wintypes.LONG
_user32.SetWindowLongW.argtypes = [_HWND, ctypes.c_int, wintypes.LONG]
_user32.SetWindowLongW.restype = wintypes.LONG
_user32.GetWindowRect.argtypes = [_HWND, ctypes.c_void_p]
_user32.GetClassNameW.argtypes = [_HWND, ctypes.c_wchar_p, ctypes.c_int]
_user32.MonitorFromWindow.argtypes = [_HWND, wintypes.DWORD]
_user32.MonitorFromWindow.restype = ctypes.c_void_p
_user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
_user32.FindWindowW.restype = _HWND
_user32.FindWindowExW.argtypes = [_HWND, _HWND, ctypes.c_wchar_p, ctypes.c_wchar_p]
_user32.FindWindowExW.restype = _HWND
_user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
_user32.MonitorFromPoint.restype = ctypes.c_void_p
_MONENUM = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_double)
_user32.EnumDisplayMonitors.argtypes = [ctypes.c_void_p, ctypes.c_void_p, _MONENUM, ctypes.c_double]
_user32.GetWindow.argtypes = [_HWND, wintypes.UINT]
_user32.GetWindow.restype = _HWND
# 옆에 띄워 둔 EDITH 위젯과 서로 가리지 않도록, 마지막에 눌린 쪽이 위로 온다.
# 두 프로그램이 같은 파일 한 줄을 공유한다 (프로세스가 달라 메모리로는 못 나눈다).
FOCUS_FILE = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "widget_focus.txt"


def claim_front(hwnd=0):
    """'이름 창핸들' 한 줄. 다른 위젯은 이 핸들 바로 아래로 들어가 서로 가리지 않는다."""
    try:
        FOCUS_FILE.write_text(f"usage {int(hwnd)}", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def front_other(own_hwnd):
    """마지막에 눌린 쪽이 내가 아니면 그 창 핸들, 아니면 None"""
    try:
        name, _, h = FOCUS_FILE.read_text(encoding="utf-8").strip().partition(" ")
        if name == "usage":
            return None
        h = int(h or 0)
        return h if h and h != int(own_hwnd) and _user32.IsWindow(_HWND(h)) else None
    except Exception:  # noqa: BLE001
        return None


def place_target(own_hwnd):
    """어디에 끼워 넣을지: 내가 마지막에 눌린 쪽이면 맨 앞, 아니면 상대 바로 아래.
    상대가 작업표시줄에 묻혀 있으면 일단 맨 앞으로 (같이 묻히지 않게)."""
    other = front_other(own_hwnd)
    if other and not taskbar_is_above(other):
        return _HWND(other)
    return HWND_TOPMOST


HWND_TOPMOST = _HWND(-1)
GW_HWNDPREV = 3                       # z순서에서 한 칸 위(앞) 창
SWP_QUIET = 0x0001 | 0x0002 | 0x0010   # NOSIZE | NOMOVE | NOACTIVATE


class _RECT(ctypes.Structure):
    _fields_ = [("l", wintypes.LONG), ("t", wintypes.LONG), ("r", wintypes.LONG), ("b", wintypes.LONG)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", wintypes.DWORD)]


def taskbar_is_above(own_hwnd):
    """작업표시줄이 z순서상 내 위에 있으면 True.
    작업표시줄을 클릭하면 작업표시줄이 최상위 창들 위로 올라와 미니 위젯을 덮는다.
    WindowFromPoint는 클릭 통과(WS_EX_TRANSPARENT) 모드에서 어긋나므로 z순서를 직접 걷는다."""
    tb = _user32.FindWindowW("Shell_TrayWnd", None)
    if not tb or not own_hwnd:
        return False
    cur = _user32.GetWindow(own_hwnd, GW_HWNDPREV)
    for _ in range(40):               # 최상위 창은 몇 개 안 되므로 짧게 끊는다
        if not cur:
            return False
        if cur == tb:
            return True
        cur = _user32.GetWindow(cur, GW_HWNDPREV)
    return False


def foreground_is_fullscreen(own_hwnd):
    """전경 창이 (위젯과 같은 모니터를) 꽉 채우고 있으면 True (바탕화면/작업표시줄/자기 자신 제외)."""
    try:
        h = _user32.GetForegroundWindow()
        if not h or h == own_hwnd:
            return False
        if _user32.MonitorFromWindow(h, 2) != _user32.MonitorFromWindow(own_hwnd, 2):
            return False  # 다른 모니터의 전체화면은 무시
        cls = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(h, cls, 64)
        if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow"):
            return False
        r = _RECT()
        _user32.GetWindowRect(h, ctypes.byref(r))
        mon = _user32.MonitorFromWindow(h, 2)  # MONITOR_DEFAULTTONEAREST
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        _user32.GetMonitorInfoW(mon, ctypes.byref(mi))
        m = mi.rcMonitor
        return r.l <= m.l and r.t <= m.t and r.r >= m.r and r.b >= m.b
    except Exception:  # noqa: BLE001
        return False


def desktop_is_foreground(own_hwnd):
    """전경이 바탕화면이면 True. 위젯 자신이 전경이어도 False → 클릭 통과를 켠 직후(메뉴 닫힌 뒤)부터 바로 통과."""
    h = _user32.GetForegroundWindow()
    if not h:
        return True
    if h == own_hwnd:
        return False
    cls = ctypes.create_unicode_buffer(64)
    _user32.GetClassNameW(h, cls, 64)
    return cls.value in ("Progman", "WorkerW")


def ctrl_down():
    return bool(_user32.GetAsyncKeyState(0x11) & 0x8000)  # VK_CONTROL


GWL_EXSTYLE, WS_EX_TRANSPARENT, WS_EX_LAYERED = -20, 0x20, 0x80000


def set_click_through(hwnd, enable):
    """실제 창 스타일을 읽어 필요할 때만 바꾼다. 바뀌었으면 True."""
    style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    new = (style | WS_EX_TRANSPARENT | WS_EX_LAYERED) if enable else (style & ~WS_EX_TRANSPARENT)
    if new != style:
        _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new)
        return True
    return False


def taskbar_slot(w, h):
    """주 모니터 작업표시줄 알림 영역(시계) 왼쪽에 w x h 를 놓을 좌표. 작업표시줄이 가로가 아니면 None."""
    try:
        tb = _user32.FindWindowW("Shell_TrayWnd", None)
        if not tb:
            return None
        r = _RECT()
        _user32.GetWindowRect(tb, ctypes.byref(r))
        if (r.b - r.t) > (r.r - r.l):
            return None  # 세로 작업표시줄
        tray = _user32.FindWindowExW(tb, 0, "TrayNotifyWnd", None)
        tr = _RECT()
        if tray:
            _user32.GetWindowRect(tray, ctypes.byref(tr))
            right = tr.l
        else:
            right = r.r - 200
        x = right - w - 8
        y = r.t + ((r.b - r.t) - h) // 2
        return x, y
    except Exception:  # noqa: BLE001
        return None


def monitors():
    """[(rcMonitor, rcWork)] 모든 모니터."""
    out = []

    def cb(hmon, hdc, prect, lparam):
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            m, k = mi.rcMonitor, mi.rcWork
            out.append(((m.l, m.t, m.r, m.b), (k.l, k.t, k.r, k.b)))
        return 1

    _user32.EnumDisplayMonitors(None, None, _MONENUM(cb), 0)
    return out


def taskbars():
    """모든 작업표시줄 창의 (l, t, r, b). 주 모니터(Shell_TrayWnd) + 보조 모니터(Shell_SecondaryTrayWnd)."""
    out = []
    for cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        h = None
        while True:
            h = _user32.FindWindowExW(None, h, cls, None)
            if not h:
                break
            r = _RECT()
            if _user32.GetWindowRect(h, ctypes.byref(r)):
                out.append((r.l, r.t, r.r, r.b))
    return out


def dock_y(x, w, h, default_y):
    """미니 위젯이 x 위치에 놓였을 때, 그 자리 모니터의 작업표시줄 세로 중앙 y.
    다중 모니터에서 모니터마다 작업표시줄 높이·위치가 달라(세로 모니터, 배율 차이) 주 모니터 y를 그대로 쓰면 허공에 뜬다.
    반환: (y, on_screen). on_screen=False면 그 x에 모니터가 없음(모니터가 빠진 뒤 등)."""
    try:
        cx = x + w // 2
        mons = [m for m in monitors() if m[0][0] <= cx < m[0][2]]
        if not mons:
            return default_y, False
        # 위아래로 겹친 모니터가 여럿이면 기본 y(주 작업표시줄)에 가장 가까운 것
        mon, work = min(mons, key=lambda m: 0 if m[0][1] <= default_y < m[0][3] else min(abs(m[0][1] - default_y), abs(m[0][3] - default_y)))
        for l, t, r, b in taskbars():
            if l < mon[2] and r > mon[0] and t < mon[3] and b > mon[1]:  # 이 모니터 위의 작업표시줄
                if (b - t) <= (r - l):  # 가로 작업표시줄 → 그 안에 세로 중앙
                    return t + ((b - t) - h) // 2, True
                break  # 세로 작업표시줄 → 붙일 자리 없음, 화면 아래쪽에
        return work[3] - h - 8, True
    except Exception:  # noqa: BLE001
        return default_y, True


def clamp_to_screen(x, y, w=W, h=H):
    vx, vy = _user32.GetSystemMetrics(76), _user32.GetSystemMetrics(77)
    vw, vh = _user32.GetSystemMetrics(78), _user32.GetSystemMetrics(79)
    x = max(vx, min(x, vx + vw - w))
    y = max(vy, min(y, vy + vh - h))
    return x, y


def dpi_scale(x, y):
    """(x, y) 자리 모니터의 화면 배율 (100% = 1.0, 175% = 1.75)."""
    try:
        mon = _user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2)   # MONITOR_DEFAULTTONEAREST
        dx, dy = ctypes.c_uint(), ctypes.c_uint()
        ctypes.windll.shcore.GetDpiForMonitor(ctypes.c_void_p(mon), 0, ctypes.byref(dx), ctypes.byref(dy))
        return dx.value / 96 or 1.0
    except Exception:  # noqa: BLE001
        return 1.0


def finish_card(img, w, h, radius, k):
    """SS배로 그린 카드를 화면 배율 k 크기로 줄이고 둥근 모서리 밖을 투명색으로."""
    size = (round(w * k), round(h * k))
    out = img.resize(size, Image.LANCZOS)
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=round(radius * k), fill=255)
    return Image.composite(out, Image.new("RGB", size, CHROMA), mask)


# ---------------------------------------------------------------- 알림 팝업 (위젯과 같은 디자인)
POP_W, POP_H, POP_SEC = 370, 96, 8
EXE_OFFER_DELAY_MS = int(os.environ.get("AIW_EXE_OFFER_MS", "20000"))   # Python 설치본에 exe 전환 안내를 띄우는 시점
DIM_ALPHA = 0.45          # '마우스를 올릴 때만 선명하게' 모드의 평소 투명도
_popups = []   # 떠 있는 팝업 (아래에서부터 쌓기)


def work_area():
    r = _RECT()
    _user32.SystemParametersInfoW(48, 0, ctypes.byref(r), 0)  # SPI_GETWORKAREA (주 모니터, 작업표시줄 제외)
    return r.l, r.t, r.r, r.b


class Popup(tk.Toplevel):
    """오른쪽 아래에서 올라오는 파스텔 알림 카드. 클릭하면 닫힘, POP_SEC 뒤 자동으로 사라짐."""

    def __init__(self, master, text, color, prov, on_click=None, seconds=POP_SEC):
        super().__init__(master)
        self.master_widget = master
        self.text, self.color = text, color
        self.prov = prov
        self.on_click, self.seconds = on_click, seconds
        self.body, self.mark = "#f4a460", "#d98a3f"
        for k, n, a, b, m in PROVIDERS_ALL:
            if k == prov:
                self.body, self.mark = b, m
        self.overrideredirect(True)
        self.configure(bg=CHROMA)
        self.attributes("-transparentcolor", CHROMA)
        self.attributes("-topmost", True)
        self.canvas = tk.Canvas(self, width=POP_W, height=POP_H, bg=CHROMA, highlightthickness=0, bd=0)
        self.canvas.pack()
        self.canvas.bind("<Button-1>", self._clicked)
        self._frame, self._t0 = 0, time.monotonic()
        self._photo = None
        _popups.append(self)
        self._place()
        self._anim()

    def _place(self):
        l, t, r, b = work_area()
        k = self.k = dpi_scale(r - 1, b - 1)
        w, h = round(POP_W * k), round(POP_H * k)
        idx = _popups.index(self)
        x = r - w - round(16 * k)
        y = b - h - round(16 * k) - idx * (h + round(10 * k))
        self.canvas.config(width=w, height=h)
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _render(self):
        S = SS
        img = Image.new("RGB", (POP_W * S, POP_H * S), CARD)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, POP_W * S - 1, POP_H * S - 1), radius=16 * S, outline=CARD_EDGE, width=2 * S)
        d.rounded_rectangle((10 * S, 14 * S, 14 * S, (POP_H - 14) * S), radius=2 * S, fill=self.color)  # 강조 바
        w = self.master_widget
        d.text((84 * S, 10 * S), "AI 사용량", font=w.f_tiny, fill=INK_SOFT)
        # 본문: 두 줄까지 접기
        words, lines, cur = self.text.split(" "), [], ""
        for wd in words:
            trial = (cur + " " + wd).strip()
            if d.textlength(trial, font=w.f_pop) > (POP_W - 98) * S and cur:
                lines.append(cur); cur = wd
            else:
                cur = trial
        lines.append(cur)
        for i, ln in enumerate(lines[:2]):
            d.text((84 * S, (32 + i * 22) * S), ln, font=w.f_pop, fill=INK)
        k = self.k
        out = finish_card(img, POP_W, POP_H, 16, k)
        if w.char != "none":
            w._char(out, round(22 * k), round(26 * k), self._frame, self.prov, self.body, self.mark, False, kind="body", scale=1.5 * k)
        return out

    def _anim(self):
        try:
            if self.seconds is not None and time.monotonic() - self._t0 > self.seconds:
                self.close(); return
            self._frame = (self._frame + 1) % len(CAT_LEGS)
            self._photo = ImageTk.PhotoImage(self._render())
            self.canvas.delete("all")
            self.canvas.create_image(0, 0, image=self._photo, anchor="nw")
            self.after(140, self._anim)
        except tk.TclError:
            pass

    def _clicked(self, _e):
        cb = self.on_click
        self.close()
        if cb:
            cb()

    def close(self):
        if self in _popups:
            _popups.remove(self)
        try:
            self.destroy()
        except tk.TclError:
            pass
        for p in _popups:
            try:
                p._place()
            except tk.TclError:
                pass


# ---------------------------------------------------------------- 위젯
class Widget(tk.Tk):
    def __init__(self):
        super().__init__()
        self.state = self._load_state()
        self.usage = self.state.get("last_usage") or {}
        self.errors = {}
        self.error = None
        self.last_ok = None
        self.banner = None          # (text, color, expire_monotonic)
        self._prev = {}             # 알림 판정용 직전 값: (prov, win) -> (pct, resets_at)
        self._drag = None
        self._photo = None
        self._base = None           # 캐시된 카드 렌더 (고양이 제외)
        self._base_key = None
        self._last_frame_key = None
        self._hidden = False
        self.mini = bool(self.state.get("mini", False))
        self._anim = {k: {"frame": 0, "next": 0.0} for k, *_ in PROVIDERS_ALL}
        self._hist = {k: [] for k, *_ in PROVIDERS_ALL}        # (time, 5h%) 최근 기록 → 소진 속도
        self._last_rise = {k: time.time() for k, *_ in PROVIDERS_ALL}   # 마지막으로 사용률이 오른 시각
        self._stretch_until = {k: 0.0 for k, *_ in PROVIDERS_ALL}       # 리셋 직후 기지개 종료 시각
        apply_layout(shown_flags(self.state))
        self._gemini_busy, self._gemini_at, self._gemini_err = False, 0.0, {}
        self._buttons = {}

        self.f_title = font("Paperlogy-7Bold.ttf", 19)
        self.f_num = font("Paperlogy-7Bold.ttf", 15)
        self.f_num_s = font("Paperlogy-7Bold.ttf", 11)
        self.f_small = font("Pretendard-SemiBold.ttf", 12)
        self.f_tiny = font("Pretendard-Medium.ttf", 11)
        self.f_pop = font("Pretendard-SemiBold.ttf", 13)
        self.f_btn = font("Pretendard-Bold.ttf", 11)
        self.f_z = font("Pretendard-Bold.ttf", 9, scale=1)

        self.title("AI Usage")
        self.overrideredirect(True)
        self.configure(bg=CHROMA)
        self.attributes("-transparentcolor", CHROMA)
        self.attributes("-topmost", self.state.get("topmost", True))
        self._hover = False
        apply_theme(resolve_theme(self.state.get("theme", "auto")))
        self._apply_alpha()
        x, y = clamp_to_screen(self.state.get("x", 12), self.state.get("y", 12))
        self.k = dpi_scale(x, y)
        self.geometry(f"{W}x{H}+{x}+{y}")

        self.canvas = tk.Canvas(self, width=W, height=H, bg=CHROMA, highlightthickness=0, bd=0)
        self.canvas.pack()
        self.canvas.bind("<Double-Button-1>", lambda _e: self.toggle_mini())
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Button-3>", self._popup_menu)
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<Leave>", self._leave)
        self.canvas.bind("<Enter>", self._enter)
        self.canvas.bind("<ButtonPress>", lambda _e: self._tip_hide(), add="+")

        self._build_menu()
        self._apply_geometry()
        self._tips = []
        self._tip_win = None
        self._tip_job = None
        self._tip_key = None
        prev = self.state.get("updated_from")
        if prev and prev != VERSION:
            self.after(2000, lambda: self._show_whats_new(prev))
        if not self.state.get("guided"):
            self.after(1500, self._first_run_guide)
        if self._is_python_install() and not self.state.get("exe_offer_done"):
            self.after(EXE_OFFER_DELAY_MS, self._offer_exe)
        self._ticks = 0
        self._fetching = False
        self._interval = REFRESH_SEC
        # --boot 로 시작(부팅 자동 실행)하면 다른 앱들이 자리 잡을 때까지 BOOT_DELAY_SEC 기다린 뒤 첫 조회
        self._boot_wait = BOOT_DELAY_SEC if "--boot" in sys.argv else 0
        self._next_fetch = time.monotonic() + self._boot_wait
        self._unchanged = 0
        self._last_pcts = None
        self.refresh()
        self._tick()
        self._watch_cover()

    # ------------------------------------------------------------ 메뉴
    def _build_menu(self):
        """설정 값(tk 변수)을 만들고, 우클릭 메뉴는 자주 쓰는 것만 둔다. 나머지는 설정 창(_open_settings)."""
        st = self.state.get
        B, S = tk.BooleanVar, tk.StringVar
        self.char_var = S(value=st("char", CHAR_DEFAULT))
        self.claude_var = B(value=st("show_claude", True))
        self.gpt_var = B(value=st("show_gpt", True))
        self.gemini_var = B(value=shown_flags(self.state)["gemini"])
        self.mini_var = B(value=self.mini)
        self.alpha_var = tk.DoubleVar(value=st("alpha", 1.0))
        self.theme_var = S(value=st("theme", "auto"))
        self.dim_var = B(value=st("hover_dim", False))
        self.pace_var = B(value=st("pace", False))
        self.remain_var = B(value=st("remain", False))
        self.hide5_vars = {k: B(value=st(HIDE5_KEY[k], False)) for k in ("claude", "codex")}
        self.mini_reset_var = B(value=st("mini_reset", True))
        self.popup_var = B(value=st("popup", True))
        self.sound_var = B(value=st("sound", True))
        self.toast_var = B(value=st("toast", False))
        self.ct_var = B(value=st("click_through", False))
        self.topmost_var = B(value=st("topmost", True))
        self.fs_var = B(value=st("hide_fullscreen", True))
        self.autostart_var = B(value=STARTUP_BAT.exists())
        self.upd_var = B(value=st("auto_update", True))

        kw = dict(tearoff=0, bg=CARD, fg=INK, activebackground=MENU_HL, activeforeground=INK)
        self.menu = tk.Menu(self, **kw)
        self.menu.add_command(label="지금 새로고침", command=lambda: self.refresh(manual=True))
        self.menu.add_checkbutton(label="미니 모드 (더블클릭으로 전환)", variable=self.mini_var,
                                  command=lambda: self.toggle_mini(self.mini_var.get()))
        self.menu.add_separator()
        self.menu.add_command(label="⚙ 설정...", command=self._open_settings)
        self.menu.add_separator()
        self.menu.add_command(label="종료 (위젯 끄기)", command=self.destroy)
        win = getattr(self, "_settings_win", None)
        if win is not None and win.winfo_exists():   # 테마가 바뀌어 변수를 새로 만들었으면 설정 창도 다시 연다
            tab = win.nb.index("current")
            win.destroy()
            self._open_settings(tab)

    def _open_settings(self, tab=0):
        from tkinter import ttk
        win = getattr(self, "_settings_win", None)
        if win is not None and win.winfo_exists():
            win.deiconify(); win.lift(); win.focus_force()
            return
        win = self._settings_win = tk.Toplevel(self)
        win.title(f"AI 사용량 위젯 설정 (v{VERSION})")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        F = "맑은 고딕"
        sty = ttk.Style(win)
        sty.configure("TNotebook.Tab", padding=(14, 6), font=(F, 10))
        for c in ("TCheckbutton", "TRadiobutton", "TButton", "TLabel"):
            sty.configure(c, font=(F, 10))
        sty.configure("H.TLabel", font=(F, 10, "bold"))
        nb = win.nb = ttk.Notebook(win)
        nb.pack(padx=12, pady=12, fill="both", expand=True)

        def page(name):
            f = ttk.Frame(nb, padding=16); nb.add(f, text=name); return f
        def head(f, t):
            ttk.Label(f, text=t, style="H.TLabel").pack(anchor="w", pady=(10, 4))
        def chk(f, t, var, cmd):
            ttk.Checkbutton(f, text=t, variable=var, command=cmd).pack(anchor="w", pady=2)
        def setter(key, var):
            return lambda: self._set(key, var.get())
        def radios(f, opts, var, cmd, side="left"):
            row = ttk.Frame(f); row.pack(anchor="w")
            for v, t in opts:
                ttk.Radiobutton(row, text=t, value=v, variable=var, command=cmd).pack(
                    side=side, anchor="w", padx=(0, 12), pady=2)
        def btn(f, t, cmd):
            ttk.Button(f, text=t, width=34, command=cmd).pack(anchor="w", pady=2)

        f = page("표시")
        head(f, "숫자")
        chk(f, "남은 %로 표시 (사용률 대신)", self.remain_var, setter("remain", self.remain_var))
        chk(f, "소진 예측 표시 (리셋 전에 모자랄지)", self.pace_var, setter("pace", self.pace_var))
        head(f, "미니 모드")
        chk(f, "작업표시줄 미니 모드 (더블클릭으로 전환)", self.mini_var, lambda: self.toggle_mini(self.mini_var.get()))
        chk(f, "미니 모드에 5시간 리셋 남은 시간 표시", self.mini_reset_var, setter("mini_reset", self.mini_reset_var))
        head(f, "테마")
        radios(f, (("auto", "자동 (Windows 따라감)"), ("light", "밝게"), ("dark", "어둡게")), self.theme_var, self._set_theme)
        head(f, "투명도")
        radios(f, ((1.0, "100%"), (0.85, "85%"), (0.7, "70%"), (0.55, "55%")), self.alpha_var, self._set_alpha)
        chk(f, "마우스를 올릴 때만 선명하게 (평소 흐림)", self.dim_var, self._set_dim)

        f = page("서비스")
        head(f, "Claude")
        chk(f, "Claude 표시", self.claude_var, self._toggle_providers)
        v = self.hide5_vars["claude"]
        chk(f, "5시간 한도 숨기기 (Ultra 등 주간 한도만 있는 요금제)", v, setter(HIDE5_KEY["claude"], v))
        head(f, "GPT")
        chk(f, "GPT 표시 (Codex·ChatGPT Work 한도)", self.gpt_var, self._toggle_providers)
        v = self.hide5_vars["codex"]
        chk(f, "5시간 한도 숨기기 (Pro 등 주간 한도만 있는 요금제)", v, setter(HIDE5_KEY["codex"], v))
        head(f, "Gemini")
        chk(f, "Gemini 표시 (Antigravity 한도 · Antigravity CLI 설치·로그인 필요)", self.gemini_var, self._toggle_providers)

        f = page("캐릭터")
        head(f, "캐릭터 스타일")
        radios(f, CHAR_STYLES + ([("custom", "내 캐릭터")] if CUSTOM_CHAR_DIR.is_dir() else []),
               self.char_var, self._set_char, side="top")

        f = page("알림")
        head(f, "80% · 100% · 리셋 때")
        chk(f, "화면 팝업 (고양이 카드)", self.popup_var, setter("popup", self.popup_var))
        chk(f, "소리 (100% 소진·리셋 때만)", self.sound_var, setter("sound", self.sound_var))
        chk(f, "Windows 알림 센터에도 남기기", self.toast_var, setter("toast", self.toast_var))

        f = page("창 동작")
        chk(f, "항상 위에 표시", self.topmost_var, self._toggle_topmost)
        chk(f, "클릭 통과 모드", self.ct_var, self._toggle_click_through)
        chk(f, "전체화면 앱 실행 시 숨김", self.fs_var, setter("hide_fullscreen", self.fs_var))
        chk(f, "Windows 시작 시 자동 실행", self.autostart_var, self._toggle_autostart)

        f = page("문제 해결")
        btn(f, "점검 실행 (어디가 막혔는지 확인)", lambda: self._run_tool("doctor.bat"))
        btn(f, "Claude 다시 로그인", lambda: self._run_tool("relogin.bat"))
        btn(f, "GPT 다시 로그인", lambda: self._run_tool("connect_gpt.bat", "--relogin-gpt"))
        btn(f, "GPT 연결하기 (설치·로그인)", lambda: self._run_tool("connect_gpt.bat"))
        btn(f, "설치 다시 하기 (된 단계는 건너뜀)", lambda: self._run_tool("install.bat"))
        if self._is_python_install():
            btn(f, "exe 버전으로 바꾸기 (Python 없이 실행)", self._confirm_exe)
        btn(f, "설치 폴더 열기", lambda: os.startfile(str(HERE)))
        btn(f, "로그 열기", lambda: os.startfile(str(LOG_PATH)))
        btn(f, "위젯 제거", lambda: self._run_tool("uninstall.bat"))

        f = page("정보")
        ttk.Label(f, text=f"AI 사용량 위젯  v{VERSION}", style="H.TLabel").pack(anchor="w")
        chk(f, "새 버전 자동 확인 (하루 1회)", self.upd_var, setter("auto_update", self.upd_var))
        ttk.Button(f, text="지금 업데이트 확인", command=lambda: self.check_update(manual=True)).pack(anchor="w", pady=8)

        nb.select(tab)
        win.update_idletasks()
        x = min(max(0, self.winfo_rootx()), win.winfo_screenwidth() - win.winfo_reqwidth())
        y = min(max(0, self.winfo_rooty()), win.winfo_screenheight() - win.winfo_reqheight() - 40)
        win.geometry(f"+{x}+{y}")
        win.focus_force()

    def _toggle_click_through(self):
        if self.ct_var.get():
            ok = messagebox.askokcancel(
                "클릭 통과 모드",
                "켜면 마우스가 위젯을 통과해 아래 창을 조작합니다 (위젯을 클릭할 수 없음).\n\n"
                "위젯을 조작하려면: Ctrl 키를 누른 채로 클릭/우클릭, 또는 바탕화면을 먼저 클릭.\n"
                "끄려면: Ctrl 누른 채 우클릭 → 설정 → 창 동작 → 클릭 통과 모드 해제.",
                parent=self)
            if not ok:
                self.ct_var.set(False)
                return
        self._set("click_through", self.ct_var.get())

    def _run_tool(self, name, mode=None):
        """문제 해결 도구 실행. exe면 exe 자신의 모드(--doctor 등), 파이썬 설치본이면 폴더의 배치 파일.
        mode: 배치 파일은 같지만 exe 모드가 따로 있을 때 (GPT 다시 로그인)"""
        if FROZEN:
            mode = mode or {"doctor.bat": "--doctor", "relogin.bat": "--relogin", "connect_gpt.bat": "--gpt",
                    "uninstall.bat": "--uninstall", "install.bat": "--setup"}[name]
            env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
            subprocess.Popen([sys.executable, mode], creationflags=0x00000008 | 0x00000200, close_fds=True, env=env)
            return
        path = HERE / name
        if not path.exists():
            messagebox.showerror("문제 해결", f"{name} 파일이 없습니다.\n설치 폴더: {HERE}", parent=self)
            return
        try:
            os.startfile(str(path))
        except Exception as ex:  # noqa: BLE001
            log.exception("run tool failed")
            messagebox.showerror("문제 해결", f"실행 실패: {ex}", parent=self)

    def _set_char(self):
        self._set("char", self.char_var.get())
        self._base_key = None

    @property
    def char(self):
        return self.state.get("char", CHAR_DEFAULT)

    def _toggle_providers(self):
        c, g, m = self.claude_var.get(), self.gpt_var.get(), self.gemini_var.get()
        if not (c or g or m):        # 모두 끄면 아무것도 안 남으므로 하나는 되돌림
            self.claude_var.set(True)
            c = True
        self.state.update(show_claude=c, show_gpt=g, show_gemini=m)
        self._save_state()
        apply_layout(shown_flags(self.state))
        self._base_key = None
        self._apply_geometry()
        self.refresh()

    def toggle_mini(self, value=None):
        self.mini = (not self.mini) if value is None else bool(value)
        self.mini_var.set(self.mini)
        self._set("mini", self.mini)
        self._base_key = None
        self._apply_geometry()

    def _apply_geometry(self):
        for _ in range(2):   # 크기는 놓일 모니터의 배율로, 자리는 크기로 정해지므로 배율이 바뀌면 한 번 더
            k = self.k
            if self.mini:
                w, h = round(MINI_W * k), round(MINI_H * k)
                slot = taskbar_slot(w, h)
                if slot is None:
                    l, t, r, b = work_area()
                    slot = (r - w - 12, b - h - 12)
                self._mini_slot = slot
                x = slot[0] + int(self.state.get("mini_dx", 0))   # mini_dx: 사용자가 드래그로 정한 좌우 오프셋
                y, on_screen = dock_y(x, w, h, slot[1])          # 놓인 모니터의 작업표시줄에 맞춤 (다중 모니터)
                if not on_screen:                                # 그 자리에 모니터가 없음(빠짐/재배치) → 주 모니터로 복귀
                    self.state["mini_dx"] = 0
                    x, y = slot
                    self._save_state()
            else:
                w, h = round(W * k), round(H * k)
                x, y = clamp_to_screen(self.state.get("x", 12), self.state.get("y", 12), w, h)
            self.k = dpi_scale(x + w // 2, y + h // 2)
            if self.k == k:
                break
        self.f_z = font("Pretendard-Bold.ttf", 9, scale=self.k)
        self.canvas.config(width=w, height=h)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self._last_frame_key = None
        if self.mini:  # 작업표시줄보다 위에 있도록 재확인 (느린 안전망, 주 경로는 _watch_cover)
            _user32.SetWindowPos(self._hwnd(), place_target(self._hwnd()), 0, 0, 0, 0, SWP_QUIET)

    def _set(self, key, value):
        self.state[key] = value
        self._save_state()

    def _first_run_guide(self):
        self._set("guided", True)
        Popup(self, "드래그로 이동 · 더블클릭은 작업표시줄 미니 모드 · 우클릭은 설정 · 마우스를 올리면 설명이 떠요",
              INK_SOFT, None, seconds=25)

    # ------------------------------------------------------------ 툴팁
    def _tip_at(self, x, y):
        for x0, y0, x1, y1, text in self._tips:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return text
        return None

    def _tip_hide(self):
        if self._tip_job:
            self.after_cancel(self._tip_job)
            self._tip_job = None
        if self._tip_win:
            try:
                self._tip_win.destroy()
            except tk.TclError:
                pass
            self._tip_win = None
        self._tip_key = None

    def _tip_show(self, text, x, y):
        self._tip_hide()
        self._tip_key = text
        w = tk.Toplevel(self)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        lbl = tk.Label(w, text=text, bg=CARD, fg=INK, font=("Malgun Gothic", 9), justify="left",
                       wraplength=320, padx=10, pady=6, relief="solid", bd=1, highlightthickness=0)
        lbl.configure(highlightbackground=CARD_EDGE)
        lbl.pack()
        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        px, py = x + 14, y + 18
        if px + w.winfo_width() > sw:
            px = sw - w.winfo_width() - 8
        if py + w.winfo_height() > sh:
            py = y - w.winfo_height() - 8
        w.geometry(f"+{px}+{py}")
        self._tip_win = w

    def _set_alpha(self):
        v = self.alpha_var.get()
        self._set("alpha", v)
        self._apply_alpha()

    def _set_dim(self):
        self._set("hover_dim", self.dim_var.get())
        self._apply_alpha()

    def _apply_alpha(self):
        """투명도 = 사용자 설정값. '흐리게' 모드면 마우스가 위에 없을 때 더 흐리게."""
        a = float(self.state.get("alpha", 1.0))
        if self.state.get("hover_dim", False) and not self._hover:
            a = min(a, DIM_ALPHA)
        self.attributes("-alpha", a)

    def _set_theme(self):
        self._set("theme", self.theme_var.get())
        self._refresh_theme()

    def _refresh_theme(self):
        """설정(auto/light/dark)에 맞는 팔레트를 적용하고 바뀌었으면 다시 그린다."""
        if apply_theme(resolve_theme(self.state.get("theme", "auto"))):
            apply_layout(shown_flags(self.state))
            self._build_menu()
            self._base_key = None
            self._last_frame_key = None

    def _toggle_topmost(self):
        v = self.topmost_var.get()
        self.attributes("-topmost", v)
        self._set("topmost", v)

    def _toggle_autostart(self):
        if self.autostart_var.get():
            STARTUP_DIR.mkdir(parents=True, exist_ok=True)
            line = f'start "" "{sys.executable}" --boot' if FROZEN else f'call "{APP_DIR / "toggle_widget.bat"}" /boot'
            STARTUP_BAT.write_text(f'@echo off\r\n{line}\r\n', encoding="utf-8")
        else:
            try:
                STARTUP_BAT.unlink()
            except FileNotFoundError:
                pass

    # ------------------------------------------------------------ 상태 저장
    def _load_state(self):
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _save_state(self):
        try:
            CONFIG_PATH.write_text(json.dumps(self.state), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 입력
    def _hit(self, x, y):
        for name, (x0, y0, x1, y1) in self._buttons.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                return name
        return None

    def _motion(self, e):
        self.canvas.config(cursor="hand2" if self._hit(e.x / self.k, e.y / self.k) else "")
        text = self._tip_at(e.x / self.k, e.y / self.k)
        if text != self._tip_key:
            self._tip_hide()
            if text:
                self._tip_job = self.after(600, lambda: self._tip_show(text, e.x_root, e.y_root))

    def _press(self, e):
        # 누른 위젯이 위로 오게 (옆에 붙은 EDITH 위젯 등 다른 최상위 창에 가리지 않도록)
        claim_front(self._hwnd())
        try:
            if self.state.get("topmost", True):
                _user32.SetWindowPos(self._hwnd(), HWND_TOPMOST, 0, 0, 0, 0, SWP_QUIET)
        except Exception:  # noqa: BLE001
            pass
        if self._hit(e.x / self.k, e.y / self.k):
            self._drag = None
            return
        self._drag = (e.x_root - self.winfo_x(), e.y_root - self.winfo_y())

    def _drag_move(self, e):
        if self._drag:
            if self.mini:   # 미니 모드: 작업표시줄 안에서 좌우로만 이동
                self.geometry(f"+{e.x_root - self._drag[0]}+{self.winfo_y()}")
            else:
                self.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    def _release(self, e):
        if self._drag:
            self._drag = None
            if self.mini:
                self.state["mini_dx"] = self.winfo_x() - self._mini_slot[0]
                self._save_state()
                self._apply_geometry()   # 다른 모니터로 옮겼으면 그 모니터의 작업표시줄 높이로 바로 맞춤
            else:
                self.state["x"], self.state["y"] = self.winfo_x(), self.winfo_y()
                self._save_state()
            return
        hit = self._hit(e.x / self.k, e.y / self.k)
        if hit == "close":
            self.destroy()
        elif hit == "refresh":
            self.refresh(manual=True)

    def _enter(self, _e=None):
        self._hover = True
        self._apply_alpha()

    def _leave(self, _e=None):
        self._tip_hide()
        # 툴팁/메뉴로 잠깐 나갔다 오는 경우가 있어 실제 커서 위치로 판단
        self.after(150, self._check_hover)

    def _check_hover(self):
        try:
            x, y = self.winfo_pointerxy()
            inside = self.winfo_x() <= x < self.winfo_x() + self.winfo_width() and self.winfo_y() <= y < self.winfo_y() + self.winfo_height()
        except tk.TclError:
            return
        if inside != self._hover:
            self._hover = inside
            self._apply_alpha()

    def _popup_menu(self, e):
        # 위젯이 항상 위라 아래로 펼치면 메뉴가 위젯에 가려진다 → 메뉴 아랫변을 위젯 윗변에 맞춰 위로 펼침
        self.menu.update_idletasks()
        # 단, 아래로 펼칠 자리가 없으면(작업표시줄 위 미니 모드) Windows가 알아서 위로 뒤집으므로 윗변 그대로 넘긴다
        top, rh = self.winfo_rooty(), self.menu.winfo_reqheight()
        cx, cy = self.winfo_rootx() + self.winfo_width() // 2, top + self.winfo_height() // 2
        bottom = next((wk[3] for m, wk in monitors() if m[0] <= cx < m[2] and m[1] <= cy < m[3]), work_area()[3])
        y = top if top + rh > bottom else top - rh
        self.menu.tk_popup(e.x_root, y if top - rh >= 0 else e.y_root)

    # ------------------------------------------------------------ 데이터
    def refresh(self, manual=False):
        shown = tuple(k for k, *_ in PROVIDERS)
        if "gemini" in shown:
            self._refresh_gemini(manual)
        keys = tuple(k for k in shown if k != "gemini")
        if not keys:                 # Gemini만 표시 중
            self._next_fetch = time.monotonic() + REFRESH_IDLE
            return
        if self._fetching:
            return
        self._fetching = True
        threading.Thread(target=self._fetch_bg, args=(keys,), daemon=True).start()

    def _refresh_gemini(self, manual=False):
        """Claude·GPT 조회와 따로 돈다: agy가 느리거나 실패해도 서로 기다리거나 물러나지 않게."""
        if self._gemini_busy or (not manual and time.monotonic() - self._gemini_at < GEMINI_SEC and self._gemini_at):
            return
        self._gemini_busy, self._gemini_at = True, time.monotonic()

        def run():
            try:
                u, err = fetch_gemini(), None
            except Exception as ex:  # noqa: BLE001
                u, err = None, str(ex) or type(ex).__name__
            self.after(0, self._apply_gemini, u, err)
        threading.Thread(target=run, daemon=True).start()

    def _apply_gemini(self, u, err):
        self._gemini_busy = False
        self._gemini_err = {"gemini": err} if err else {}
        self.errors = {**{k: v for k, v in self.errors.items() if k != "gemini"}, **self._gemini_err}
        if err:
            log.info("provider gemini: %s", err[:160])
            return
        self._check_alerts({"gemini": u})
        self._track_rate({"gemini": u})
        self.usage["gemini"] = u
        self.state.setdefault("ok_at", {})["gemini"] = time.time()
        if len(PROVIDERS) == 1:
            self.last_ok = datetime.now()
        self.state["last_usage"] = self.usage
        self._save_state()

    def _fetch_bg(self, keys):
        try:
            data, errors = fetch_usage(keys)
            self.after(0, self._apply, data, errors, None)
        except Exception as ex:  # noqa: BLE001
            self.after(0, self._apply, None, {}, str(ex))

    def _pcts_snapshot(self):
        return tuple(main_window(self.usage.get(k) or {}).get("used_percent") for k, *_ in PROVIDERS if k != "gemini")

    def _schedule_next(self, ok):
        """적응형 간격 결정. ok=False면 백오프."""
        if not ok:
            self._interval = min(max(self._interval * 2, REFRESH_SEC), BACKOFF_MAX)
        else:
            now_pcts = self._pcts_snapshot()
            rising = (self._last_pcts is not None and any(
                a is not None and b is not None and b > a for a, b in zip(self._last_pcts, now_pcts)))
            self._last_pcts = now_pcts
            if rising:
                self._unchanged = 0
                self._interval = REFRESH_FAST
            else:
                self._unchanged += 1
                if self._interval == REFRESH_FAST and self._unchanged < 2:
                    pass  # 퍼센트는 정수라 1분 안에 안 오를 수 있음 → 빠른 주기를 한 번 더 유지
                else:
                    self._interval = REFRESH_IDLE if self._unchanged >= IDLE_AFTER else REFRESH_SEC
        self._next_fetch = time.monotonic() + self._interval
        log.info("next fetch in %ds (%s)", self._interval, "ok" if ok else "backoff")

    def _apply(self, data, errors, err):
        self._fetching = False
        if data:
            self._check_alerts(data)
            self._track_rate(data)
            self.usage.update(data)
            self.last_ok = datetime.now()
            self.error = None
            ok_at = self.state.setdefault("ok_at", {})
            for prov in data:
                ok_at[prov] = time.time()
            self.state["last_usage"] = self.usage
            self._save_state()
        else:
            self.error = err or "조회 실패"
            log.warning("fetch failed: %s", self.error)
        errors = errors or {}
        self.errors = {**errors, **self._gemini_err}
        if "authentication required" in (self.errors.get("codex") or "").lower():
            self._maybe_refresh_codex()
        for prov, msg in errors.items():
            log.info("provider %s: %s", prov, msg[:160])
        self._schedule_next(ok=not (errors or self.error))

    def _track_rate(self, data):
        """5시간 사용률 기록 → 캐릭터 걷는 속도(소진 속도)와 쉬기/잠자기 판정에 사용."""
        now = time.time()
        for prov, u in data.items():
            pct = main_window(u).get("used_percent")
            if pct is None or prov not in self._hist:
                continue
            h = self._hist[prov]
            if h and pct > h[-1][1] + 0.4:
                self._last_rise[prov] = now
            h.append((now, pct))
            del h[:-40]

    def _burn_rate(self, prov):
        """최근 10분 기준 %/분 (리셋으로 줄어든 구간은 0 취급)."""
        h = self._hist.get(prov) or []
        if len(h) < 2:
            return 0.0
        now, last = h[-1]
        base = next((v for t, v in h if now - t <= 600), h[-1][1])
        span = max(60.0, now - next((t for t, v in h if now - t <= 600), now))
        return max(0.0, (last - base) / (span / 60))

    def _pose(self, prov):
        """walk(걷기) / idle(서서 쉬기) / sleep(잠) / down(100% 드러눕기) / stretch(리셋 기지개)"""
        pct = main_window(self.usage.get(prov) or {}).get("used_percent")
        if pct is None:
            return "sleep"
        if pct >= 100:
            return "down"
        if time.time() < self._stretch_until.get(prov, 0):
            return "stretch"
        idle = time.time() - self._last_rise.get(prov, 0)
        if idle > IDLE_SLEEP_SEC:
            return "sleep"
        if idle > IDLE_REST_SEC:
            return "idle"
        return "walk"

    def _maybe_refresh_codex(self):
        """GPT 조회가 인증 거부됐고 토큰이 만료돼 있으면 갱신 시도 (1시간에 한 번). 성공하면 바로 다시 조회."""
        if time.time() - getattr(self, "_codex_refresh_at", 0) < CODEX_REFRESH_MIN_SEC or codex_token_expired() is not True:
            return
        self._codex_refresh_at = time.time()

        def run():
            try:
                ok = refresh_codex_token()
                log.info("codex token refresh: %s", ok)
                if ok:
                    self.after(1500, self.refresh)
            except Exception as ex:  # noqa: BLE001
                log.warning("codex token refresh failed: %s", ex)
        threading.Thread(target=run, daemon=True).start()

    def _check_alerts(self, data):
        """80% 돌파 / 100% 도달 / 리셋을 감지해 배너를 띄운다."""
        names = {k: n for k, n, *_ in PROVIDERS}
        accents = {k: a for k, n, a, *_ in PROVIDERS}
        for prov, u in data.items():
            for wkey, wname in WINDOWS:
                win = u.get(wkey) or {}
                pct, reset = win.get("used_percent"), win.get("resets_at")
                if pct is None:
                    continue
                prev_pct, prev_reset = self._prev.get((prov, wkey), (None, None))
                self._prev[(prov, wkey)] = (pct, reset)
                if prev_pct is None:
                    continue
                label = f"{names.get(prov, prov)} {wname}"
                # 사용률은 창 안에서 줄지 않으므로, 줄었으면 리셋. (Claude는 리셋 후 resets_at이 None이라 시각 비교로는 못 잡음)
                # 알림 피로를 줄이기 위해 80% 경고와 리셋은 5시간 창만, 100% 소진은 두 창 모두.
                if pct < prev_pct - 0.5 and wkey == "primary":
                    self._stretch_until[prov] = time.time() + STRETCH_SEC
                    self._last_rise[prov] = time.time()
                    self._alert(f"{label} 한도가 리셋됐어요 ({int(pct)}%)", C_OK, prov, sound=True)
                elif prev_pct < 100 <= pct:
                    self._alert(f"{label} 한도 소진 · {fmt_remaining(reset)} 리셋", C_BAD, prov, sound=True)
                elif prev_pct < 80 <= pct and wkey == "primary":
                    self._alert(f"{label} 80% 넘었어요 · {fmt_remaining(reset)} 리셋", accents.get(prov, C_WARN), prov)

    # ------------------------------------------------------------ 자동 업데이트
    def check_update(self, manual=False):
        def run():
            try:
                found = check_update()
            except Exception as ex:  # noqa: BLE001
                log.warning("update check failed: %s", ex)
                if manual:
                    self.after(0, lambda: Popup(self, f"업데이트 확인 실패: {str(ex)[:60]}", C_WARN, None))
                return
            self.after(0, self._update_found, found, manual)
        self.state["last_update_check"] = time.time()
        self._save_state()
        threading.Thread(target=run, daemon=True).start()

    def _update_found(self, found, manual):
        if not found:
            if manual:
                Popup(self, f"최신 버전이에요 (v{VERSION})", C_OK, None)
            return
        ver, url = found
        log.info("update available: v%s", ver)
        pend = getattr(self, "_pending_update", None)
        if pend and pend[0] == ver and pend[2].winfo_exists():
            return  # 이미 같은 버전 알림이 떠 있음
        pop = Popup(self, f"새 버전 v{ver} 있어요 · 클릭하면 안내 창이 떠요", C_OK, None,
                    on_click=lambda: self._confirm_update(ver, url), seconds=None)
        self._pending_update = (ver, url, pop)

    def _show_whats_new(self, prev):
        """업데이트 직후: 건너뛴 버전까지 포함해 변경 내용을 알림 → 클릭하면 창으로."""
        self.state["updated_from"] = None
        self._save_state()

        def run():
            try:
                notes = release_notes_between(prev, VERSION)
            except Exception as ex:  # noqa: BLE001
                log.warning("release notes failed: %s", ex)
                notes = []
            self.after(0, lambda: show(notes))

        def show(notes):
            n = len(notes)
            text = f"v{prev} → v{VERSION} 업데이트됨" + (f" · 변경 내용 {n}건, 클릭해서 보기" if n else "")
            Popup(self, text, C_OK, None, on_click=(lambda: self._whats_new_window(prev, notes)) if n else None,
                  seconds=None if n else 15)
        threading.Thread(target=run, daemon=True).start()

    def _whats_new_window(self, prev, notes):
        win = tk.Toplevel(self)
        win.title(f"업데이트 내용 v{prev} → v{VERSION}")
        win.configure(bg=CARD)
        win.attributes("-topmost", True)
        frame = tk.Frame(win, bg=CARD); frame.pack(fill="both", expand=True)
        sb = tk.Scrollbar(frame); sb.pack(side="right", fill="y")
        txt = tk.Text(frame, width=64, height=min(28, 4 + sum(3 + n.count("\n") for _, n in notes)), wrap="word",
                      bg=CARD, fg=INK, font=("Malgun Gothic", 10), relief="flat", padx=14, pady=10, yscrollcommand=sb.set)
        sb.config(command=txt.yview)
        txt.tag_configure("h", font=("Malgun Gothic", 11, "bold"), foreground="#f28c6b", spacing1=8)
        for v, body in notes:
            txt.insert("end", f"v{v}\n", "h")
            txt.insert("end", (body or "(설명 없음)") + "\n\n")
        txt.configure(state="disabled")
        txt.pack(side="left", fill="both", expand=True)
        tk.Button(win, text="닫기", command=win.destroy, bg=BTN_BG, fg=INK, relief="flat", padx=16).pack(pady=(0, 10))
        win.update_idletasks()
        x = self.winfo_x() + 20
        y = self.winfo_y() + (self.winfo_height() if not self.mini else -win.winfo_height() - 20)
        win.geometry(f"+{max(0, x)}+{max(0, y)}")

    # ------------------------------------------------------------ Python 설치본 → exe 전환
    @staticmethod
    def _is_python_install():
        """예전 ZIP 방식(파이썬으로 실행)으로 설치 폴더에 깔린 위젯. 개발 폴더에서 실행 중일 때는 제외."""
        return not FROZEN and APP_DIR.resolve() == INSTALL_DIR.resolve()

    def _offer_exe(self):
        Popup(self, "exe 버전이 나왔어요 · Python 없이 더 안정적 · 클릭해서 바꾸기", C_OK, None,
              on_click=self._confirm_exe, seconds=None)

    def _confirm_exe(self):
        ok = messagebox.askyesno(
            "exe 버전으로 바꾸기",
            "위젯을 Python 없이 도는 exe 버전으로 바꿀까요?\n\n"
            "· 설정(위치·캐릭터 등)과 로그인은 그대로입니다\n"
            "· 설치 창이 뜨면 질문 두 개(GPT 사용 여부, 자동 실행)에 답하면 끝납니다\n"
            "· 지금 위젯은 잠깐 꺼졌다가 exe로 다시 켜집니다", parent=self)
        self._set("exe_offer_done", True)
        if not ok:
            Popup(self, "나중에 바꾸려면: 우클릭 → 설정 → 문제 해결 → exe 버전으로 바꾸기", INK_SOFT, None, seconds=10)
            return
        Popup(self, "exe 버전 내려받는 중… (20MB)", INK_SOFT, None, seconds=30)

        def run():
            try:
                req = urllib.request.Request(UPDATE_API, headers={"User-Agent": f"ai-usage-widget/{VERSION}"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    rel = json.loads(r.read().decode("utf-8"))
                url = next(a["browser_download_url"] for a in rel.get("assets", []) if a.get("name") == EXE_NAME)
                dest = Path(os.environ["TEMP"]) / EXE_NAME
                part = dest.with_suffix(".part")
                req = urllib.request.Request(url, headers={"User-Agent": f"ai-usage-widget/{VERSION}"})
                with urllib.request.urlopen(req, timeout=120) as r, open(part, "wb") as out:
                    shutil.copyfileobj(r, out)
                _retry(lambda: os.replace(part, dest))
                log.info("switching to exe: %s", dest)
                # 설치 창이 이 파이썬 위젯을 끄고 exe를 설치 폴더에 넣은 뒤 exe 위젯을 켠다
                subprocess.Popen([str(dest)], creationflags=0x00000008 | 0x00000200, close_fds=True)
            except StopIteration:
                self.after(0, lambda: Popup(self, "릴리즈에 exe 파일이 없습니다. 잠시 뒤 다시 시도하세요", C_WARN, None))
            except Exception as ex:  # noqa: BLE001
                log.exception("switch to exe failed")
                self.after(0, lambda: Popup(self, f"exe 내려받기 실패: {str(ex)[:50]}", C_BAD, None))
        threading.Thread(target=run, daemon=True).start()

    def _confirm_update(self, ver, url):
        ok = messagebox.askyesno("업데이트", f"v{ver}으로 업데이트할까요?\n\n내려받아 파일을 교체하고 위젯이 3초 뒤 자동으로 다시 켜집니다.\n설정과 위치는 그대로 유지됩니다.", parent=self)
        if ok:
            self._do_update(ver, url)

    def _do_update(self, ver, url):
        Popup(self, f"v{ver} 내려받는 중…", INK_SOFT, None, seconds=30)

        def run():
            try:
                apply_update(url, APP_DIR)
                self.after(0, self._restart_after_update, ver)
            except Exception as ex:  # noqa: BLE001
                log.exception("update failed")
                self.after(0, lambda: Popup(self, f"업데이트 실패: {str(ex)[:60]}", C_BAD, None))
        threading.Thread(target=run, daemon=True).start()

    def _restart_after_update(self, ver):
        log.info("updated to v%s, restarting", ver)
        self.state["updated_from"] = VERSION      # 다음 시작 때 변경 내용을 보여주기 위해
        self._save_state()
        # 콘솔 없는 프로세스에서 cmd/timeout은 신뢰할 수 없으므로, 파이썬 헬퍼가 3초 기다렸다가
        # (현재 프로세스가 끝나 뮤텍스가 풀린 뒤) 새 버전을 띄운다.
        flags = subprocess.CREATE_NO_WINDOW | 0x00000008 | 0x00000200   # 창 없음 | DETACHED | 새 그룹
        if FROZEN:
            # 새 exe가 이 프로세스의 임시 압축 해제 폴더(곧 지워짐)를 물려받지 않게 환경을 초기화 (PyInstaller 6.9+)
            env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
            subprocess.Popen([str(APP_DIR / EXE_NAME), "--restart"], creationflags=flags, close_fds=True, env=env)
            self.destroy()
            return
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        if exe.name.lower() == "python.exe" and pyw.exists():
            exe = pyw
        script = str(Path(__file__).resolve())
        helper = ("import time, subprocess, sys; time.sleep(3); "
                  f"subprocess.Popen([sys.executable, r'{script}'], close_fds=True)")
        subprocess.Popen([str(exe), "-c", helper], creationflags=flags, close_fds=True)
        self.destroy()

    def _alert(self, text, color, prov=None, sound=False):
        self.banner = (text, color, time.monotonic() + BANNER_SEC)
        log.info("alert: %s", text)
        if self.state.get("popup", True):
            try:
                Popup(self, text, color, prov)
            except Exception:  # noqa: BLE001
                log.exception("popup failed")
        if self.state.get("toast", False) and not TOAST_PS1.exists():
            try:
                TOAST_PS1.write_text(TOAST_SRC, encoding="utf-8-sig")
            except OSError:
                pass
        if self.state.get("toast", False) and TOAST_PS1.exists():
            notify_windows("AI 사용량 위젯", text)
        if sound and self.state.get("sound", True):
            try:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ 루프
    def _tick(self):
        try:
            self._ticks += 1
            if time.monotonic() >= self._next_fetch:
                self._next_fetch = time.monotonic() + BACKOFF_MAX  # 응답 전 중복 방지, _apply에서 재설정
                self.refresh()
            if self._ticks % 2 == 0:
                self._update_click_through()
            if self._ticks % 10 == 0:
                self._check_fullscreen()
                if QUIT_FLAG.exists():
                    try:
                        QUIT_FLAG.unlink()
                    except OSError:
                        pass
                    log.info("quit requested")
                    self.destroy()
                    return
                if SHOW_FLAG.exists():
                    try:
                        SHOW_FLAG.unlink()
                    except OSError:
                        pass
                    self._show_self()
                if (self._ticks >= 300 and self.state.get("auto_update", True)
                        and time.time() - self.state.get("last_update_check", 0) > UPDATE_CHECK_SEC):
                    self.check_update()
                if self.mini and not self._hidden and not self._drag:
                    self._apply_geometry()
                if self._ticks % 100 == 0 and self.state.get("theme", "auto") == "auto":
                    self._refresh_theme()
                if self.state.get("hover_dim", False):
                    self._check_hover()
            if self.banner and time.monotonic() > self.banner[2]:
                self.banner = None
            self._advance_cats()
            if not self._hidden:
                self.draw()
        except Exception:  # noqa: BLE001  루프가 죽어 위젯이 멈추는 일 방지
            log.exception("tick failed")
        finally:
            self.after(ANIM_MS, self._tick)

    def _hwnd(self):
        return _user32.GetAncestor(self.winfo_id(), 2)  # GA_ROOT

    def _update_click_through(self):
        want = (self.state.get("click_through", False)
                and not desktop_is_foreground(self._hwnd())
                and not ctrl_down())
        changed = set_click_through(self._hwnd(), want)
        if changed or want != getattr(self, "_ct_now", None):
            self._ct_now = want
            self._base_key = None  # 상태 표시 갱신

    def _show_self(self):
        """바로가기를 다시 눌렀을 때: 숨겨져 있으면 보이고, 화면 밖이면 안으로, 맨 앞으로."""
        if self._hidden:
            self._hidden = False
            self.deiconify()
            self.overrideredirect(True)
        if not self.mini:
            x, y = clamp_to_screen(self.state.get("x", 12), self.state.get("y", 12), self.winfo_width(), self.winfo_height())
            self.state["x"], self.state["y"] = x, y
        self._apply_geometry()
        self.attributes("-topmost", True)
        self.lift()
        if not self.state.get("topmost", True):
            self.attributes("-topmost", False)
        Popup(self, "위젯은 여기 있어요 · 끄려면 우클릭 → 종료", INK_SOFT, None, seconds=6)

    def _watch_cover(self):
        """작업표시줄에 붙은 미니 위젯이 작업표시줄에 덮이면 즉시 다시 올린다.
        _tick(1초)만으로는 최대 1초간 가려져 깜빡이는 것처럼 보인다."""
        try:
            if (self.mini and not self._hidden and self.state.get("topmost", True)
                    and taskbar_is_above(self._hwnd())):
                # 마지막에 눌린 게 옆 위젯이면 그 창 "바로 아래"로 올라간다.
                # 작업표시줄보다는 위로 오면서 그 위젯을 가리지는 않는다.
                _user32.SetWindowPos(self._hwnd(), place_target(self._hwnd()), 0, 0, 0, 0, SWP_QUIET)
        except Exception:  # noqa: BLE001
            pass
        self.after(COVER_MS, self._watch_cover)

    def _check_fullscreen(self):
        want_hide = self.state.get("hide_fullscreen", True) and foreground_is_fullscreen(self._hwnd())
        if want_hide and not self._hidden:
            self._hidden = True
            self.withdraw()
        elif not want_hide and self._hidden:
            self._hidden = False
            self.deiconify()
            self.overrideredirect(True)
            self.attributes("-topmost", self.state.get("topmost", True))

    def _advance_cats(self):
        """걷는 속도 = 소진 속도. 0%/분: 느긋(0.5s/프레임) … 2%/분 이상: 전력(0.08s)."""
        now = time.monotonic()
        for key, *_ in PROVIDERS:
            a = self._anim[key]
            pose = self._pose(key)
            if pose == "stretch":
                a["frame"] = int(now * 2) % 2          # 0.5초마다 쭉-움츠림
                continue
            if pose != "walk":
                a["frame"] = 0
                continue
            rate = min(2.0, self._burn_rate(key))
            interval = 0.5 - rate * 0.21
            if now >= a["next"]:
                a["frame"] = (a["frame"] + 1) % len(CAT_LEGS)
                a["next"] = now + interval

    # ------------------------------------------------------------ 그리기
    def _is_stale(self, prov):
        """마지막 성공이 STALE_AFTER_SEC보다 오래됐을 때만 회색 처리."""
        ok = (self.state.get("ok_at") or {}).get(prov)
        return ok is None or (time.time() - ok) > STALE_AFTER_SEC

    def _fail_note(self):
        """조회 실패 중인 제공자를 상태줄 문구로 (값은 그대로 컬러 표시)."""
        names = {k: n for k, n, *_ in PROVIDERS}
        failed = [k for k in names if k in self.errors or (self.error is not None and k != "gemini")]
        if not failed:
            return None
        ok_at = self.state.get("ok_at") or {}
        parts = []
        for k in failed:
            err = (self.errors.get(k) or self.error or "").lower()
            if k == "codex" and "authentication required" in err and codex_token_expired():
                parts.append("GPT 토큰 갱신 중")   # 10일 만료 → 위젯이 자동 갱신
                continue
            if k == "gemini" and ("authentication" in err or "not signed in" in err or "not logged in" in err):
                parts.append("Gemini 로그인 필요 · 터미널에서 agy login")
                continue
            if "expired" in err or "re-authenticate" in err or "credentials is off" in err or "not logged in" in err:
                parts.append(f"{names.get(k, k)} 재로그인 필요 · 우클릭 → 설정 → 문제 해결")
                continue
            t = ok_at.get(k)
            if t:
                parts.append(f"{names.get(k, k)} 조회 실패 · {datetime.fromtimestamp(t).strftime('%H:%M')} 값 유지")
            else:
                parts.append(f"{names.get(k, k)} 조회 실패 · 우클릭 → 설정 → 문제 해결 → 점검")
        return " · ".join(parts)

    def _status(self):
        if self.banner:
            return self.banner[0], self.banner[1], True
        note = self._fail_note()
        if note:
            return note, INK_SOFT, False
        if self.last_ok:
            ct = " · 클릭 통과 중" if getattr(self, "_ct_now", False) else ""
            age_min = int((datetime.now() - self.last_ok).total_seconds() // 60)
            if age_min >= STALE_WARN_MIN:   # 오래된 값은 숨기지 않고 드러냄
                return f"{age_min}분 전 값{ct}", C_WARN, False
            fast = " · 1분 갱신" if self._interval == REFRESH_FAST else ""   # 폰트에 없는 기호(⚡) 대신 글자
            return f"갱신 {self.last_ok.strftime('%H:%M')}{fast}{ct}", INK_SOFT, False
        if self._boot_wait and time.monotonic() < self._next_fetch and not self.last_ok:
            left = int(self._next_fetch - time.monotonic())
            return f"부팅 후 대기 중 · {left}초 뒤 조회", INK_SOFT, False
        return "불러오는 중…", INK_SOFT, False

    def _base_key_now(self):
        """카드 본체를 다시 그려야 하는지 판단하는 키 (값·문구가 바뀔 때만 재렌더)."""
        parts = []
        for key, *_ in PROVIDERS:
            u = self.usage.get(key) or {}
            for wkey, _ in WINDOWS:
                win = u.get(wkey) or {}
                parts.append((win.get("used_percent"), fmt_remaining(win.get("resets_at"), win.get("used_percent"))))
            fb = extra_window(u, "fable")
            parts.append((fb.get("used_percent"), u.get("login_method"), self._is_stale(key)))
        parts.append(self._status()[:2])
        parts.append((tuple(sorted(self.errors)), self.error, self.state.get("pace", False), self.state.get("mini_reset", True), self.state.get("remain", False), tuple(self.state.get(k, False) for k in HIDE5_KEY.values()), getattr(self, "_ct_now", False), self.char, THEME_NOW))
        return tuple(parts)

    def draw(self):
        key = (self._base_key_now(), self.mini, self.k)
        if key != self._base_key:
            self._base = self._render_mini() if self.mini else self._render_base()
            self._base_key = key
        # 고양이 프레임/z 위치가 안 바뀌었으면 화면 갱신 생략 (CPU 절약)
        cat_key = tuple((k, self._anim[k]["frame"], (self._ticks // 6) % 3, self._pose(k)) for k, *_ in PROVIDERS)
        frame_key = (key, cat_key)
        if frame_key == self._last_frame_key:
            return
        self._last_frame_key = frame_key

        out = self._base.copy()
        for i, (pkey, name, accent, body, mark) in enumerate(PROVIDERS):
            pose = self._pose(pkey)
            fi = self._anim[pkey]["frame"]
            k = self.k
            if self.mini:
                self._char(out, round((8 + i * MINI_SEC_W) * k), round(8 * k), fi, pkey, body, mark, pose, kind="head", scale=k)
            else:
                ox = 10 + i * SEC_W
                self._char(out, round((ox - 2) * k), round(8 * k), fi, pkey, body, mark, pose, kind="body", scale=0.85 * k)
        if os.environ.get("WIDGET_SNAP"):
            out.save(os.environ["WIDGET_SNAP"])
        self._photo = ImageTk.PhotoImage(out)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self._photo, anchor="nw")

    def _render_mini(self):
        """작업표시줄용 알약: [고양이] 5h% · 7d%  |  [고양이] 5h% · 7d%"""
        S = SS
        img = Image.new("RGB", (MINI_W * S, MINI_H * S), CARD)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, MINI_W * S - 1, MINI_H * S - 1), radius=(MINI_H // 2) * S,
                            outline=CARD_EDGE, width=2 * S)
        self._buttons = {}
        self._tips = []
        half = MINI_SEC_W
        for i, (key, name, accent, body, mark) in enumerate(PROVIDERS):
            ox = 8 + i * half
            u = self.usage.get(key) or {}
            wins = shown_windows(u, self.state.get(HIDE5_KEY.get(key, ""), False))
            fb = extra_window(u, "fable")
            if len(wins) == 1 and fb.get("used_percent") is not None:
                u = dict(u, fable=fb)                     # 5시간을 숨겨 빈 자리에 Fable 주간 (F)
                wins = wins + [("fable", "Fable 주간")]
            resets = [f"{lbl} 리셋: {fmt_remaining((u.get(k) or {}).get('resets_at'), (u.get(k) or {}).get('used_percent')) or '–'}"
                      for k, lbl in wins]
            self._tips.append((i * half, 0, (i + 1) * half, MINI_H, f"{name}\n" + "\n".join(resets) + "\n\n" + TIPS["mini"]))
            stale = self._is_stale(key)
            pcts = [(u.get(k) or {}).get("used_percent") for k, _ in wins]
            x = ox + (30 if self.char != "none" else 4)
            d.text((x * S, 4 * S), name, font=self.f_tiny, fill=accent)           # 서비스 라벨 (윗줄)
            worst = max([v for v in pcts if v is not None], default=None)        # 상태 점: 5h/7d 중 나쁜 쪽 색
            dx = x + d.textlength(name, font=self.f_tiny) / S + 4
            d.ellipse(((dx) * S, 8 * S, (dx + 5) * S, 13 * S), fill=C_STALE if (stale or worst is None) else pct_color(worst))
            left = self.state.get("mini_reset", True) and fmt_short((u.get(wins[0][0]) or {}).get("resets_at"))   # 첫 창(보통 5시간) 리셋까지 (윗줄 오른쪽)
            if left:
                rx = min(ox + half - 12, MINI_W - 16)   # 마지막 칸은 둥근 모서리를 피한다
                d.text((rx * S, 4 * S), left, font=self.f_tiny, fill=INK_SOFT, anchor="ra")
            for n, ((wkey, _), pct) in enumerate(zip(wins, pcts)):
                lbl, t = {"primary": "5h", "secondary": "7d", "fable": "F"}[wkey], self._pct_txt(pct)
                d.text((x * S, (MINI_NUM_Y + 1) * S), lbl, font=self.f_tiny, fill=INK_SOFT, anchor="lm")
                x += d.textlength(lbl, font=self.f_tiny) / S + 2
                f = self.f_small if n else (self.f_num_s if len(t) >= 4 else self.f_num)   # 첫 창만 크게, 100%는 한 단계 작게
                d.text((x * S, MINI_NUM_Y * S), t, font=f, fill=(C_STALE if stale else pct_color(pct)), anchor="lm")
                x += d.textlength(t, font=f) / S + 5
            if i < len(PROVIDERS) - 1:
                lx = (ox + half - 6) * S
                d.line((lx, 9 * S, lx, (MINI_H - 9) * S), fill=TRACK, width=2 * S)
        return finish_card(img, MINI_W, MINI_H, MINI_H // 2, self.k)

    def _render_base(self):
        S = SS
        img = Image.new("RGB", (W * S, H * S), CARD)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, W * S - 1, H * S - 1), radius=RADIUS * S, outline=CARD_EDGE, width=2 * S)

        self._buttons = {}
        tips = []
        half = SEC_W
        title_end = 0
        for i, (key, name, accent, body, mark) in enumerate(PROVIDERS):
            ox = 10 + i * half
            u = self.usage.get(key) or {}
            stale = self._is_stale(key)

            tx = ox + (40 if self.char != "none" else 4)
            d.text((tx * S, 4 * S), name, font=self.f_title, fill=accent)
            title_end = tx + d.textlength(name, font=self.f_title) / S
            tips.append((ox, 2, tx + 90, 40, TIPS.get(f"title_{key}") or TIPS["title"].format(name=name)))
            sub = "오래된 값 (1시간 이상 조회 실패)" if stale and u else (u.get("login_method") or "")
            d.text((tx * S, 29 * S), sub, font=self.f_tiny, fill=C_WARN if stale and u else INK_SOFT)

            # 추가 창 (Claude: Fable 전용 주간) - 작은 막대
            fb = extra_window(u, "fable")
            wins = shown_windows(u, self.state.get(HIDE5_KEY.get(key, ""), False))
            if len(wins) == 1 and fb.get("used_percent") is not None:
                wins = wins + [("fable", "Fable 주간")]   # 5시간 칸을 숨겨 비었으면 Fable을 도넛으로 (작은 막대 대신)
            elif fb.get("used_percent") is not None:
                fp = fb["used_percent"]
                bx0, bx1, by = ox + 146, ox + half - 30, 49
                d.text((tx * S, (by - 5) * S), f"Fable 주간 {self._pct_txt(fp)}", font=self.f_tiny, fill=INK_SOFT)
                tips.append((tx, by - 7, bx1, by + 8, TIPS["fable"]))
                d.rounded_rectangle((bx0 * S, by * S, bx1 * S, (by + 4) * S), radius=2 * S, fill=TRACK)
                fx = bx0 + (bx1 - bx0) * min(fp, 100) / 100
                if fx > bx0 + 2:
                    d.rounded_rectangle((bx0 * S, by * S, fx * S, (by + 4) * S), radius=2 * S,
                                        fill=C_STALE if stale else pct_color(fp))

            for j, (wkey, wname) in enumerate(wins):
                win = fb if wkey == "fable" else (u.get(wkey) or {})
                gx, gy = ox + j * 138, 62
                self._gauge(d, gx, gy, win.get("used_percent"), stale, elapsed=window_elapsed(win))
                tips.append((gx, gy, gx + GAUGE + 100, gy + 40, TIPS[wkey]))
                d.text(((gx + GAUGE + 6) * S, (gy + 9) * S), wname + (" 남음" if self.state.get("remain") else ""), font=self.f_small, fill=INK)
                d.text(((gx + GAUGE + 6) * S, (gy + 27) * S), fmt_remaining(win.get("resets_at"), win.get("used_percent")),
                       font=self.f_tiny, fill=INK_SOFT)
                if self.state.get("pace", False) and not stale:
                    hint = pace_hint(u, wkey)
                    if hint:
                        d.ellipse(((gx + GAUGE + 7) * S, (gy + 48) * S, (gx + GAUGE + 12) * S, (gy + 53) * S), fill=hint[1])
                        d.text(((gx + GAUGE + 15) * S, (gy + 43) * S), hint[0], font=self.f_tiny, fill=hint[1])
                        tips.append((gx + GAUGE + 4, gy + 41, gx + GAUGE + 100, gy + 56, TIPS["pace"]))

            if i < len(PROVIDERS) - 1:
                lx = (ox + half - 6) * S
                d.line((lx, 12 * S, lx, (H - 12) * S), fill=TRACK, width=2 * S)

        # 상태 / 알림 배너 (우상단, 버튼 왼쪽). 마지막 제목을 침범하지 않도록 폭 제한
        msg, col, is_banner = self._status()
        rx, cy = W - 56, 14
        max_w = max(60, rx - title_end - 12)
        if d.textlength(msg, font=self.f_tiny) / S > max_w:
            while msg and d.textlength(msg + "…", font=self.f_tiny) / S > max_w:
                msg = msg[:-1]
            msg = msg.rstrip(" ·") + "…"
        tips.append((rx - max_w, cy - 9, rx, cy + 9, TIPS["status"]))
        if is_banner:
            tw = d.textlength(msg, font=self.f_tiny)
            d.rounded_rectangle((rx * S - tw - 12 * S, (cy - 8) * S, rx * S, (cy + 8) * S), radius=6 * S, fill=col)
            d.text(((rx - 6) * S, cy * S), msg, font=self.f_tiny, fill="#ffffff", anchor="rm")
        else:
            d.text((rx * S, cy * S), msg, font=self.f_tiny, fill=col, anchor="rm")

        # 버튼 (↻, ✕)
        for label, bx in (("refresh", W - 38), ("close", W - 18)):
            r, cx, cy = 7, bx, 14
            d.ellipse(((cx - r) * S, (cy - r) * S, (cx + r) * S, (cy + r) * S), fill=BTN_BG)
            if label == "refresh":
                d.text((cx * S, cy * S), "↻", font=self.f_btn, fill=INK_SOFT, anchor="mm")
            else:
                a = 2.8
                d.line(((cx - a) * S, (cy - a) * S, (cx + a) * S, (cy + a) * S), fill=INK_SOFT, width=2 * S)
                d.line(((cx - a) * S, (cy + a) * S, (cx + a) * S, (cy - a) * S), fill=INK_SOFT, width=2 * S)
            self._buttons[label] = (cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2)

        self._tips = tips
        return finish_card(img, W, H, RADIUS, self.k)

    def _pct_txt(self, pct):
        """퍼센트 숫자 문구. '남은 %' 설정이면 100-사용률 (색·도넛은 그대로 사용률 기준)."""
        if pct is None:
            return "–"
        return f"{int(round(100 - pct if self.state.get('remain') else pct))}%"

    def _gauge(self, d, x, y, pct, stale, elapsed=None):
        """도넛. elapsed(0~1)가 있으면 안쪽에 얇은 '시간 경과' 링을 그린다 (사용률보다 시간이 많이 지났으면 여유)."""
        S = SS
        R = GAUGE * S / 2
        w = RING_W * S
        cx, cy = x * S + R, y * S + R
        outer = (cx - R, cy - R, cx + R, cy + R)
        inner = (cx - R + w, cy - R + w, cx + R - w, cy + R - w)
        d.ellipse(outer, fill=TRACK)
        remain = self.state.get("remain")   # 남은 % 모드: 도넛·시간 링 모두 남은 만큼 (점점 줄어듦). 색은 사용률 기준
        if pct is not None:
            col = C_STALE if stale else pct_color(pct)
            sweep = max(1, min(359.9, (100 - pct if remain else pct) * 3.6))
            d.pieslice(outer, -90, -90 + sweep, fill=col)
            rm = R - w / 2
            for ang in (-90, -90 + sweep):
                a = math.radians(ang)
                px, py = cx + rm * math.cos(a), cy + rm * math.sin(a)
                d.ellipse((px - w / 2, py - w / 2, px + w / 2, py + w / 2), fill=col)
        txt = self._pct_txt(pct)
        d.ellipse(inner, fill=CARD)
        if elapsed is not None and not stale:
            tw = TIME_RING_W * S
            ring = inner   # 링 두께는 안쪽으로 들어가므로 bbox=inner면 가장자리에 붙음 (숫자와 간격 확보)
            d.arc(ring, -90, -90 + max(1, min(359.9, (1 - elapsed if remain else elapsed) * 360)), fill=C_STALE, width=tw)
        f = self.f_num_s if len(txt) >= 4 else self.f_num
        d.text((cx, cy), txt, font=f, fill=INK_SOFT if stale else INK, anchor="mm")

    def _char(self, img, x, y, fi, prov, body, mark, pose, kind="body", scale=1.0):
        """캐릭터 스타일에 따라 img(PIL RGB)에 캐릭터를 그린다. kind: body(전신) / head(얼굴).
        pose: walk / idle / sleep(눈 감고 z) / down(100%: 눈 감고 드러누움) / stretch(리셋: 위아래로 쭉)"""
        style = self.char
        if style == "none":
            return
        sleeping = pose in ("sleep", "down")
        if style == "pixel":
            d = ImageDraw.Draw(img)
            if kind == "head":
                self._cat_head(d, x, y, fi, body, mark, sleeping, px=max(1, int(round(CAT_PX_MINI * scale))))
            else:
                self._cat(d, x, y + 2, fi, body, mark, sleeping, px=max(1, int(round(CAT_PX * scale))))
            return
        sb, sm, blush = SMOOTH_COLORS.get(style, SMOOTH_COLORS["smooth"]).get(prov, (body, mark, "#ffb7c5"))
        size = (int(44 * scale), int(34 * scale)) if kind == "body" else (int(22 * scale), int(24 * scale))
        sprite = custom_sprite(kind, "sleep" if sleeping else fi, size) if style == "custom" else None
        if sprite is None and style == "dog":
            sprite = self._smooth_dog(fi, sb, sm, blush, sleeping, kind, scale)
        elif style == "rabbit":
            sprite = self._smooth_rabbit(fi, sb, sm, blush, sleeping, kind, scale)
        elif style == "blob":
            sprite = self._smooth_blob(fi, sb, sm, blush, sleeping, kind, scale)
        elif sprite is None:     # 고양이들 (내 캐릭터 그림이 없을 때도)
            sprite = self._smooth_cat(fi, sb, sm, blush, sleeping, kind, scale, patches=(style == "calico"),
                                      eye="#ffd76a" if style == "black" else None)
        if pose == "down":       # 한도 소진: 옆으로 드러눕기
            sprite = sprite.rotate(90, expand=True, resample=Image.BICUBIC)
            y = y + (sprite.height - sprite.width) // 2 if kind == "head" else y + 4
        elif pose == "stretch":  # 리셋: 기지개 (위로 쭉)
            if fi == 1:
                nh = int(sprite.height * 1.18)
                sprite = sprite.resize((sprite.width, nh), Image.LANCZOS)
                y -= nh - int(nh / 1.18)
        img.paste(sprite, (x, y), sprite)
        if pose == "sleep":
            d = ImageDraw.Draw(img)
            phase = (self._ticks // 6) % 3
            zx = x + sprite.width - 10 if kind == "body" else x + sprite.width // 2
            d.text((zx, y - 8 + phase * 2), "z", font=self.f_z, fill=INK_SOFT)

    @staticmethod
    def _sprite_canvas(kind, scale):
        """캐릭터 스프라이트 공통: (RGBA 캔버스, 그리기 객체, 논리px→렌더px 배율, 결과 크기)."""
        U = 4
        w, h = (int(22 * scale), int(24 * scale)) if kind == "head" else (int(44 * scale), int(34 * scale))
        img = Image.new("RGBA", (w * U, h * U), (0, 0, 0, 0))
        return img, ImageDraw.Draw(img), scale * U, (w, h)

    def _face(self, d, k, hx, hy, r, mark, blush, sleeping, dark="#3a3230", nose="cat", whiskers=True):
        """공통 얼굴: 볼터치·눈·코·입(·수염). hx,hy 머리 중심, r 반지름 (논리 px)."""
        def E(x0, y0, x1, y1, fill):
            d.ellipse((x0 * k, y0 * k, x1 * k, y1 * k), fill=fill)
        E(hx - 7, hy + 1.5, hx - 4, hy + 4, blush)
        E(hx + 4, hy + 1.5, hx + 7, hy + 4, blush)
        for ex in (hx - 3.5, hx + 3.5):
            if sleeping:
                d.arc(((ex - 1.8) * k, (hy - 2) * k, (ex + 1.8) * k, (hy + 1) * k), 20, 160, fill=dark, width=int(1.2 * k))
            else:
                E(ex - 1.3, hy - 1.6, ex + 1.3, hy + 1.0, dark)
        if nose == "dog":
            E(hx - 1.8, hy + 1.2, hx + 1.8, hy + 3.6, dark)
            d.arc(((hx - 3) * k, (hy + 2.6) * k, hx * k, (hy + 5.6) * k), 0, 180, fill=dark, width=int(0.9 * k))
            d.arc((hx * k, (hy + 2.6) * k, (hx + 3) * k, (hy + 5.6) * k), 0, 180, fill=dark, width=int(0.9 * k))
            if not sleeping:
                E(hx - 1.2, hy + 4.2, hx + 1.2, hy + 6.6, "#f08a9a")   # 혀
        elif nose == "rabbit":
            d.polygon([((hx - 1.2) * k, (hy + 1.8) * k), ((hx + 1.2) * k, (hy + 1.8) * k), (hx * k, (hy + 3.2) * k)], fill="#e58aa0")
            d.line((hx * k, (hy + 3.2) * k, hx * k, (hy + 4.4) * k), fill=dark, width=int(0.8 * k))
            d.arc(((hx - 2.6) * k, (hy + 3) * k, hx * k, (hy + 5.6) * k), 0, 180, fill=dark, width=int(0.8 * k))
            d.arc((hx * k, (hy + 3) * k, (hx + 2.6) * k, (hy + 5.6) * k), 0, 180, fill=dark, width=int(0.8 * k))
        elif nose == "blob":
            d.arc(((hx - 2) * k, (hy + 1.5) * k, (hx + 2) * k, (hy + 4.5) * k), 10, 170, fill=dark, width=int(1.0 * k))
        else:
            d.polygon([((hx - 1) * k, (hy + 2) * k), ((hx + 1) * k, (hy + 2) * k), (hx * k, (hy + 3.2) * k)], fill=dark)
            d.arc(((hx - 3) * k, (hy + 2) * k, hx * k, (hy + 5) * k), 0, 180, fill=dark, width=int(0.9 * k))
            d.arc((hx * k, (hy + 2) * k, (hx + 3) * k, (hy + 5) * k), 0, 180, fill=dark, width=int(0.9 * k))
        if whiskers:
            for sgn in (-1, 1):
                for dy in (-0.5, 1.5):
                    d.line(((hx + sgn * 8) * k, (hy + 2 + dy) * k, (hx + sgn * 12) * k, (hy + 1.5 + dy * 1.6) * k), fill=mark, width=int(0.8 * k))

    def _smooth_dog(self, fi, body, mark, blush, sleeping, kind, scale):
        """강아지: 늘어진 귀, 주둥이 밝은 무늬, 짧은 꼬리 흔들기."""
        img, d, k, size = self._sprite_canvas(kind, scale)
        def E(x0, y0, x1, y1, fill):
            d.ellipse((x0 * k, y0 * k, x1 * k, y1 * k), fill=fill)
        bounce = 0 if sleeping else [0, -1, -2, -1][fi]
        wag = 0 if sleeping else [0, 2, 0, -2][fi]
        stride = 0 if sleeping else [0, 3, 0, -3][fi]   # 걸음: 발이 앞뒤로
        if kind == "body":
            by = 18 + bounce
            E(11, by, 35, by + 15, body)
            d.arc(((6 + wag) * k, (by - 5) * k, (16 + wag) * k, (by + 6) * k), 150, 300, fill=mark, width=int(2.6 * k))  # 꼬리 위로 말림
            if not sleeping:
                for n, px_ in enumerate((15, 21, 27)):
                    sx = stride if n % 2 == 0 else -stride
                    E(px_ + sx, by + 13, px_ + sx + 5, by + 17, body)
            hx, hy, r = 22, 14 + bounce, 10
        else:
            hx, hy, r = 11, 14 + (0 if sleeping else bounce // 2), 10
        E(hx - r, hy - r, hx + r, hy + r, body)
        for sgn in (-1, 1):  # 늘어진 귀
            ex = hx + sgn * 8.5
            E(ex - 3.2, hy - 7, ex + 3.2, hy + 5, mark)
        E(hx - 4.5, hy + 0.5, hx + 4.5, hy + 6.5, "#fff3e6")   # 주둥이
        E(hx - 3, hy - r + 0.5, hx + 3, hy - r + 5, mark)       # 이마 점무늬
        self._face(d, k, hx, hy, r, mark, blush, sleeping, nose="dog", whiskers=False)
        return img.resize(size, Image.LANCZOS)

    def _smooth_rabbit(self, fi, body, mark, blush, sleeping, kind, scale):
        """토끼: 긴 귀(걸을 때 살짝 흔들림), 동그란 꼬리 솜, 큰 점프."""
        img, d, k, size = self._sprite_canvas(kind, scale)
        def E(x0, y0, x1, y1, fill):
            d.ellipse((x0 * k, y0 * k, x1 * k, y1 * k), fill=fill)
        bounce = 0 if sleeping else [0, -2, -3, -1][fi]
        tilt = 0 if sleeping else [0, 1, 0, -1][fi]
        stride = 0 if sleeping else [0, 3, 0, -3][fi]   # 걸음: 발이 앞뒤로

        if kind == "body":
            by = 20 + bounce
            E(12, by, 34, by + 14, body)
            E(7, by + 5, 13, by + 11, "#ffffff")                    # 꼬리 솜
            if not sleeping:
                for n, px_ in enumerate((15, 21, 27)):
                    sx = stride if n % 2 == 0 else -stride
                    E(px_ + sx, by + 12, px_ + sx + 5, by + 16, body)
            hx, hy, r, el = 23, 20 + bounce, 9, 11
        else:
            hx, hy, r, el = 11, 17 + (0 if sleeping else bounce // 2), 8, 9
        for sgn in (-1, 1):  # 귀 (캔버스 위 경계 안에서)
            ex = hx + sgn * 4.5 + tilt * sgn * 0.5
            top = max(0.5, hy - r - el)
            d.ellipse(((ex - 2.6) * k, top * k, (ex + 2.6) * k, (hy - r + 3) * k), fill=body)
            d.ellipse(((ex - 1.3) * k, (top + 2) * k, (ex + 1.3) * k, (hy - r + 1) * k), fill=blush)
        E(hx - r, hy - r, hx + r, hy + r, body)
        self._face(d, k, hx, hy, r, mark, blush, sleeping, nose="rabbit", whiskers=True)
        return img.resize(size, Image.LANCZOS)

    def _smooth_blob(self, fi, body, mark, blush, sleeping, kind, scale):
        """젤리(슬라임): 출렁이는 둥근 덩어리, 하이라이트."""
        img, d, k, size = self._sprite_canvas(kind, scale)
        def E(x0, y0, x1, y1, fill):
            d.ellipse((x0 * k, y0 * k, x1 * k, y1 * k), fill=fill)
        sq = 0 if sleeping else [0, 1.5, 0, -1][fi]   # 눌림(넓어짐)
        if kind == "body":
            cx, top, bot = 22, 8 - sq * 0.6, 32
            hw = 15 + sq
            d.rounded_rectangle(((cx - hw) * k, top * k, (cx + hw) * k, bot * k), radius=int(13 * k), fill=body)
            E(cx - hw, bot - 10, cx + hw, bot, body)
            hx, hy = cx, 19 - sq * 0.3
        else:
            cx, top, bot, hw = 11, 3 - sq * 0.4, 23, 10 + sq * 0.6
            d.rounded_rectangle(((cx - hw) * k, top * k, (cx + hw) * k, bot * k), radius=int(9 * k), fill=body)
            hx, hy = cx, 14
        E(hx - 8.5, hy - 9, hx - 3.5, hy - 5.5, "#ffffff")    # 하이라이트
        E(hx + 5, hy + 5, hx + 8, hy + 7.5, mark)             # 작은 점
        self._face(d, k, hx, hy, 9, mark, blush, sleeping, nose="blob", whiskers=False)
        return img.resize(size, Image.LANCZOS)

    def _smooth_cat(self, fi, body, mark, blush, sleeping, kind, scale, patches=False, eye=None):
        """둥근 도형으로 그린 고양이. 4배 슈퍼샘플링 후 축소해 매끈하게. RGBA 반환. patches: 삼색 무늬."""
        U = 4
        if kind == "head":
            w, h = int(22 * scale), int(24 * scale)
        else:
            w, h = int(44 * scale), int(34 * scale)
        img = Image.new("RGBA", (w * U, h * U), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        k = scale * U               # 논리 px -> 렌더 px
        dark = "#3a3230"
        eye_c = eye or dark
        face_c = "#e9dcd3" if eye else dark     # 검은 고양이는 코·입을 밝게
        bounce = 0 if sleeping else [0, -1, -2, -1][fi]
        wag = 0 if sleeping else [0, 1, 0, -1][fi]
        stride = 0 if sleeping else [0, 3, 0, -3][fi]   # 걸음: 발이 앞뒤로

        def E(x0, y0, x1, y1, fill, outline=None, width=0):
            d.ellipse((x0 * k, y0 * k, x1 * k, y1 * k), fill=fill, outline=outline, width=int(width * k))

        if kind == "body":
            # 몸통 (뒤), 꼬리(왼쪽으로 말림), 머리
            by = 18 + bounce
            E(11, by, 35, by + 15, body)                                           # 몸
            d.arc(((2 - wag) * k, (by - 6) * k, (16 - wag) * k, (by + 10) * k), 180, 330, fill=mark, width=int(2.4 * k))  # 꼬리
            if not sleeping:                                                       # 발
                for n, px_ in enumerate((15, 21, 27)):
                    sx = stride if n % 2 == 0 else -stride
                    E(px_ + sx, by + 13, px_ + sx + 5, by + 17, body)
            hx, hy = 22, 14 + bounce                                              # 머리 중심
            r = 10
        else:
            hx, hy, r = 11, 14 + (0 if sleeping else bounce // 2), 10

        # 귀 (삼각형 + 안쪽)
        for sgn in (-1, 1):
            ex = hx + sgn * 6
            d.polygon([((ex - 4) * k, (hy - 5) * k), ((ex + sgn * 1.5) * k, (hy - 13) * k), ((ex + 4) * k, (hy - 5) * k)], fill=body)
            d.polygon([((ex - 2) * k, (hy - 6) * k), ((ex + sgn * 1) * k, (hy - 10.5) * k), ((ex + 2) * k, (hy - 6) * k)], fill=blush)
        # 머리
        E(hx - r, hy - r, hx + r, hy + r, body)
        if patches:  # 삼색: 머리 원의 조각(원 밖으로 안 나감) 주황/검정 + 몸 조각
            hb = ((hx - r) * k, (hy - r) * k, (hx + r) * k, (hy + r) * k)
            d.chord(hb, 195, 262, fill=mark)
            d.chord(hb, 286, 345, fill="#3a3230")
            if kind == "body":
                bb = (11 * k, by * k, 35 * k, (by + 15) * k)
                d.chord(bb, 300, 20, fill=mark)
                d.chord(bb, 150, 215, fill="#3a3230")
        # 이마 무늬
        for dx in (-3, 0, 3):
            d.line(((hx + dx) * k, (hy - r + 1) * k, (hx + dx) * k, (hy - r + 4.5) * k), fill=mark, width=int(1.6 * k))
        # 볼터치
        E(hx - 7, hy + 1.5, hx - 4, hy + 4, blush)
        E(hx + 4, hy + 1.5, hx + 7, hy + 4, blush)
        # 눈
        for ex in (hx - 3.5, hx + 3.5):
            if sleeping:
                d.arc(((ex - 1.8) * k, (hy - 2) * k, (ex + 1.8) * k, (hy + 1) * k), 20, 160, fill=eye_c, width=int(1.2 * k))
            else:
                E(ex - 1.3, hy - 1.6, ex + 1.3, hy + 1.0, eye_c)
                if eye:
                    E(ex - 0.5, hy - 1.0, ex + 0.5, hy + 0.4, dark)   # 동공
        # 코 + 입 (ω)
        d.polygon([((hx - 1) * k, (hy + 2) * k), ((hx + 1) * k, (hy + 2) * k), (hx * k, (hy + 3.2) * k)], fill=face_c)
        d.arc(((hx - 3) * k, (hy + 2) * k, hx * k, (hy + 5) * k), 0, 180, fill=face_c, width=int(0.9 * k))
        d.arc((hx * k, (hy + 2) * k, (hx + 3) * k, (hy + 5) * k), 0, 180, fill=face_c, width=int(0.9 * k))
        # 수염
        for sgn in (-1, 1):
            for dy in (-0.5, 1.5):
                d.line(((hx + sgn * 8) * k, (hy + 2 + dy) * k, (hx + sgn * 12) * k, (hy + 1.5 + dy * 1.6) * k), fill=mark, width=int(0.8 * k))
        return img.resize((w, h), Image.LANCZOS)

    def _cat_head(self, d, x, y, fi, body, mark, sleeping, px=CAT_PX_MINI):
        """미니 모드용 얼굴 아이콘."""
        colors = {"b": body, "e": "#2f2a28", "p": "#ffb7c5", "m": "#2f2a28", "-": "#2f2a28"}
        rows = CAT_HEAD_SLEEP if sleeping else CAT_HEAD
        dy = 0 if sleeping else CAT_HEAD_BOB[fi]
        for r, row in enumerate(rows):
            for c, ch in enumerate(row):
                col = colors.get(ch)
                if col:
                    x0, y0 = x + c * px, y + dy + r * px
                    d.rectangle((x0, y0, x0 + px - 1, y0 + px - 1), fill=col)
        if sleeping:
            phase = (self._ticks // 6) % 3
            d.text((x + 6 * px, y - 9 + phase * 2), "z", font=self.f_z, fill=INK_SOFT)  # 머리 위 중앙 (라벨과 겹치지 않게)

    def _cat(self, d, x, y, fi, body, mark, sleeping, px=CAT_PX):
        colors = {"b": body, "s": mark, "e": "#2f2a28", "p": "#ffb7c5", "m": "#2f2a28", "-": "#2f2a28"}
        if sleeping:
            rows, bounce = CAT_SLEEP_BODY + CAT_SLEEP_LEGS, 0
        else:
            rows, bounce = CAT_BODY + CAT_LEGS[fi], CAT_BOUNCE[fi]
        for r, row in enumerate(rows):
            dy = bounce if r < len(CAT_BODY) else 0
            for c, ch in enumerate(row):
                col = colors.get(ch)
                if col:
                    x0, y0 = x + c * px, y + dy + r * px
                    d.rectangle((x0, y0, x0 + px - 1, y0 + px - 1), fill=col)
        if sleeping:
            phase = (self._ticks // 6) % 3
            d.text((x + 17 * px - 4, y - 2 + phase * 2), "z", font=self.f_z, fill=INK_SOFT)


def run_doctor():
    """exe 안에서 점검 도구 실행: 창 없는 exe라 콘솔을 새로 만들어 붙인다."""
    if FROZEN:
        ctypes.windll.kernel32.AllocConsole()
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        sys.stderr = sys.stdout
        sys.stdin = open("CONIN$", "r", encoding="utf-8")
    import doctor
    try:
        doctor.main()
    finally:
        try:
            input("\n닫으려면 Enter...")
        except EOFError:
            pass


if __name__ == "__main__":
    if "--doctor" in sys.argv:
        run_doctor()
        sys.exit(0)
    modes = {"--setup": "setup", "--relogin": "relogin", "--gpt": "gpt", "--relogin-gpt": "relogin-gpt", "--uninstall": "uninstall"}
    mode = next((m for a, m in modes.items() if a in sys.argv), None)
    if FROZEN and mode is None and (Path(sys.executable).resolve().parent != INSTALL_DIR.resolve() or not CODEXBAR_CLI.exists()):
        mode = "setup"      # 받은 exe를 처음 실행했거나, 사용량 읽는 도구가 없음 → 설치 창
    if mode:
        import installer
        installer.main(mode)
        sys.exit(0)
    ok = acquire_single_instance()
    if not ok and "--restart" in sys.argv:       # 업데이트 직후: 이전 프로세스가 끝날 때까지 최대 15초 대기
        for _ in range(30):
            time.sleep(0.5)
            if acquire_single_instance():
                ok = True
                break
    if not ok:
        try:
            SHOW_FLAG.write_text("show")    # 이미 실행 중 → 그 위젯을 앞으로 (바로가기 다시 누름)
        except OSError:
            pass
        sys.exit(0)
    if FROZEN:   # 예전에 설치한 사람도 시작 메뉴에서 찾을 수 있게 (바탕화면 것은 일부러 지웠을 수 있어 건드리지 않음)
        import installer
        if not installer.START_MENU_LNK.exists():
            threading.Thread(target=installer.make_shortcut, args=("Programs",), daemon=True).start()
    for leftover in (APP_DIR / "AIUsageWidget.old", APP_DIR / "AIUsageWidget.new", QUIT_FLAG):
        try:
            leftover.unlink()
        except OSError:
            pass
    if not CODEXBAR_CLI.exists():
        import tkinter.messagebox as mb
        root = tk.Tk(); root.withdraw()
        mb.showerror("AI Usage Widget", f"codexbar-cli.exe를 찾을 수 없습니다:\n{CODEXBAR_CLI}\n\nWin-CodexBar를 먼저 설치하세요.")
        sys.exit(1)
    log.info("start v%s", VERSION)
    Widget().mainloop()
    log.info("exit")
