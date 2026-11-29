import os, json, time, requests, feedparser, urllib.parse, random, math, re
import sys

# ── [GOOGLE GENAI SDK] ────────────────────────────────────────────────────────
# Dung google-genai SDK chinh thuc thay vi v1beta REST URL truc tiep.
# SDK xu ly: auth rotation, retry co ban, type-safe config, grounding tools.
# Client duoc khoi tao theo key cu the trong _build_genai_client().
# ─────────────────────────────────────────────────────────────────────────────
try:
    from google import genai as _genai
    from google.genai import types as _genai_types
    from google.genai import errors as _genai_errors
    _GENAI_SDK_AVAILABLE = True
except ImportError:
    _GENAI_SDK_AVAILABLE = False
    _genai_errors = None
    print("[WARN] google-genai SDK chua duoc cai. Chay: pip install google-genai")

# [CLOUD FIX] Force unbuffered I/O ngay lap tuc — TRUOC moi thu khac.
# alwaysdata.com buffer stdout theo block, nen log khong hien thi realtime.
# Dat PYTHONUNBUFFERED=1 o day la backup; nen set trong alwaysdata Environment Variables.
os.environ['PYTHONUNBUFFERED'] = '1'
# Reconfigure stdout/stderr sang line-buffered ngay (Python 3.7+)
try:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

# --- [AUTO LOG] ---
# - Moi lan chay lai Python: XOA SACH debug.log, tao file moi voi header session
# - Gom buffer theo dong, chi flush khi gap '\n' -> nhe, khong giat mo file
# - FileHandler don gian (khong rotation) vi file da duoc reset moi session
# - Atexit: flush buffer con lai, dong handler sach se
# - [CLOUD OPT] Tren Render: gioi han file 2MB, tu dong cat nua dau khi vuot nguong.
#   Giu /logs endpoint van dung duoc, tranh an het RAM (cloud free tier = 512MB, /tmp dung RAM).
import logging as _logging
import platform as _platform

# [FIX] Cross-platform log path:
#   Windows PC : debug.log cung thu muc script
#   Linux / cloud : /tmp/debug.log (luon co quyen ghi, ephemeral)
if _platform.system() == "Windows":
    _LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug.log")
else:
    _LOG_FILE = "/tmp/debug.log"

# Gioi han kich thuoc file log (chi ap dung tren Render / Linux)
_LOG_MAX_BYTES = 2 * 1024 * 1024   # 2 MB
_LOG_TRIM_TO   = 1 * 1024 * 1024   # Cat con 1 MB khi vuot nguong

def _trim_log_if_needed():
    """Cat nua dau file log neu vuot _LOG_MAX_BYTES, giu lai nua sau."""
    if _platform.system() == "Windows":
        return  # PC: khong gioi han, giu full log
    try:
        if not os.path.exists(_LOG_FILE):
            return
        size = os.path.getsize(_LOG_FILE)
        if size <= _LOG_MAX_BYTES:
            return
        with open(_LOG_FILE, 'rb') as f:
            f.seek(size - _LOG_TRIM_TO)
            # Tim dau dong gan nhat sau vi tri cat de khong bi cut giua dong
            f.readline()
            remaining = f.read()
        with open(_LOG_FILE, 'wb') as f:
            f.write(b"[LOG-TRIM] File da bi cat (vuot 2MB) - giu 1MB gan nhat.\n")
            f.write(remaining)
        # Cap nhat file handler sau khi cat
        _log_handler.stream.seek(0, 2)  # seek to end
    except Exception:
        pass

# Xoa file log cu, tao lai sach khi khoi dong
try:
    if os.path.exists(_LOG_FILE):
        os.remove(_LOG_FILE)
except Exception:
    pass

_log_handler = _logging.FileHandler(_LOG_FILE, mode='w', encoding='utf-8')
_log_handler.setFormatter(_logging.Formatter("%(message)s"))
_file_logger = _logging.getLogger("_tee_log")
_file_logger.setLevel(_logging.DEBUG)
_file_logger.addHandler(_log_handler)
_file_logger.propagate = False

# Ghi header session de phan biet cac lan chay
_session_start = __import__('datetime').datetime.now().strftime("%Y-%m-%d %H:%M:%S")
try:
    _file_logger.debug(f"{'='*70}")
    _file_logger.debug(f"SESSION START: {_session_start}")
    _file_logger.debug(f"{'='*70}")
except Exception:
    pass

class _Tee:
    """
    Tee stdout/stderr ra terminal + file log.
    [FIX] Day du cac method ma uvicorn/gradio/logging can:
      isatty(), fileno(), encoding, errors, readable(), writable(), seekable()
    [CLOUD FIX] flush() ngay sau moi '\n' de alwaysdata Dashboard hien thi log realtime.
    [CLOUD OPT] Cat file log moi 500 dong de tranh file tang qua 2MB.
    """
    def __init__(self, terminal):
        self.terminal = terminal
        self._buf = []
        self._line_count = 0          # dem so dong da ghi de trim dinh ky
        self._TRIM_EVERY  = 500       # trim moi 500 dong (khong goi moi dong, tranh cham)
    def write(self, data):
        try:
            self.terminal.write(data)
            # [CLOUD FIX] Flush NGAY sau moi dong de alwaysdata thay log realtime
            if '\n' in data:
                try: self.terminal.flush()
                except Exception: pass
        except Exception: pass
        self._buf.append(data)
        if '\n' in data:
            line = "".join(self._buf).rstrip('\n')
            if line:
                try: _file_logger.debug(line)
                except Exception: pass
            self._buf = []
            self._line_count += 1
            if self._line_count >= self._TRIM_EVERY:
                self._line_count = 0
                _trim_log_if_needed()
    def flush(self):
        if self._buf:
            line = "".join(self._buf).strip()
            if line:
                try: _file_logger.debug(line)
                except Exception: pass
            self._buf = []
        try: self.terminal.flush()
        except Exception: pass
    def isatty(self): return False
    def fileno(self):
        try: return self.terminal.fileno()
        except Exception: raise OSError("no fileno")
    @property
    def encoding(self): return getattr(self.terminal, 'encoding', 'utf-8')
    @property
    def errors(self): return getattr(self.terminal, 'errors', 'replace')
    def readable(self): return False
    def writable(self): return True
    def seekable(self): return False

# [CLOUD FIX] Force unbuffered stdout ngay khi module load
# alwaysdata.com buffer stdout theo line/block -> log bi delay hoac mat.
# reconfigure(line_buffering=True) dam bao moi '\n' duoc flush ngay lap tuc.
def _install_tee():
    if type(sys.stdout).__name__ == '_UITee':
        print(f"[AUTO-LOG] Running inside app.py — log -> {_LOG_FILE}", flush=True)
        return
    # [CLOUD FIX] reconfigure stdout/stderr sang line-buffered truoc khi wrap
    try:
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    try:
        if hasattr(sys.stderr, 'reconfigure'):
            sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    sys.stdout = _Tee(sys.stdout if sys.stdout is not None else sys.__stdout__)
    sys.stderr = _Tee(sys.stderr if sys.stderr is not None else sys.__stderr__)

_install_tee()

import atexit as _atexit
def _close_log():
    try:
        try: sys.stdout.flush()
        except Exception: pass
        try: sys.stderr.flush()
        except Exception: pass
        if isinstance(sys.stdout, _Tee):
            sys.stdout = sys.__stdout__
        if isinstance(sys.stderr, _Tee):
            sys.stderr = sys.__stderr__
        _session_end = __import__('datetime').datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _file_logger.debug(f"{'='*70}")
        _file_logger.debug(f"SESSION END: {_session_end}")
        _file_logger.debug(f"{'='*70}")
        _log_handler.flush(); _log_handler.close()
    except Exception: pass
_atexit.register(_close_log)
# --- [END AUTO LOG] ---

from datetime import datetime, timedelta, timezone
from collections import deque
import dateparser
import difflib
import pytz

# ── [TITLE NORMALIZER] Chuan hoa tieu de truoc khi dedup ─────────────────────
# Muc tieu: loai bo nhieu tu nguon bao " - FOREX.com", " | FXEmpire", "(Reuters)"
# de fuzzy + token so sanh NOI DUNG tieu de, khong bi anh huong boi ten nguon.
# Vi du:
#   "Gold Price Forecast: XAU/USD Clings to Support - FOREX.com"
#   "Gold Price Forecast: XAU/USD Clings to Support | FXEmpire"
#   -> sau strip: "gold price forecast: xau/usd clings to support"  (giong nhau)
_TITLE_SOURCE_PATTERN = re.compile(
    r'\s*[-–|]\s*[A-Za-z0-9][A-Za-z0-9\s\.\-]{2,30}\.(com|net|org|co|io)\s*$'
    r'|\s*\([A-Za-z]{3,20}\)\s*$',   # "(Reuters)", "(Bloomberg)"
    re.IGNORECASE
)

def _normalize_title_for_dedup(title: str) -> str:
    """
    Chuan hoa tieu de de so sanh dedup:
      1. Strip source suffix (" - FOREX.com", "| FXEmpire", "(Reuters)")
      2. Lowercase + strip whitespace
    Khong thay doi title goc luu vao DB — chi dung trong dedup.
    """
    t = _TITLE_SOURCE_PATTERN.sub('', title).lower().strip()
    # Chuan hoa whitespace: nhieu space lien tiep -> 1 space
    t = re.sub(r'\s+', ' ', t)
    return t

# ============================================================
# [VN TIMEZONE] Dinh nghia som - dung boi display(), cleanup, gitlab_pull
# Dat o day tranh forward-reference khi cac ham duoc goi tu main loop
# ============================================================
_VN_TZ = pytz.timezone('Asia/Ho_Chi_Minh')


def _vn_today_start_ts() -> float:
    """
    Tra ve Unix timestamp cua 00:00:00 VN hom nay (Asia/Ho_Chi_Minh).
    Dung pytz de xu ly DST chinh xac (du hien tai VN khong co DST,
    dam bao portable neu server chay o timezone khac).
    """
    now_vn = datetime.now(tz=_VN_TZ)
    midnight_vn = now_vn.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight_vn.timestamp()


# ============================================================
# [AUTO QUIET HOURS - TAM DUNG GOI AI DE TIET KIEM TAI NGUYEN]
# ============================================================
# Sau khung gio dem khuya (mac dinh sau 2h sang VN, thanh khoan thi truong rat
# thap), bot VAN quet RSS binh thuong (van luu tin moi vao DB o dang
# title_only/WAITING de khong bo sot tin), nhung TAM DUNG hoan toan viec goi
# AI (Gemini/Groq) va Tavily search de cham diem — tiet kiem quota/tai nguyen
# vao khung gio it tin quan trong. Den sang hom sau (mac dinh 7h VN — DUNG LUC
# phien A mo cua, dong bo voi _session_cutoff_utc()/"00:00 UTC = 07:00 VN" da
# dung xuyen suot code cho cutoff ngay giao dich) thi tu dong cham lai binh
# thuong, khong can can thiep tay.
#
# Tuy chinh qua .env / bien moi truong tren alwaysdata — KHONG can sua code:
#   AI_QUIET_HOURS_ENABLED   : "true"/"false" (mac dinh true = co bat tinh nang)
#   AI_QUIET_START_HOUR_VN   : gio VN bat dau tam dung (mac dinh 2 = 2h sang)
#   AI_QUIET_END_HOUR_VN     : gio VN ket thuc tam dung (mac dinh 7 = 7h sang,
#                              trung voi moc phien A mo cua)
# Ho tro ca khung gio VUOT NUA DEM (vd start=22 end=7) lan khung THUONG
# (vd start=2 end=7, khong vuot nua dem) — xem _is_ai_quiet_hours_now().
AI_QUIET_HOURS_ENABLED = (os.environ.get("AI_QUIET_HOURS_ENABLED", "").strip() or "true").lower() in ("1", "true", "yes", "on")
AI_QUIET_START_HOUR_VN = int(os.environ.get("AI_QUIET_START_HOUR_VN", "").strip() or "2")
AI_QUIET_END_HOUR_VN   = int(os.environ.get("AI_QUIET_END_HOUR_VN", "").strip() or "7")


def _is_ai_quiet_hours_now() -> bool:
    """
    [AUTO QUIET HOURS] True neu gio HIEN TAI (VN, dung _VN_TZ da co san — tu
    dong quy doi dung theo timezone, khong can tinh tay UTC offset) dang nam
    trong khung "tam dung goi AI" (mac dinh 02:00-07:00 VN).

    CHI anh huong buoc GOI AI CHAM DIEM (Gemini/Groq/Tavily search) — RSS scan
    (thu thap tieu de tin moi) KHONG bi anh huong, van chay binh thuong xuyen
    suot, dam bao khong bo sot tin nao phat sinh trong dem (se duoc cham bu
    ngay khi het gio quiet).

    Neu AI_QUIET_START_HOUR_VN == AI_QUIET_END_HOUR_VN -> khung rong, coi nhu
    tat tinh nang (khong bao gio quiet) — tranh truong hop cau hinh nham gay
    "quiet 24/24".
    """
    if not AI_QUIET_HOURS_ENABLED:
        return False
    start, end = AI_QUIET_START_HOUR_VN, AI_QUIET_END_HOUR_VN
    if start == end:
        return False
    now_hour = datetime.now(tz=_VN_TZ).hour
    if start < end:
        return start <= now_hour < end
    # Khung vuot qua nua dem (vd 22 -> 7): quiet neu gio >= start HOAC < end
    return now_hour >= start or now_hour < end


def _is_market_weekend() -> bool:
    """
    [WEEKEND CHECK] True neu hien tai dang trong cuoi tuan thi truong dong cua.
    Thi truong vang (XAU/USD) dong cua tu:
      - 22:00 UTC Thu 6 (~ 05:00 VN Thu 7) den 22:00 UTC CN (~ 05:00 VN Thu 2)
    
    Logic don gian: dung gio London (Europe/London) — weekday() >= 5 la T7/CN.
    Gio dong/mo chinh xac:
      - T7: dong ca ngay
      - CN: dong ca ngay  
      - Thu 6 sau 22:00 UTC: dong (nhung cho don gian, coi T7+CN la weekend)
    
    Ap dung cho CA PC lAN RENDER — bot tam dung RSS + AI cham diem cuoi tuan.
    """
    try:
        import pytz as _pytz
        _tz_lon = _pytz.timezone('Europe/London')
        _now_lon = datetime.now(_tz_lon)
        return _now_lon.weekday() >= 5  # 5=Thu7, 6=ChuNhat
    except Exception:
        # Fallback: dung UTC
        from datetime import timezone as _tz
        _now_utc = datetime.now(tz=_tz.utc)
        return _now_utc.weekday() >= 5


def _is_bot_paused() -> bool:
    """
    True neu bot dang trong trang thai PAUSE (tam ngung TOAN BO: ca RSS lAN AI).
    Hien tai pause khi:
      1. Quiet hours (02:00-07:00 VN mac dinh) — tam dung dem
      2. Cuoi tuan (T7/CN theo gio London) — thi truong dong cua
    """
    return _is_ai_quiet_hours_now() or _is_market_weekend()


# [CACHE] _session_cutoff_utc() cache 1 giay: tranh goi datetime.now() lien tuc
# trong SCAN loop (3-4 lan/vong). Gia tri thay doi khi chuyen phien (moi 5-9 gio 1 lan)
# nen cache 1s hoan toan du chinh xac ma giam sys call khong can thiet.
_scu_cache_val: float = 0.0
_scu_cache_ts:  float = 0.0
_SCU_CACHE_TTL: float = 1.0   # giay


def _session_cutoff_utc() -> float:
    """
    Tra ve Unix timestamp cua DAU NGAY GIAO DICH hien tai theo logic moi.

    [LOGIC NGAY GIAO DICH MOI — 1 ngay = ket thuc phien My -> sang phien A ngay hom sau]
    ─────────────────────────────────────────────────────────────────────────────
    Dinh nghia 1 NGAY GIAO DICH:
      - BAT DAU : 00:00 UTC = 07:00 VN (phien A ngay hom do bat dau)
      - KET THUC: 22:00 UTC ngay hom do = 05:00 VN ngay hom sau
                  (phien My ket thuc, off-hours ngan 22:00-00:00 UTC)
      - CLEANUP : Chi xoa tin cu khi buoc sang 00:00 UTC NGAY TIEP THEO
                  (tuc la sang phien A cua ngay giao dich moi bat dau)

    Ket qua:
      - Trong khung 00:00-23:59 UTC: cutoff = 00:00 UTC hom nay
        -> Giu TOAN BO tin tu dau ngay giao dich (phien A, London, NY, off-hours)
      - Qua 00:00 UTC ngay moi: cutoff nhay sang 00:00 UTC ngay moi
        -> Xoa tin cu (ngay giao dich truoc), giu tin ngay giao dich moi

    Nhu vay:
      Phien NY ket thuc ~22:00 UTC, off-hours 22:00-00:00 UTC (2h ngan),
      sang 00:00 UTC moi xoa -> Dam bao khong mat tin cuoi phien NY.
      Toan bo tin trong 1 ngay giao dich duoc giu nguyen de AI context/digest.

    [CACHE] Cache 1s de giam sys call trong SCAN loop.
    """
    global _scu_cache_val, _scu_cache_ts
    now_mono = time.monotonic()
    if now_mono - _scu_cache_ts < _SCU_CACHE_TTL:
        return _scu_cache_val

    now_utc = datetime.now(tz=timezone.utc)

    # Cutoff = 00:00:00 UTC hom nay (dau ngay giao dich UTC)
    # Qua 00:00 UTC: Python tu tinh ra ngay moi -> cutoff nhay ngay, tin cu bi xoa.
    day_start_utc = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)

    _scu_cache_val = day_start_utc.timestamp()
    _scu_cache_ts  = now_mono
    return _scu_cache_val


# ============================================================
# [AUTO SELF-HEAL v2] — HE THONG TU PHUC HOI TOAN DIEN (NANG CAP)
# ============================================================
#
# 11 co che bao ve doc lap, hoat dong song song voi main loop,
# KHONG thay doi logic nghiep vu hien co:
#
#   1.  HealthMonitor     — theo doi metrics he thong (CPU/RAM/disk) dinh ky
#   2.  CircuitBreaker    — ngat mach khi 1 component loi lien tiep (tranh avalanche)
#   3.  MemoryGuard       — phat hien va giai phong RAM leak truoc khi OOM
#   4.  NetworkGuard      — kiem tra ket noi mang, retry voi exponential backoff
#   5.  DBRecovery        — phuc hoi DB tu backup neu phat hien corrupt
#   6.  CrashRestarter    — (chi PC) tu dong restart process sau crash khong mong doi
#   7.  ThreadWatchdog    — giam sat tat ca daemon thread, tu dong restart neu chet
#   8.  StateSnapshotter  — luu snapshot trang thai bot moi N phut, phuc hoi khi crash
#   9.  ApiRateThrottle   — theo doi RPM/RPD thuc te, tu giam toc truoc khi bi 429
#   10. ExceptionThrottle — gioi han tan suat log loi lap lai (chong log spam)
#   11. SelfHealReporter  — /health endpoint v2 tich hop tat ca metrics self-heal
#
# Tat ca component dung threading.Thread daemon=True,
# KHONG bao gio raise exception ra ngoai (all except: pass/log),
# KHONG goi sys.exit() / os._exit() tru khi duoc cap phep ro rang.
#
# Cach su dung:
#   self_heal.start()                          # goi 1 lan trong main() sau khi init xong
#   self_heal.cb("gemini").call(fn, *args)     # boc ham qua circuit breaker
#   self_heal.network.check()                  # kiem tra mang truoc khi goi API
#   self_heal.throttle.record("gemini")        # ghi nhan API call de theo doi rate
#   self_heal.exc_throttle.log("SCAN", err)    # log loi khong spam
#   self_heal.snapshotter.save(state_dict)     # luu snapshot trang thai
#   self_heal.snapshotter.load()               # tai snapshot khi khoi dong
# ============================================================

import threading   as _threading
import traceback   as _traceback
import gc          as _gc
import concurrent.futures as _cf


# ── [1] HEALTH MONITOR ────────────────────────────────────────────────────────

class _HealthMonitor:
    """
    Thu thap metrics he thong (CPU, RAM, disk) moi INTERVAL giay.
    In canh bao khi vuot nguong. Khong can psutil — dung /proc (Linux) hoac
    fallback no-op (Windows / khong co /proc).

    Thiet ke:
      - Daemon thread: tu dong tat khi process ket thuc
      - All exceptions swallowed: khong bao gio lam crash bot
      - Nguong RAM / disk co the chinh qua thuoc tinh public
    """
    INTERVAL_S      = 120    # Kiem tra moi 2 phut
    RAM_WARN_MB     = 400    # Canh bao neu RSS vuot 400 MB
    RAM_CRITICAL_MB = 480    # Critical: co the bi cloud OOM kill
    DISK_WARN_MB    = 50     # Canh bao neu /tmp con duoi 50 MB
    GC_TRIGGER_MB   = 380    # Chay gc.collect() neu RAM vuot nguong nay

    def __init__(self):
        self._stop = _threading.Event()
        self._thread = _threading.Thread(
            target=self._loop, name="health-monitor", daemon=True
        )
        self.last_ram_mb: float = 0.0
        self.last_check_ts: float = 0.0

    # ── Helpers doc /proc (Linux / cloud) ───────────────────────────────────

    def _ram_rss_mb(self) -> float:
        """Doc RAM RSS cua process hien tai tu /proc/self/status (Linux)."""
        try:
            with open('/proc/self/status', 'r') as f:
                for line in f:
                    if line.startswith('VmRSS:'):
                        kb = int(line.split()[1])
                        return kb / 1024.0
        except Exception:
            pass
        return 0.0

    def _disk_free_mb(self, path: str = '/tmp') -> float:
        """Doc dung luong dia trong cua thu muc (Linux statvfs)."""
        try:
            st = os.statvfs(path)
            return (st.f_bavail * st.f_frsize) / (1024 * 1024)
        except Exception:
            pass
        return 9999.0   # fallback: khong gioi han

    def _cpu_usage_pct(self) -> float:
        """
        Uoc tinh CPU usage qua 2 mau /proc/stat cach nhau 0.5s (Linux).
        Tra ve % CPU process (0-100). Fallback 0.0 neu khong doc duoc.
        """
        try:
            def _read_cpu_times():
                with open('/proc/stat', 'r') as f:
                    parts = f.readline().split()
                total = sum(int(x) for x in parts[1:])
                idle  = int(parts[4])
                return total, idle
            t1, i1 = _read_cpu_times()
            time.sleep(0.5)
            t2, i2 = _read_cpu_times()
            dt = t2 - t1
            if dt <= 0:
                return 0.0
            return max(0.0, min(100.0, (1.0 - (i2 - i1) / dt) * 100.0))
        except Exception:
            return 0.0

    # ── Vong lap chinh ───────────────────────────────────────────────────────

    def _loop(self):
        # Cho 30s sau khi start de bot khoi dong xong
        self._stop.wait(30)
        while not self._stop.is_set():
            try:
                self._check()
            except Exception:
                pass
            self._stop.wait(self.INTERVAL_S)

    def _check(self):
        self.last_check_ts = time.time()
        ram_mb  = self._ram_rss_mb()
        disk_mb = self._disk_free_mb()
        cpu_pct = self._cpu_usage_pct()
        self.last_ram_mb = ram_mb

        # ── RAM check ────────────────────────────────────────────────────────
        if ram_mb >= self.GC_TRIGGER_MB and ram_mb > 0:
            print(f"[HEALTH] RAM {ram_mb:.0f}MB >= {self.GC_TRIGGER_MB}MB "
                  f"— chay gc.collect() de giai phong bo nho...", flush=True)
            collected = _gc.collect()
            print(f"[HEALTH] gc.collect() xong: freed {collected} objects", flush=True)

        if ram_mb >= self.RAM_CRITICAL_MB and ram_mb > 0:
            print(f"[HEALTH] !!! CRITICAL RAM: {ram_mb:.0f}MB >= {self.RAM_CRITICAL_MB}MB "
                  f"— nguy co cloud OOM kill !!!", flush=True)
        elif ram_mb >= self.RAM_WARN_MB and ram_mb > 0:
            print(f"[HEALTH] CANH BAO RAM: {ram_mb:.0f}MB >= {self.RAM_WARN_MB}MB", flush=True)
        else:
            if ram_mb > 0:
                print(f"[HEALTH] OK | RAM={ram_mb:.0f}MB "
                      f"| Disk/tmp={disk_mb:.0f}MB | CPU~{cpu_pct:.0f}%", flush=True)

        # ── Disk check ───────────────────────────────────────────────────────
        if 0 < disk_mb < self.DISK_WARN_MB:
            print(f"[HEALTH] CANH BAO DISK: /tmp chi con {disk_mb:.0f}MB "
                  f"— co the loi ghi DB!", flush=True)
            # Thu xoa .tmp file do nhu save_db de quen
            try:
                for _tf in [f for f in os.listdir('/tmp')
                             if f.endswith('.tmp') or f.endswith('.corrupt_bak')]:
                    try:
                        os.remove(f'/tmp/{_tf}')
                        print(f"[HEALTH] Xoa temp file: /tmp/{_tf}", flush=True)
                    except Exception:
                        pass
            except Exception:
                pass

    def start(self):
        if not self._thread.is_alive():
            self._thread.start()
            print("[SELF-HEAL] HealthMonitor started", flush=True)

    def stop(self):
        self._stop.set()


# ── [2] CIRCUIT BREAKER ───────────────────────────────────────────────────────

class _CircuitBreaker:
    """
    Ngat mach bao ve 1 component cu the (Gemini, GitLab, RSS...).

    3 trang thai:
      CLOSED  — hoat dong binh thuong
      OPEN    — da vuot nguong loi, tu choi tat ca request trong OPEN_TIMEOUT giay
      HALF    — thu 1 request de xem component da phuc hoi chua

    Thong so (co the override):
      FAIL_THRESHOLD : so lan loi lien tiep de OPEN mach (default 5)
      OPEN_TIMEOUT_S : thoi gian OPEN truoc khi sang HALF (default 120s)
    """
    STATES = ('CLOSED', 'OPEN', 'HALF')
    FAIL_THRESHOLD  = 5
    OPEN_TIMEOUT_S  = 120

    def __init__(self, name: str,
                 fail_threshold: int = FAIL_THRESHOLD,
                 open_timeout_s: float = OPEN_TIMEOUT_S):
        self.name            = name
        self.fail_threshold  = fail_threshold
        self.open_timeout_s  = open_timeout_s
        self._state          = 'CLOSED'
        self._fail_count     = 0
        self._opened_at: float = 0.0
        self._lock           = _threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def _transition(self, new_state: str):
        if self._state != new_state:
            print(f"[CB:{self.name}] {self._state} -> {new_state}", flush=True)
            self._state = new_state

    def allow(self) -> bool:
        """Kiem tra request co duoc phep chay khong."""
        with self._lock:
            if self._state == 'CLOSED':
                return True
            if self._state == 'OPEN':
                if time.time() - self._opened_at >= self.open_timeout_s:
                    # [FIX] Reset _fail_count khi chuyen sang HALF de tranh
                    # lan loi duy nhat trong HALF bi tinh chong len count cu -> OPEN lai oan
                    self._fail_count = 0
                    self._transition('HALF')
                    return True
                return False
            # HALF: cho phep 1 request
            return True

    def on_success(self):
        """Bao cao thanh cong — reset ve CLOSED."""
        with self._lock:
            self._fail_count = 0
            self._transition('CLOSED')

    def on_failure(self, exc: Exception = None):
        """Bao cao that bai — co the mo mach."""
        with self._lock:
            self._fail_count += 1
            if exc:
                print(f"[CB:{self.name}] Loi lan {self._fail_count}: "
                      f"{type(exc).__name__}: {str(exc)[:80]}", flush=True)
            if self._state == 'HALF' or self._fail_count >= self.fail_threshold:
                self._opened_at = time.time()
                self._transition('OPEN')

    def call(self, fn, *args, fallback=None, **kwargs):
        """
        Goi fn(*args, **kwargs) qua circuit breaker.
        Neu mach OPEN: tra ve fallback thay vi goi ham.
        Neu fn raise: ghi nhan loi va re-raise (caller quyet dinh xu ly).
        """
        if not self.allow():
            print(f"[CB:{self.name}] OPEN — bo qua cuoc goi, tra fallback", flush=True)
            return fallback
        try:
            result = fn(*args, **kwargs)
            self.on_success()
            return result
        except Exception as e:
            self.on_failure(e)
            raise


# ── [3] MEMORY GUARD ─────────────────────────────────────────────────────────

class _MemoryGuard:
    """
    Phat hien memory leak qua viec theo doi RAM tang theo thoi gian.
    Neu RAM tang > LEAK_THRESHOLD_MB trong LEAK_WINDOW_S giay lien tuc:
      - Goi gc.collect() manh
      - In canh bao chi tiet

    Chay trong cung thread voi HealthMonitor (duoc goi trong _HealthMonitor._check)
    nen khong can thread rieng.
    """
    LEAK_THRESHOLD_MB = 80    # Canh bao neu RAM tang > 80MB trong cua so theo doi
    LEAK_WINDOW_S     = 600   # Cua so theo doi: 10 phut

    def __init__(self):
        self._samples: list = []   # (timestamp, ram_mb)
        self._MAX_SAMPLES = 20

    def record(self, ram_mb: float):
        """Ghi 1 mau RAM. Goi sau moi _HealthMonitor._check()."""
        if ram_mb <= 0:
            return
        now = time.time()
        self._samples.append((now, ram_mb))
        # Giu chi cac mau trong cua so LEAK_WINDOW_S
        cutoff = now - self.LEAK_WINDOW_S
        self._samples = [(t, r) for t, r in self._samples if t >= cutoff]
        if len(self._samples) > self._MAX_SAMPLES:
            self._samples = self._samples[-self._MAX_SAMPLES:]

        # Can it nhat 3 mau de phan tich xu huong
        if len(self._samples) < 3:
            return

        oldest_ram = self._samples[0][1]
        delta      = ram_mb - oldest_ram
        if delta > self.LEAK_THRESHOLD_MB:
            print(f"[MEM-GUARD] CANH BAO LEAK: RAM tang {delta:.0f}MB "
                  f"trong {(now - self._samples[0][0])/60:.0f}phut "
                  f"({oldest_ram:.0f}MB -> {ram_mb:.0f}MB)", flush=True)
            before = ram_mb
            _gc.collect(generation=2)
            print(f"[MEM-GUARD] gc.collect(gen=2) xong — "
                  f"du kien giai phong {delta:.0f}MB+", flush=True)


# ── [4] NETWORK GUARD ────────────────────────────────────────────────────────

class _NetworkGuard:
    """
    Kiem tra ket noi Internet dinh ky va cung cap retry helper.

    check()    — kiem tra ngay lap tuc (co cache)
    wait_for_network(timeout_s) — block cho den khi co mang hoac timeout

    Dung HEAD request den endpoint nhe (khong download body).
    """
    CHECK_INTERVAL_S  = 60    # Cache ket qua 60s
    PROBE_TIMEOUT_S   = 8     # Timeout moi probe request
    PROBE_URLS        = [
        "https://www.google.com",
        "https://api.github.com",
        "https://gitlab.com",
        # [FIX] Them endpoint thi truong thuc te de xac nhan connectivity nghiep vu
        "https://query1.finance.yahoo.com",
    ]
    MAX_RETRY_WAIT_S  = 300   # wait_for_network toi da 5 phut

    def __init__(self):
        self._last_ok: bool   = True
        self._last_check: float = 0.0
        self._fail_streak: int  = 0

    def check(self) -> bool:
        """Kiem tra mang (co cache CHECK_INTERVAL_S). Tra ve True neu co mang."""
        now = time.time()
        if now - self._last_check < self.CHECK_INTERVAL_S:
            return self._last_ok
        return self._probe_now()

    def _probe_now(self) -> bool:
        self._last_check = time.time()
        for url in self.PROBE_URLS:
            try:
                r = requests.head(url, timeout=self.PROBE_TIMEOUT_S,
                                  verify=False, allow_redirects=True)
                if r.status_code < 500:
                    if not self._last_ok:
                        print(f"[NET-GUARD] Ket noi da phuc hoi ({url})", flush=True)
                    self._last_ok    = True
                    self._fail_streak = 0
                    return True
            except Exception:
                continue
        self._fail_streak += 1
        self._last_ok = False
        print(f"[NET-GUARD] CANH BAO: Mat ket noi mang "
              f"(streak={self._fail_streak})", flush=True)
        return False

    def wait_for_network(self, timeout_s: float = None) -> bool:
        """
        Block cho den khi co mang hoac het timeout_s.
        Tra ve True neu co mang, False neu timeout.
        [FIX] Dung _interruptible_sleep thay vi time.sleep de SIGTERM thoat ngay.
        """
        if timeout_s is None:
            timeout_s = self.MAX_RETRY_WAIT_S
        deadline = time.time() + timeout_s
        wait = 5.0
        while time.time() < deadline:
            if self._probe_now():
                return True
            sleep_s = min(wait, deadline - time.time())
            if sleep_s <= 0:
                break
            print(f"[NET-GUARD] Cho {sleep_s:.0f}s roi thu lai...", flush=True)
            try:
                _interruptible_sleep(sleep_s)
            except Exception:
                time.sleep(sleep_s)
            wait = min(wait * 2, 60.0)   # exponential backoff, cap 60s
        print(f"[NET-GUARD] Timeout sau {timeout_s:.0f}s — van mat mang", flush=True)
        return False


# ── [5] DB RECOVERY ──────────────────────────────────────────────────────────

class _DBRecovery:
    """
    Bao ve DB khoi bi corrupt bang 3 lop:
      L1: Backup xoay vong — giu N ban backup (.bak0, .bak1, ...)
      L2: Kiem tra tinh toan ven cua DB truoc khi ghi
      L3: Phuc hoi tu backup gan nhat khi phat hien corrupt

    Tich hop vao luong ghi hien co cua save_db():
      Goi self_heal.db_recovery.pre_save(db)  <- kiem tra va backup truoc khi ghi
      Goi self_heal.db_recovery.post_corrupt() <- phuc hoi neu can
    """
    N_BACKUPS  = 3   # So ban backup xoay vong

    def __init__(self, db_file: str):
        self.db_file   = db_file
        self._lock     = _threading.Lock()
        self._bak_idx  = 0   # Con tro xoay vong

    def _bak_path(self, idx: int) -> str:
        return f"{self.db_file}.bak{idx}"

    def rotate_backup(self, db: list):
        """
        Luu 1 ban backup xoay vong truoc khi ghi DB chinh.
        Thread-safe, silent fail.
        """
        if not db:
            return
        with self._lock:
            idx      = self._bak_idx % self.N_BACKUPS
            bak_path = self._bak_path(idx)
            try:
                tmp = bak_path + ".tmp"
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(db, f, ensure_ascii=False)
                os.replace(tmp, bak_path)
                self._bak_idx += 1
            except Exception as _e:
                # Backup that bai khong duoc lam crash bot
                try:
                    print(f"[DB-RECOVERY] Backup loi: {_e}", flush=True)
                except Exception:
                    pass

    def validate(self, db: list) -> bool:
        """
        Kiem tra tinh toan ven co ban cua DB:
          - Phai la list
          - Tat ca phan tu phai la dict
          - Moi phan tu phai co 'title' (str) va 'timestamp' (number)
        Tra ve True neu hop le.
        """
        if not isinstance(db, list):
            return False
        for item in db:
            if not isinstance(item, dict):
                return False
            if not isinstance(item.get('title'), str):
                return False
            if not isinstance(item.get('timestamp'), (int, float)):
                return False
        return True

    def recover(self) -> list | None:
        """
        Thu phuc hoi DB tu backup gan nhat (xoay vong nguoc lai).
        Tra ve list neu thanh cong, None neu tat ca backup bi hong.
        """
        # Thu tu: bak moi nhat -> bak cu nhat
        for offset in range(self.N_BACKUPS):
            idx      = (self._bak_idx - 1 - offset) % self.N_BACKUPS
            bak_path = self._bak_path(idx)
            try:
                if not os.path.exists(bak_path):
                    continue
                with open(bak_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if self.validate(data):
                    print(f"[DB-RECOVERY] Phuc hoi thanh cong tu {bak_path} "
                          f"({len(data)} tin)", flush=True)
                    return data
                print(f"[DB-RECOVERY] {bak_path} khong hop le — thu backup truoc", flush=True)
            except Exception as _e:
                print(f"[DB-RECOVERY] Doc {bak_path} loi: {_e} — thu backup truoc", flush=True)
        print("[DB-RECOVERY] Tat ca backup bi hong — tra ve [] (reset sach)", flush=True)
        return []


# ── [6] CRASH RESTARTER (chi PC) ─────────────────────────────────────────────

class _CrashRestarter:
    """
    Chi active khi BOT_ENV == 'PC'.
    Neu process crash voi exception khong xu ly, sau khi cleanup xong,
    cho RESTART_DELAY_S giay roi spawn process moi bang cung lenh.

    KHONG dung tren Render (alwaysdata tu dong restart service).
    KHONG restart neu _shutdown_requested == True (tat chu dong).
    MAX_RESTARTS trong WINDOW_S de tranh crash loop lien tuc.
    """
    RESTART_DELAY_S = 10
    MAX_RESTARTS    = 5
    WINDOW_S        = 300   # cua so 5 phut

    def __init__(self):
        self._restart_times: list = []

    def should_restart(self) -> bool:
        """Kiem tra co du dieu kien de restart khong."""
        global _shutdown_requested
        if _shutdown_requested:
            return False
        # [FIX v7] Bat tren ca cloud (truoc day chi PC)
        # alwaysdata co the restart service nhung co the cham (>30s);
        # CrashRestarter xu ly nhanh hon bang cach goi lai main() trong process.
        # Van giu anti crash-loop de tranh lap vo han.
        now    = time.time()
        cutoff = now - self.WINDOW_S
        self._restart_times = [t for t in self._restart_times if t >= cutoff]
        if len(self._restart_times) >= self.MAX_RESTARTS:
            print(f"[CRASH-RESTART] Da restart {self.MAX_RESTARTS} lan trong "
                  f"{self.WINDOW_S}s — DUNG restart de tranh crash loop!", flush=True)
            return False
        return True

    def restart(self, reason: str = ""):
        """Spawn process moi voi cung argv, sau RESTART_DELAY_S giay.
        [FIX] Dung _interruptible_sleep thay vi time.sleep de SIGTERM co the
        thoat ngay trong khi dang cho — tranh bi SIGKILL tu cloud.
        """
        if not self.should_restart():
            return
        self._restart_times.append(time.time())
        print(f"[CRASH-RESTART] {reason} — restart sau {self.RESTART_DELAY_S}s "
              f"(lan {len(self._restart_times)}/{self.MAX_RESTARTS})...", flush=True)
        try:
            _interruptible_sleep(self.RESTART_DELAY_S)
        except Exception:
            time.sleep(self.RESTART_DELAY_S)  # fallback neu _interruptible_sleep chua dinh nghia
        # Neu shutdown duoc yeu cau trong luc cho thi khong spawn process moi
        global _shutdown_requested
        if _shutdown_requested:
            print("[CRASH-RESTART] Shutdown duoc yeu cau trong khi cho — huy restart.", flush=True)
            return
        try:
            import subprocess as _sp
            _sp.Popen([sys.executable] + sys.argv)
            print("[CRASH-RESTART] Process moi da khoi dong", flush=True)
        except Exception as _e:
            print(f"[CRASH-RESTART] Khong the restart: {_e}", flush=True)


# ── [SELF-HEAL FACADE v1 removed — xem v2 ben duoi (dong ~1290)] ─────────────
# Class _SelfHeal v1 da duoc xoa (duplicate boi v2 day du hon).
# Singleton self_heal va _patch_save_db_with_backup se duoc dinh nghia o v2.

# ── Exception hook toan cuc (backup cuoi cung) ───────────────────────────────

_orig_excepthook = sys.excepthook

def _self_heal_excepthook(exc_type, exc_value, exc_tb):
    """
    Bat tat ca exception khong xu ly con lai.
    In traceback day du, sau do:
      - Neu PC: thu crash-restart
      - Neu cloud: de alwaysdata tu restart service
    """
    global _shutdown_requested
    try:
        # In traceback ro rang
        print(f"\n[SELF-HEAL] !!! UNHANDLED EXCEPTION !!!", flush=True)
        print(f"[SELF-HEAL] {exc_type.__name__}: {exc_value}", flush=True)
        tb_lines = _traceback.format_tb(exc_tb)
        for line in tb_lines:
            print(line.rstrip(), flush=True)
    except Exception:
        pass

    # Goi excepthook goc (Python default: in ra stderr)
    try:
        _orig_excepthook(exc_type, exc_value, exc_tb)
    except Exception:
        pass

    # CrashRestarter: chi PC, chi khi khong phai shutdown chu dong
    if not _shutdown_requested:
        _env = BOT_ENV  # Dung global BOT_ENV (da auto-detect theo OS)
        if _env == 'PC':
            try:
                self_heal.restarter.restart(
                    reason=f"{exc_type.__name__}: {str(exc_value)[:60]}"
                )
            except Exception:
                pass

sys.excepthook = _self_heal_excepthook


# ── [7] THREAD WATCHDOG ───────────────────────────────────────────────────────

class _ThreadWatchdog:
    """
    Giam sat tat ca daemon thread da dang ky.
    Neu thread chet dot ngot (vi exception khong xu ly),
    tu dong restart thread do bang cach goi factory function da dang ky.

    Kiem tra moi CHECK_INTERVAL_S giay.
    Silent fail: loi trong _watchdog loop khong bao gio crash bot.
    """
    CHECK_INTERVAL_S = 60

    def __init__(self):
        self._registry: dict = {}   # name -> {'thread': Thread, 'factory': callable}
        self._lock  = _threading.Lock()
        self._stop  = _threading.Event()
        self._thread = _threading.Thread(
            target=self._loop, name="thread-watchdog", daemon=True
        )

    def register(self, name: str, factory):
        """
        Dang ky thread can giam sat.
        factory(): ham goi de tao va start thread moi khi thread cu chet.
        """
        with self._lock:
            self._registry[name] = {'factory': factory, 'thread': None}

    def track(self, name: str, thread: _threading.Thread):
        """Cap nhat tham chieu thread hien tai (goi sau moi lan start)."""
        with self._lock:
            if name in self._registry:
                self._registry[name]['thread'] = thread

    def _loop(self):
        self._stop.wait(30)
        while not self._stop.is_set():
            try:
                self._check_all()
            except Exception:
                pass
            self._stop.wait(self.CHECK_INTERVAL_S)

    def _check_all(self):
        with self._lock:
            items = list(self._registry.items())
        for name, rec in items:
            t = rec.get('thread')
            if t is None or not t.is_alive():
                print(f"[THREAD-WD] Thread '{name}' CHET — dang restart...", flush=True)
                try:
                    new_thread = rec['factory']()
                    with self._lock:
                        self._registry[name]['thread'] = new_thread
                    print(f"[THREAD-WD] Thread '{name}' da restart thanh cong", flush=True)
                except Exception as _e:
                    print(f"[THREAD-WD] Khong restart duoc '{name}': {_e}", flush=True)

    def start(self):
        if not self._thread.is_alive():
            self._thread.start()
            print("[SELF-HEAL] ThreadWatchdog started", flush=True)

    def stop(self):
        self._stop.set()


# ── [8] STATE SNAPSHOTTER ─────────────────────────────────────────────────────

class _StateSnapshotter:
    """
    Luu snapshot trang thai bot (dict) xuong disk moi INTERVAL_S giay.
    Khi bot crash roi restart, tai snapshot de phuc hoi trang thai nhanh hon.

    snapshot_path : file JSON luu snapshot (default /tmp/bot_snapshot.json)
    Snapshot chi giu cac key don gian (so, chuoi) — KHONG serialize DB (da co DBRecovery).
    """
    INTERVAL_S    = 300   # Luu moi 5 phut
    SNAPSHOT_PATH = '/tmp/bot_snapshot.json' if _platform.system() != 'Windows' \
                    else 'bot_snapshot.json'

    def __init__(self):
        self._last_save: float = 0.0
        self._lock = _threading.Lock()

    def save(self, state: dict):
        """
        Luu state dict xuong disk (atomic write).
        Goi moi vong lap main() — chi ghi khi da qua INTERVAL_S.
        Silent fail.

        [FIX] Ngoai primitive types, con serialize _cleaned_titles vao snapshot
        de StateSnapshotter khong mat blacklist khi crash + GitLab dong thoi loi.
        Format: {"_cleaned_titles_snap": {"title_key": [ts1, ts2, ...]}}
        Loc bo entry het hieu luc (ts < session_cutoff) truoc khi luu.
        """
        now = time.time()
        if now - self._last_save < self.INTERVAL_S:
            return
        with self._lock:
            if now - self._last_save < self.INTERVAL_S:
                return
            try:
                payload = {
                    '_saved_at': now,
                    '_version':  3,
                }
                # Chi serialize cac gia tri an toan
                for k, v in state.items():
                    if isinstance(v, (int, float, str, bool, type(None))):
                        payload[k] = v
                # [FIX] Them _cleaned_titles vao snapshot: bu cho truong hop
                # GitLab loi + crash lien tiep -> load_blacklist() that bai -> dedup miss.
                # Goi _blacklist_to_dict() de loc entry cu va serialize an toan.
                try:
                    _bl_snap = _blacklist_to_dict()
                    if _bl_snap.get('entries'):
                        payload['_cleaned_titles_snap'] = _bl_snap
                except Exception:
                    pass   # snapshot blacklist that bai: van ghi phan con lai
                tmp = self.SNAPSHOT_PATH + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(payload, f, ensure_ascii=False)
                os.replace(tmp, self.SNAPSHOT_PATH)
                self._last_save = now
            except Exception as _e:
                try:
                    print(f"[SNAPSHOT] Luu that bai: {_e}", flush=True)
                except Exception:
                    pass

    def load(self) -> dict:
        """
        Doc snapshot tu disk. Tra ve {} neu khong co hoac loi.
        Goi sau khi khoi dong de phuc hoi trang thai.

        [FIX] Neu snapshot chua _cleaned_titles_snap: nap vao _cleaned_titles
        truoc khi load_blacklist() tu GitLab. Neu GitLab loi, snapshot la
        lop bao ve thu 2 dam bao blacklist khong mat hoan toan sau crash.
        [FIX v2] Pop _cleaned_titles_snap TRUOC khi filter key "_..." de dam bao
        restore luon chay du cho du thu tu xu ly thay doi.
        """
        try:
            if not os.path.exists(self.SNAPSHOT_PATH):
                return {}
            with open(self.SNAPSHOT_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}
            saved_at = data.get('_saved_at', 0)
            age_s    = time.time() - saved_at
            # Snapshot cu hon 24h — khong su dung
            if age_s > 86400:
                print(f"[SNAPSHOT] Snapshot qua cu ({age_s/3600:.1f}h) — bo qua", flush=True)
                return {}
            print(f"[SNAPSHOT] Tai snapshot tu {age_s/60:.0f} phut truoc "
                  f"({len(data)} key)", flush=True)
            # [FIX] Pop _cleaned_titles_snap TRUOC filter de xu ly tach biet,
            # tranh bi mat neu ai sau nay chinh thu tu dieu kien.
            _bl_snap = data.pop('_cleaned_titles_snap', None)
            if _bl_snap and isinstance(_bl_snap, dict):
                try:
                    _loaded = _blacklist_from_dict(_bl_snap)
                    if _loaded > 0:
                        print(f"[SNAPSHOT] Phuc hoi {_loaded} blacklist entries tu snapshot "
                              f"(fallback truoc khi GitLab load)", flush=True)
                except Exception as _bl_e:
                    print(f"[SNAPSHOT] Loi phuc hoi blacklist tu snapshot: {_bl_e}", flush=True)
            # Tra ve cac key thuong (bo tat ca key "_..." con lai nhu _saved_at, _version)
            return {k: v for k, v in data.items()
                    if not k.startswith('_')}
        except Exception as _e:
            print(f"[SNAPSHOT] Doc that bai: {_e}", flush=True)
            return {}


# ── [9] API RATE THROTTLE ─────────────────────────────────────────────────────

class _ApiRateThrottle:
    """
    Theo doi so luot goi API thuc te theo cua so truot (sliding window).
    Tu dong them delay neu gan cham nguong de tranh bi 429.

    Dung rieng cho tung service (gemini, gitlab, rss...) qua ten component.
    """

    def __init__(self, rpm_limit: int = 6, rpd_limit: int = 240):
        self._rpm_limit = rpm_limit
        self._rpd_limit = rpd_limit
        self._calls: dict = {}   # name -> deque of timestamps
        self._lock = _threading.Lock()

    def record(self, name: str):
        """Ghi nhan 1 luot goi API cho component `name`."""
        with self._lock:
            if name not in self._calls:
                self._calls[name] = __import__('collections').deque()
            now = time.time()
            self._calls[name].append(now)
            # Xoa timestamps cu hon 24h
            while self._calls[name] and self._calls[name][0] < now - 86400:
                self._calls[name].popleft()

    def rpm_count(self, name: str) -> int:
        """Dem so goi trong 60 giay gan nhat."""
        with self._lock:
            if name not in self._calls:
                return 0
            now = time.time()
            return sum(1 for t in self._calls[name] if t >= now - 60)

    def rpd_count(self, name: str) -> int:
        """Dem so goi trong 24h gan nhat."""
        with self._lock:
            if name not in self._calls:
                return 0
            now = time.time()
            return sum(1 for t in self._calls[name] if t >= now - 86400)

    def should_throttle(self, name: str,
                        rpm_limit: int = None,
                        rpd_limit: int = None) -> float:
        """
        Kiem tra co can delay khong.
        Tra ve so giay can delay (0.0 = khong can).
        """
        rpm = rpm_limit or self._rpm_limit
        rpd = rpd_limit or self._rpd_limit
        cur_rpm = self.rpm_count(name)
        cur_rpd = self.rpd_count(name)

        if cur_rpd >= rpd:
            # Het RPD — doi 1 tieng
            print(f"[RATE-THROTTLE] {name}: RPD {cur_rpd}/{rpd} — "
                  f"can delay 3600s!", flush=True)
            return 3600.0

        if cur_rpm >= rpm * 0.85:
            # Gan cham RPM (85%) — them delay nhe
            delay = max(2.0, 60.0 / max(rpm - cur_rpm, 1))
            print(f"[RATE-THROTTLE] {name}: RPM {cur_rpm}/{rpm} (85%) — "
                  f"them delay {delay:.1f}s", flush=True)
            return delay

        return 0.0

    def wait_if_needed(self, name: str,
                       rpm_limit: int = None,
                       rpd_limit: int = None):
        """Goi truoc moi API call — tu dong sleep neu can.
        [FIX] Dung _interruptible_sleep de SIGTERM thoat ngay thay vi bi block.
        """
        delay = self.should_throttle(name, rpm_limit, rpd_limit)
        if delay > 0:
            try:
                _interruptible_sleep(min(delay, 60.0))   # cap 60s, tranh treo qua lau
            except Exception:
                time.sleep(min(delay, 60.0))


# ── [10] EXCEPTION THROTTLE ───────────────────────────────────────────────────

class _ExceptionThrottle:
    """
    Gioi han tan suat log loi lap lai (chong log spam va log file tang vo han).

    Neu cung 1 loai loi xuat hien > MAX_PER_WINDOW lan trong WINDOW_S giay:
      - Bat dau suppress va chi log tom tat moi SUMMARY_INTERVAL_S giay.
      - Reset khi het cua so thoi gian.

    Dung: self_heal.exc_throttle.log("SCAN", err) thay vi print truc tiep.
    """
    MAX_PER_WINDOW   = 10     # Max log truoc khi suppress
    WINDOW_S         = 300    # Cua so 5 phut
    SUMMARY_INTERVAL_S = 60   # In summary moi phut khi dang suppress

    def __init__(self):
        self._counts: dict = {}    # key -> {'count': int, 'window_start': float,
                                   #         'suppressed': int, 'last_summary': float}
        self._lock = _threading.Lock()

    def log(self, tag: str, exc: Exception = None, msg: str = None) -> bool:
        """
        Ghi log loi voi throttle. Tra ve True neu log duoc in, False neu bi suppress.
        tag: ten component (vd: "SCAN", "GEMINI", "GITLAB")
        """
        key      = f"{tag}:{type(exc).__name__ if exc else 'generic'}"
        now      = time.time()
        _msg     = msg or (f"{type(exc).__name__}: {str(exc)[:80]}" if exc else tag)

        with self._lock:
            rec = self._counts.setdefault(key, {
                'count': 0, 'window_start': now,
                'suppressed': 0, 'last_summary': 0.0
            })

            # Reset neu het cua so
            if now - rec['window_start'] >= self.WINDOW_S:
                rec.update({'count': 0, 'window_start': now,
                            'suppressed': 0, 'last_summary': 0.0})

            rec['count'] += 1

            if rec['count'] <= self.MAX_PER_WINDOW:
                # Chua qua nguong — log binh thuong
                try:
                    print(f"[{tag}] {_msg}", flush=True)
                except Exception:
                    pass
                return True

            # Da qua nguong — suppress
            rec['suppressed'] += 1
            if now - rec['last_summary'] >= self.SUMMARY_INTERVAL_S:
                rec['last_summary'] = now
                try:
                    print(f"[{tag}][THROTTLE] Loi '{key}' da xay ra "
                          f"{rec['suppressed']} lan trong "
                          f"{(now - rec['window_start'])/60:.0f}phut — "
                          f"suppress de giam spam log", flush=True)
                except Exception:
                    pass
            return False


# ── [11] SELF-HEAL REPORTER ───────────────────────────────────────────────────

class _SelfHealReporter:
    """
    Thu thap va expose metrics cua toan bo he thong self-heal.
    Duoc tich hop vao /health endpoint cua cloud keepalive server.

    report() tra ve dict co the JSON-serialize de /health hien thi.
    """

    def __init__(self, self_heal_ref):
        self._sh = self_heal_ref   # tham chieu den _SelfHeal facade

    def report(self) -> dict:
        """Tra ve dict metrics hien tai."""
        sh = self._sh
        try:
            cb_states = {
                name: cb.state
                for name, cb in sh._cbs.items()
            }
        except Exception:
            cb_states = {}

        try:
            ram_mb = sh.health.last_ram_mb
        except Exception:
            ram_mb = 0.0

        try:
            net_ok = sh.network._last_ok
        except Exception:
            net_ok = None

        try:
            api_counts = {
                name: {
                    'rpm': sh.throttle.rpm_count(name),
                    'rpd': sh.throttle.rpd_count(name),
                }
                for name in sh.throttle._calls
            }
        except Exception:
            api_counts = {}

        try:
            thread_status = {}
            with sh.thread_watchdog._lock:
                for name, rec in sh.thread_watchdog._registry.items():
                    t = rec.get('thread')
                    thread_status[name] = 'alive' if (t and t.is_alive()) else 'dead'
        except Exception:
            thread_status = {}

        return {
            'self_heal_version': 2,
            'ram_mb':            round(ram_mb, 1),
            'network_ok':        net_ok,
            'circuit_breakers':  cb_states,
            'api_call_counts':   api_counts,
            'thread_status':     thread_status,
            'started':           sh._started,
        }


# ── [SELF-HEAL FACADE v2] ─────────────────────────────────────────────────────

class _SelfHeal:
    """
    Facade duy nhat cho toan bo he thong self-healing v2.
    Cac component la thuoc tinh public de code hien co co the truy cap truc tiep.

    Dung:
        self_heal.start()
        self_heal.cb("gemini").call(fn, *args)
        self_heal.network.check()
        self_heal.db_recovery.rotate_backup(db)
        self_heal.db_recovery.recover()
        self_heal.throttle.record("gemini")
        self_heal.throttle.wait_if_needed("gemini")
        self_heal.exc_throttle.log("SCAN", err)
        self_heal.snapshotter.save({'api_calls': api_calls})
        self_heal.snapshotter.load()
        self_heal.reporter.report()
        self_heal.thread_watchdog.register("health-mon", factory_fn)
    """

    def __init__(self):
        self.health         = _HealthMonitor()
        self.mem_guard      = _MemoryGuard()
        self.network        = _NetworkGuard()
        self.restarter      = _CrashRestarter()
        self.thread_watchdog = _ThreadWatchdog()
        self.snapshotter    = _StateSnapshotter()
        self.throttle       = _ApiRateThrottle()
        self.exc_throttle   = _ExceptionThrottle()
        self._db_recovery: _DBRecovery | None = None
        self._cbs: dict[str, _CircuitBreaker] = {}
        self._started   = False
        self._orig_check = self.health._check

        # Patch _HealthMonitor._check de tu dong goi mem_guard.record()
        def _patched_check():
            self._orig_check()
            self.mem_guard.record(self.health.last_ram_mb)
        self.health._check = _patched_check

        # reporter phai init SAU cac component (can tham chieu self)
        self.reporter = _SelfHealReporter(self)

    def _init_db_recovery(self):
        try:
            import __main__ as _m
            _dbf = getattr(_m, 'DB_FILE', None) or globals().get('DB_FILE', '/tmp/xauusd_m5_news.json')
            self._db_recovery = _DBRecovery(_dbf)
        except Exception as _e:
            self._db_recovery = _DBRecovery('/tmp/xauusd_m5_news.json')
            print(f"[SELF-HEAL] DB_FILE fallback: {_e}", flush=True)

    @property
    def db_recovery(self) -> _DBRecovery:
        if self._db_recovery is None:
            self._init_db_recovery()
        return self._db_recovery

    def cb(self, name: str,
           fail_threshold: int = _CircuitBreaker.FAIL_THRESHOLD,
           open_timeout_s: float = _CircuitBreaker.OPEN_TIMEOUT_S) -> _CircuitBreaker:
        if name not in self._cbs:
            self._cbs[name] = _CircuitBreaker(name, fail_threshold, open_timeout_s)
        return self._cbs[name]

    def _register_background_threads(self):
        """
        Dang ky cac daemon thread vao ThreadWatchdog de tu dong restart neu chet.
        """
        # HealthMonitor thread
        def _restart_health():
            self.health._stop.clear()
            t = _threading.Thread(
                target=self.health._loop, name="health-monitor", daemon=True
            )
            t.start()
            self.thread_watchdog.track("health-monitor", t)
            return t
        self.thread_watchdog.register("health-monitor", _restart_health)
        self.thread_watchdog.track("health-monitor", self.health._thread)

    def start(self):
        """
        Khoi chay tat ca background component.
        An toan khi goi nhieu lan (chi start 1 lan).
        [v2] Tu dong goi _patch_save_db_with_backup() — khong can goi thu cong.
        [FIX] Sync throttle limits tu RPM_LIMIT/RPD_LIMIT global sau khi da load.
        """
        if self._started:
            return
        self._started = True
        self._init_db_recovery()
        # [FIX] Dong bo gioi han rate voi KeyRotationManager thuc te
        try:
            self.throttle._rpm_limit = RPM_LIMIT
            self.throttle._rpd_limit = RPD_LIMIT
        except Exception:
            pass
        self.health.start()
        self.thread_watchdog.start()
        self._register_background_threads()

        # [v2 FIX] Goi patch save_db ngay tai day, khong con phu thuoc goi thu cong
        _patch_save_db_with_backup()

        print("[SELF-HEAL] ===== AUTO SELF-HEAL v2 DA KHOI DONG =====", flush=True)
        print(f"  [SELF-HEAL]  1. HealthMonitor     : ON  (moi {_HealthMonitor.INTERVAL_S}s)", flush=True)
        print(f"  [SELF-HEAL]  2. CircuitBreaker    : ON  (theo yeu cau)", flush=True)
        print(f"  [SELF-HEAL]  3. MemoryGuard       : ON  (leak >{_MemoryGuard.LEAK_THRESHOLD_MB}MB)", flush=True)
        print(f"  [SELF-HEAL]  4. NetworkGuard      : ON  (probe moi {_NetworkGuard.CHECK_INTERVAL_S}s)", flush=True)
        print(f"  [SELF-HEAL]  5. DBRecovery        : ON  ({_DBRecovery.N_BACKUPS} backup xoay vong)", flush=True)
        _env = BOT_ENV  # Dung global BOT_ENV (da auto-detect theo OS)
        _cr  = f"ON  (max {_CrashRestarter.MAX_RESTARTS}/{_CrashRestarter.WINDOW_S}s)" \
               if _env == 'PC' else f"ON (max {_CrashRestarter.MAX_RESTARTS}/{_CrashRestarter.WINDOW_S}s - bat tren ca cloud)"
        print(f"  [SELF-HEAL]  6. CrashRestarter    : {_cr}", flush=True)
        print(f"  [SELF-HEAL]  7. ThreadWatchdog    : ON  (moi {_ThreadWatchdog.CHECK_INTERVAL_S}s)", flush=True)
        print(f"  [SELF-HEAL]  8. StateSnapshotter  : ON  (moi {_StateSnapshotter.INTERVAL_S}s)", flush=True)
        print(f"  [SELF-HEAL]  9. ApiRateThrottle   : ON  (sliding window RPM/RPD)", flush=True)
        print(f"  [SELF-HEAL] 10. ExceptionThrottle : ON  (max {_ExceptionThrottle.MAX_PER_WINDOW}/5min)", flush=True)
        print(f"  [SELF-HEAL] 11. SelfHealReporter  : ON  (/health endpoint)", flush=True)
        print("[SELF-HEAL] ================================================", flush=True)

    def network_retry(self, fn, *args,
                      max_attempts: int = 3,
                      base_wait_s: float = 5.0,
                      cb_name: str = None,
                      **kwargs):
        """
        Wrapper retry voi exponential backoff VA kiem tra mang.
        Co the ket hop voi CircuitBreaker (truyen cb_name).
        [FIX] Dung _interruptible_sleep de SIGTERM thoat ngay trong khi cho retry.
        """
        circuit  = self.cb(cb_name) if cb_name else None
        last_exc = None
        wait     = base_wait_s
        for attempt in range(1, max_attempts + 1):
            try:
                if circuit and not circuit.allow():
                    print(f"[SELF-HEAL] CB {cb_name} OPEN — bo qua retry", flush=True)
                    return None
                result = fn(*args, **kwargs)
                if circuit:
                    circuit.on_success()
                return result
            except Exception as _e:
                last_exc = _e
                if circuit:
                    circuit.on_failure(_e)
                _cls    = type(_e).__name__
                _is_net = any(kw in _cls.lower() for kw in
                              ('connect', 'timeout', 'network', 'ssl', 'socket'))
                if _is_net and attempt < max_attempts:
                    print(f"[SELF-HEAL] Loi mang lan {attempt}: {_cls} "
                          f"— kiem tra ket noi...", flush=True)
                    if not self.network.check():
                        self.network.wait_for_network(timeout_s=60.0)
                print(f"[SELF-HEAL] Retry {attempt}/{max_attempts} "
                      f"sau {wait:.0f}s ({_cls})", flush=True)
                if attempt < max_attempts:
                    try:
                        _interruptible_sleep(wait)
                    except Exception:
                        time.sleep(wait)
                    wait = min(wait * 2, 60.0)
        raise last_exc


# ── Singleton toan cuc ───────────────────────────────────────────────────────
self_heal = _SelfHeal()

# ── Tich hop vao save_db: tu dong backup truoc khi ghi ──────────────────────
# [v2] Duoc goi tu self_heal.start() — khong can patch thu cong.
_save_db_patched = False

def _patch_save_db_with_backup():
    global _save_db_patched
    if _save_db_patched:
        return
    try:
        import __main__ as _mod
        _orig_save = getattr(_mod, 'save_db', None)
        if _orig_save is None:
            # [FIX 6] save_db chua duoc dinh nghia (co the goi truoc khi ham nay ton tai)
            # Bo qua patch an toan — se duoc goi lai qua self_heal.start() trong main()
            print("[SELF-HEAL] save_db() chua ton tai — bo qua patch (se thu lai trong start())", flush=True)
            return

        def _save_db_wrapped(db: list, **kwargs) -> bool:
            if not self_heal.db_recovery.validate(db):
                print("[SELF-HEAL][SAVE] DB KHONG HOP LE — tu choi ghi de bao ve du lieu!",
                      flush=True)
                return False
            self_heal.db_recovery.rotate_backup(db)
            return _orig_save(db, **kwargs)

        _mod.save_db = _save_db_wrapped
        _save_db_patched = True
        print("[SELF-HEAL] save_db() da duoc wrap voi auto-backup + validate", flush=True)
    except Exception as _pe:
        print(f"[SELF-HEAL] Khong the patch save_db: {_pe}", flush=True)


# ── Exception hook toan cuc (backup cuoi cung) ───────────────────────────────

print("[SELF-HEAL] Module AUTO SELF-HEAL v2 da duoc nap — goi self_heal.start() trong main()",
      flush=True)

# ============================================================
# [END AUTO SELF-HEAL v2]
# ============================================================


# --- [THONG SO BAO MAT] ---
# === API KEYS & CONFIG: doc tu bien moi truong (khong hardcode key trong code) ===
#
# Cach dat bien moi truong:
#   PC         : tao file .env hoac export trong terminal
#   HuggingFace: vao Space Settings -> Variables and secrets -> them tung bien
#
# Cac bien bat buoc:
#   GEMINI_KEY_1  .. GEMINI_KEY_10  : Gemini API keys (chi can it nhat 1 key)
#   GITLAB_TOKEN                    : GitLab Personal Access Token (scope: api)
#   GITLAB_PROJECT_ID               : ID du an GitLab (tim o Settings > General)
#   GITLAB_BRANCH                   : Branch luu file (default: main)
#
# Bien tuy chon (danh cho cloud — PythonAnywhere hoac AlwaysData):
#   BOT_ENV                         : PC | PYTHONANYWHERE | ALWAYSDATA
#                                     (de PC co the ping wake khi PC tat)
#   PYTHONANYWHERE_APP_URL          : URL web app PythonAnywhere, vd:
#                                     https://o0full.pythonanywhere.com
#   ALWAYSDATA_APP_URL              : (legacy) URL Service alwaysdata
#   PORT                            : port HTTP server noi bo (default 8300;
#                                     PythonAnywhere web app dung WSGI, khong
#                                     dung PORT truc tiep; chi dung cho /ping /logs)
#   IP                              : dia chi bind (default "::")
#   PC_HEARTBEAT_URL                : (legacy, khong dung nua)

# --- Load .env neu co (tren PC local) ---
try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except ImportError:
    pass  # tren Render/Linux khong can dotenv (bien moi truong dat trong alwaysdata Dashboard)

def _load_gemini_keys() -> list:
    """
    Doc Gemini keys tu bien moi truong GEMINI_KEY_<N>.
    [UNLIMITED] Quet tu N=1 den het — khong gioi han 10 key.
    Tim tat ca GEMINI_KEY_* trong env, sort theo so thu tu.
    Ho tro ca: GEMINI_KEY_1 ... GEMINI_KEY_50 (hoac hon).
    """
    seen_indices = []
    for name, val in os.environ.items():
        m = re.match(r'^GEMINI_KEY_(\d+)$', name)
        if m:
            idx = int(m.group(1))
            v = val.strip()
            if v:
                seen_indices.append((idx, v))
    # Sort theo index de thu tu key nhat quan
    seen_indices.sort(key=lambda x: x[0])
    keys = [v for _, v in seen_indices]
    if not keys:
        raise RuntimeError(
            "Khong tim thay Gemini API key! "
            "Dat bien moi truong GEMINI_KEY_1 (va tuy chon GEMINI_KEY_2, _3, ...)."
        )
    indices_str = ", ".join(str(i) for i, _ in seen_indices)
    print(f"[CONFIG] Da load {len(keys)} Gemini key(s) tu bien moi truong (indices: {indices_str}).")
    return keys

GEMINI_API_KEYS = _load_gemini_keys()

def _load_keys_by_prefix(prefix: str) -> list:
    """
    [GROQ/TAVILY] Doc key tu bien moi truong <PREFIX>_<N> (vd GROQ_KEY_1, TAVILY_KEY_1).
    Dung chung logic voi _load_gemini_keys() nhung tong quat cho prefix bat ky,
    khong raise loi neu rong (goi cho la quyet dinh co bat tinh nang hay khong).
    """
    seen_indices = []
    _pat = re.compile(rf'^{re.escape(prefix)}_(\d+)$')
    for name, val in os.environ.items():
        m = _pat.match(name)
        if m:
            v = val.strip()
            if v:
                seen_indices.append((int(m.group(1)), v))
    seen_indices.sort(key=lambda x: x[0])
    keys = [v for _, v in seen_indices]
    if keys:
        indices_str = ", ".join(str(i) for i, _ in seen_indices)
        print(f"[CONFIG] Da load {len(keys)} {prefix} key(s) tu bien moi truong (indices: {indices_str}).")
    return keys

# --- [GROQ MODEL] openai/gpt-oss-120b + Tavily search tool ---
# Uu tien chay tren PC (xem call_ai_priority() router ben duoi call_gemini_priority).
# Can CA HAI: GROQ_KEY_1.. (Groq API, https://console.groq.com) VA
#             TAVILY_KEY_1.. (Tavily Search API, https://app.tavily.com)
# Neu thieu 1 trong 2 -> tinh nang Groq tu dong TAT, bot van chay binh thuong voi Gemini.
GROQ_API_KEYS   = _load_keys_by_prefix("GROQ_KEY")
TAVILY_API_KEYS = _load_keys_by_prefix("TAVILY_KEY")
GROQ_ENABLED    = bool(GROQ_API_KEYS) and bool(TAVILY_API_KEYS)
if GROQ_API_KEYS and not TAVILY_API_KEYS:
    print("[CONFIG] Co GROQ_KEY_* nhung THIEU TAVILY_KEY_* -> TAT model Groq (can Tavily de search).")
elif TAVILY_API_KEYS and not GROQ_API_KEYS:
    print("[CONFIG] Co TAVILY_KEY_* nhung THIEU GROQ_KEY_* -> TAT model Groq.")

# --- GitLab config ---
GITLAB_TOKEN      = os.environ.get("GITLAB_TOKEN", "").strip()
GITLAB_PROJECT_ID = os.environ.get("GITLAB_PROJECT_ID", "").strip()
GITLAB_BRANCH     = os.environ.get("GITLAB_BRANCH", "").strip() or "main"
GITLAB_API_BASE   = "https://gitlab.com/api/v4"

# --- Cloud (PythonAnywhere / AlwaysData) / Heartbeat config ---
# Neu bot chay tren PC: gui heartbeat len GitLab dinh ky de cloud biet PC dang chay.
# Cloud doc heartbeat.json tu GitLab, neu PC dang chay thi throttle / ngu sau.
# PC tat -> cloud tu tiep tuc lai binh thuong.
#
# PYTHONANYWHERE_APP_URL : URL web app PythonAnywhere (de PC co the ping khi can)
# ALWAYSDATA_APP_URL     : (legacy) URL Service alwaysdata
# PC_HEARTBEAT_URL       : (legacy — khong dung nua, giu lai de tuong thich nguoc)
PYTHONANYWHERE_APP_URL = os.environ.get("PYTHONANYWHERE_APP_URL", "").strip()  # vd: https://o0full.pythonanywhere.com
ALWAYSDATA_APP_URL     = os.environ.get("ALWAYSDATA_APP_URL", "").strip()       # legacy
PC_HEARTBEAT_URL       = os.environ.get("PC_HEARTBEAT_URL", "").strip()         # legacy, khong dung

# [AUTO] URL cloud dang active — uu tien PythonAnywhere, fallback AlwaysData (legacy)
CLOUD_APP_URL = PYTHONANYWHERE_APP_URL or ALWAYSDATA_APP_URL

# --- [NHAN DANG MOI TRUONG CHAY] ---
# BOT_ENV = "PC"             : chay tren may tinh ca nhan (Windows/Linux)
# BOT_ENV = "RENDER"         : chay tren render.com
# BOT_ENV = "PYTHONANYWHERE" : chay tren pythonanywhere.com
# BOT_ENV = "ALWAYSDATA"     : (legacy) chay tren alwaysdata.com
# BOT_ENV = "GITHUB"         : chay tren GitHub Actions (cronjob)
#
# [AUTO-DETECT] Thu tu uu tien:
#   1. Env var BOT_ENV dat tuong minh -> dung gia tri do
#   2. GitHub Actions tu dong set GITHUB_ACTIONS=true -> "GITHUB"
#   3. Render tu dong set env RENDER=true -> "RENDER"
#   4. PythonAnywhere tu dong set PYTHONANYWHERE_SITE -> "PYTHONANYWHERE"
#   5. Windows -> "PC"
#   6. Linux/Mac khac -> "RENDER" (cloud mac dinh)
import platform as _platform_detect
_BOT_ENV_RAW = os.environ.get("BOT_ENV", "").strip().upper()
if _BOT_ENV_RAW:
    BOT_ENV = _BOT_ENV_RAW
elif os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
    BOT_ENV = "GITHUB"
    print("[CONFIG] BOT_ENV chua dat → tu dong phat hien: GITHUB (GitHub Actions)")
elif os.environ.get("RENDER", "").strip():
    BOT_ENV = "RENDER"
    print(f"[CONFIG] BOT_ENV chua dat → tu dong phat hien: RENDER "
          f"(env RENDER={os.environ.get('RENDER')})")
elif os.environ.get("PYTHONANYWHERE_SITE", "").strip():
    BOT_ENV = "PYTHONANYWHERE"
    print(f"[CONFIG] BOT_ENV chua dat → tu dong phat hien: PYTHONANYWHERE "
          f"(env PYTHONANYWHERE_SITE={os.environ.get('PYTHONANYWHERE_SITE')})")
elif _platform_detect.system() == "Windows":
    BOT_ENV = "PC"
    print("[CONFIG] BOT_ENV chua dat → tu dong phat hien: PC (Windows)")
else:
    BOT_ENV = "RENDER"
    print(f"[CONFIG] BOT_ENV chua dat → tu dong phat hien: RENDER "
          f"(HeDieuHanh={_platform_detect.system()}) — neu dang chay PC Linux, "
          f"hay dat BOT_ENV=PC trong environment.")
if BOT_ENV not in ("PC", "RENDER", "PYTHONANYWHERE", "ALWAYSDATA", "GITHUB"):
    print(f"[CONFIG] CANH BAO: BOT_ENV='{BOT_ENV}' khong hop le "
          f"(chi PC/RENDER/PYTHONANYWHERE/ALWAYSDATA/GITHUB) — coi nhu 'PC'.")
    BOT_ENV = "PC"
print(f"[CONFIG] BOT_ENV = {BOT_ENV}")

# [AUTO - CLOUD PLATFORM HELPER] IS_CLOUD dung cho toan bo logic "luon bat"
# (self-heal, GitLab sync, idle-khi-PC-dang-chay, RSS scan-interval gate...).
# RENDER/GITHUB = cloud chinh; PYTHONANYWHERE/ALWAYSDATA giu lai de tuong thich nguoc.
IS_RENDER         = (BOT_ENV == "RENDER")
IS_PYTHONANYWHERE = (BOT_ENV == "PYTHONANYWHERE")
IS_ALWAYSDATA     = (BOT_ENV == "ALWAYSDATA")   # legacy
IS_GITHUB         = (BOT_ENV == "GITHUB")
IS_CLOUD          = IS_RENDER or IS_PYTHONANYWHERE or IS_ALWAYSDATA or IS_GITHUB
# [CRON] AlwaysData / GitHub Actions chay theo cronjob: moi run xu ly toi da
# CRON_MAX_ITEMS tin trong toi da CRON_MAX_RUNTIME_S giay roi thoat.
# PC/Render: False (giu nguyen).
IS_CRON_MODE      = IS_ALWAYSDATA or IS_GITHUB   # True: bot chay 1-shot qua cron
CRON_MAX_ITEMS    = int(os.environ.get("CRON_MAX_ITEMS", "").strip() or "3")       # Toi da so tin cham 1 run
CRON_MAX_RUNTIME_S = int(os.environ.get("CRON_MAX_RUNTIME_S", "").strip() or "1800")  # Toi da thoi gian 1 run (30 phut)

# [GOOGLE APPS SCRIPT PROXY - CLOUD ONLY] Uu tien cao nhat cho Google News.
# Script chay tren Google server -> Google khong block chinh no -> data real-time.
# Deploy tai script.google.com -> Web app -> Anyone -> lay URL dang:
#   https://script.google.com/macros/s/<ID>/exec
# Dat env var GOOGLE_SCRIPT_RSS_URL tren alwaysdata.
# Neu chua set -> fallback xuong feed2json/rss2json nhu cu.
GOOGLE_SCRIPT_RSS_URL = os.environ.get("GOOGLE_SCRIPT_RSS_URL", "").strip()
if IS_CLOUD and GOOGLE_SCRIPT_RSS_URL:
    print(f"[CONFIG] GOOGLE_SCRIPT_RSS_URL = {GOOGLE_SCRIPT_RSS_URL[:60]}... (Google Script proxy bat)")

# [GEMINI PROXY - CLOUD ONLY] Proxy de tranh loi geo-block khi goi Gemini API
# tu server cloud (400 FAILED_PRECONDITION "User location is not supported").
# Chi ap dung cho IS_CLOUD; PC goi thang Gemini API binh thuong.
#
# Thu tu uu tien (trong _build_genai_client()):
#   1. GEMINI_PROXY_URL env var tuong minh (Cloudflare Worker hoac custom)
#   2. GOOGLE_SCRIPT_RSS_URL (Google Apps Script — cung script voi RSS,
#      can cap nhat doPost/doGet de ho tro Gemini pathInfo routing)
#   3. Khong proxy (chi dung cho PC hoac server khong bi geo-block)
#
# [DEFAULT = ""] Khong con hardcode CF Worker URL. Neu de trong env var:
#   bot tu fallback sang GOOGLE_SCRIPT_RSS_URL (Google Script proxy).
#   Muon dung CF Worker rieng: dat GEMINI_PROXY_URL=https://your.workers.dev/
GEMINI_PROXY_URL = os.environ.get("GEMINI_PROXY_URL", "").strip() if IS_CLOUD else ""
if IS_CLOUD:
    _gemini_proxy_display = GEMINI_PROXY_URL or GOOGLE_SCRIPT_RSS_URL or "(khong co — co the bi geo-block!)"
    _gemini_proxy_src     = ("GEMINI_PROXY_URL" if GEMINI_PROXY_URL
                             else ("GOOGLE_SCRIPT_RSS_URL (fallback)" if GOOGLE_SCRIPT_RSS_URL
                             else "NONE"))
    print(f"[CONFIG] Gemini proxy = {_gemini_proxy_display[:70]} [{_gemini_proxy_src}]")

# --- [NHAN DANG PHIEN CHAY] ---
_session_env_label = ("💻 PHIEN NAY: PC DANG CHAY" if BOT_ENV == "PC"
                      else f"☁️  PHIEN NAY: {BOT_ENV} DANG CHAY")
print(f"[SESSION] {'='*45}")
print(f"[SESSION] {_session_env_label}")
print(f"[SESSION] {'='*45}")

# --- [CLOUD KEEPALIVE CONFIG - PYTHONANYWHERE] ---
# PythonAnywhere Always-On Task tu dong restart neu script chet.
# Khong can self-ping de "giu song"; HTTP server /ping /status /logs van huu ich.
#
#   Setup PythonAnywhere:
#     Dashboard > Tasks > Always-on task > Command: python V88_Bot_News.py
#     Dashboard > Web > (tuy chon) Web app WSGI proxy sang port noi bo neu can /logs tu ngoai
#     Dat bien moi truong trong .env hoac qua "Files" tren PythonAnywhere.
#     BOT_ENV duoc tu dong phat hien qua bien PYTHONANYWHERE_SITE (khong can dat tay).
#
# /ping  : health check
# /status: xem trang thai bot nhanh
# /logs  : xem log realtime
CLOUD_PORT     = int(os.environ.get("PORT", "8300"))
CLOUD_BIND_IP  = os.environ.get("IP", "::").strip()

#   Model chinh: Gemini 3.8 Flash (quota free tier — kiem tra lai tren AI Studio
#     sau khi nang cap, vi day la model moi nen han muc co the khac ban truoc):
#   Co the override bang env var GEMINI_MODEL neu Google doi ten model.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip() or "models/gemini-3.8-flash"

# --- [MODEL DU PHONG] ---
# Khi TAT CA key cua model chinh (GEMINI_MODEL) het slot (RPD exhausted /
# penalty dai — xem KeyRotationManager.acquire_next()), bot se tu dong nhay
# sang model du phong nay, dung CHUNG bo GEMINI_API_KEYS nhung RPD/RPM va
# file luu quota RIENG BIET (xem key_manager_fallback + rpd_*(tag="lite")).
#   Model du phong: Gemini 3.5 Flash-Lite (nhanh + re nhat trong dong 3.5,
#     phu hop lam phao du phong khi model chinh het quota).
# Co the override bang env var GEMINI_MODEL_FALLBACK neu Google doi ten model.
GEMINI_MODEL_FALLBACK = (
    os.environ.get("GEMINI_MODEL_FALLBACK", "").strip()
    or "models/gemini-3.5-flash-lite"
)

# --- [SANDBOX TOGGLE] Bat/tat Code Execution toan cuc ---
# True  = cho phep sandbox Code Execution (heavy news chay code Python de tinh toan)
# False = tat sandbox hoan toan, LUON dung Thinking (nhanh, it timeout, du chinh xac)
# Override qua env var: ENABLE_SANDBOX=true / ENABLE_SANDBOX=false
# Mac dinh: False (thinking chuan, tranh 524 timeout CF Worker tren cloud)
ENABLE_SANDBOX: bool = os.environ.get("ENABLE_SANDBOX", "false").strip().lower() == "true"

# --- [CLOUD FIX] DB_FILE va PATH_EVAL_HISTORY ---
# alwaysdata.com free tier: thu muc hien tai co the read-only hoac bi reset.
# /tmp luon co quyen ghi tren Linux (ephemeral, reset khi restart) — an toan
# cho ALWAYSDATA (khong data-loss vi da co GitLab backup/sync).
# [AUTO] Co the override hoan toan qua V88_DATA_DIR neu /tmp khong phu hop
# tren mot so goi hosting alwaysdata cu the (hiem, nhung de phong).
# PC: giu o thu muc hien tai nhu cu.
_V88_DATA_DIR = os.environ.get("V88_DATA_DIR", "").strip().rstrip("/\\")
if _V88_DATA_DIR:
    DB_FILE               = f"{_V88_DATA_DIR}/xauusd_m5_news.json"
    PATH_EVAL_HISTORY     = f"{_V88_DATA_DIR}/predator_eval_history.json"
    BLACKLIST_FILE        = f"{_V88_DATA_DIR}/dedup_blacklist.json"
elif _platform.system() != "Windows" and IS_CLOUD:
    DB_FILE               = "/tmp/xauusd_m5_news.json"
    PATH_EVAL_HISTORY     = "/tmp/predator_eval_history.json"
    BLACKLIST_FILE        = "/tmp/dedup_blacklist.json"
else:
    DB_FILE               = "xauusd_m5_news.json"
    PATH_EVAL_HISTORY     = "predator_eval_history.json"
    BLACKLIST_FILE        = "dedup_blacklist.json"
print(f"[CONFIG] DB_FILE = {DB_FILE}")
print(f"[CONFIG] BLACKLIST_FILE = {BLACKLIST_FILE}")
LOCK_SECONDS = 60  # [V7 THINKING] tang tu 30s: thinking call co the mat 80s, can buffer lon hon

# --- [M5 LOCK EXCEPTION — AI WORK TIMEOUT] ---
# Neu AI dang xu ly 1 tin (da goi Gemini), M5 lock KHONG ngat giua chung.
# Bot doi AI xong han moi cho phep lock co hieu luc.
# Neu AI lam viec qua lau (lag / treo), timeout sau AI_WORK_TIMEOUT giay:
#   -> danh dau tin do ERROR, retry o vong sau. Tranh bot bi do mai mai.
AI_WORK_TIMEOUT = 240   # [V7 THINKING] tang tu 180s: thinking(90s) + compress(60s) + buffer = 240s

# --- [PHASE2 HARD TIMEOUT - AUTO] ---
# AI_WORK_TIMEOUT o tren CHI la do sau khi xong (post-hoc) — khong the ngat
# 1 lan goi dang chay, nen neu call_ai_priority() bi treo that su (vong lap
# retry TPM/RPM/503 ben trong keo dai), CA VONG LAP CHINH (RSS scan + cham
# cac tin khac) se bi dong bang theo, vi truoc day goi ham nay hoan toan
# dong bo (blocking) tren 1 thread duy nhat.
#
# Gio: goi call_ai_priority() qua ThreadPoolExecutor + future.result(timeout=...)
# de THUC SU cuong che (enforce) muc thoi gian toi da. Neu vuot qua
# PHASE2_HARD_TIMEOUT_S (mac dinh 900s = 15 phut) ma van chua co ket qua:
#   - BO CUOC cho (khong doi thread do nua) — thread cu van chay ngam trong
#     nen (Python khong the kill thread), nhung KHONG con chan vong lap chinh.
#   - Tin do duoc danh dau ERROR (retry sau), vong lap chinh LAP TUC tiep
#     tuc quet RSS / cham cac tin khac ngay, khong phai cho.
#   - Neu Buoc 1 (gom du lieu qua Tavily/Gemini search) DA xong truoc khi
#     Buoc 2 (goi AI cham diem) bi treo, noi dung Buoc 1 do se duoc CACHE
#     lai vao DB (truong _cached_gather) — lan cham lai vong sau se BO QUA
#     Buoc 1, dung thang noi dung da cache, chi can goi lai Buoc 2.
PHASE2_HARD_TIMEOUT_S = int(os.environ.get("PHASE2_HARD_TIMEOUT_S", "900"))  # 15 phut

# --- [AUTO - CROSS-INSTANCE PROCESSING CLAIM] ---
# Van de: khi PC vua bat len dung luc cloud (alwaysdata) dang giua chung cham
# 1 tin (Buoc 1+2 chua xong, chua luu ket qua) — cloud can toi da CLOUD_IDLE_SLEEP
# giay (mac dinh 120s) moi phat hien PC qua heartbeat.json va idle lai. Trong
# khoang cho do, PC co the vo tinh cham TRUNG tin ma cloud dang xu ly -> ai
# xong truoc luu truoc, cong suc cua ben con lai (du co the thanh cong) bi
# lang phi vi tin da chuyen sang DONE.
#
# Giai phap: 1 file nho tren GitLab (processing_claims.json) ghi nhan tin nao
# dang duoc instance nao xu ly ("by": BOT_ENV, "ts": epoch). Truoc khi chon
# batch de cham, moi instance PULL file nay va LOAI BO khoi active_queue moi
# tin dang duoc INSTANCE KHAC claim (con "tuoi" — chua qua PROCESSING_CLAIM_STALE_S
# giay). Sau khi chon xong batch, PUSH claim cho dung cac tin trong batch do;
# sau khi ca batch xu ly xong (thanh cong/loi/timeout deu tinh), RELEASE lai.
#
# PROCESSING_CLAIM_STALE_S: an toan du phong neu 1 instance crash giua chung
# ma khong kip release — claim tu het han sau khoang thoi gian nay, instance
# con lai duoc phep lay lai tin do. Phai > PHASE2_HARD_TIMEOUT_S (thoi gian
# xu ly toi da 1 tin) de khong bao gio "cuop" tin dang xu ly hop le.
PROCESSING_CLAIM_STALE_S  = PHASE2_HARD_TIMEOUT_S + 120
PROCESSING_CLAIMS_FILENAME = "processing_claims.json"

# Executor dung chung, tai su dung qua cac vong lap (khong tao moi moi lan —
# tranh leak thread). max_workers > 1 de: neu 1 tin bi treo qua han (bo cuoc
# cho no), tin TIEP THEO trong batch/vong lap sau van co the chay tren 1
# worker khac ngay, khong bi ket cung 1 slot voi thread da bo hoang.
_ai_call_executor = _cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="ai_call")

# --- [TEST MODE] ---
TEST_MODE = False

# --- [GIOI HAN GOI FREE API] ---
# Gemini 3.5 Flash (model CHINH, Free Tier — theo thong tin quota moi nhat):
#   RPM  = 5   (requests per minute moi key)
#   RPD  = 20  (requests per day moi key)
#   TPM  = 250,000 (tokens per minute moi key)
# NOTE: RPD thap (20/ngay/key) -> can nhieu key de hoat dong ca ngay.
#       Voi 10 keys: tong RPD = 200 calls/ngay.
# Co the override bang env var de linh hoat khi Google thay doi quota:
#   GEMINI_RPM_LIMIT, GEMINI_RPD_LIMIT, GEMINI_TPM_LIMIT, GEMINI_MIN_DELAY
RPM_LIMIT = int(os.environ.get("GEMINI_RPM_LIMIT", "").strip() or "5")      # requests/minute moi key
RPD_LIMIT = int(os.environ.get("GEMINI_RPD_LIMIT", "").strip() or "20")     # requests/day moi key
TPM_LIMIT = int(os.environ.get("GEMINI_TPM_LIMIT", "").strip() or "250000") # tokens/minute moi key

# --- [GIOI HAN MODEL DU PHONG — Gemini 3.1 Flash Lite] ---
# Quota free tier cua model du phong (RPM=15 | RPD=500 | TPM=250,000/key) —
# RONG HON HAN model chinh nen dong vai tro "phao du phong" chinh cho ca ngay
# khi model chinh (RPD=20/key) can kiet nhanh. Override qua env var
# GEMINI_*_FALLBACK — nap tu .env (PC, qua load_dotenv() o tren) hoac tu
# Environment Variables cua alwaysdata, giong het co che cua model chinh
# (GEMINI_RPM_LIMIT/GEMINI_RPD_LIMIT/GEMINI_TPM_LIMIT).
RPM_LIMIT_FALLBACK = int(os.environ.get("GEMINI_RPM_LIMIT_FALLBACK", "").strip() or "15")      # requests/minute moi key (fallback)
RPD_LIMIT_FALLBACK = int(os.environ.get("GEMINI_RPD_LIMIT_FALLBACK", "").strip() or "500")     # requests/day moi key (fallback)
TPM_LIMIT_FALLBACK = int(os.environ.get("GEMINI_TPM_LIMIT_FALLBACK", "").strip() or "250000")  # tokens/minute moi key (fallback)
MIN_DELAY_BETWEEN_CALLS = float(os.environ.get("GEMINI_MIN_DELAY", "").strip() or "6.0")  # giay giua cac call

# --- [GROQ MODEL CONFIG] openai/gpt-oss-120b tren Groq.com ---
# Groq free tier chinh thuc (console.groq.com/docs/rate-limits, cap nhat 08/2026):
#   openai/gpt-oss-120b -> RPM=30 | RPD=1000 | TPM=8000
# Co the doi model/limits bat cu luc nao qua env var (GROQ_MODEL, GROQ_*_LIMIT)
# ma khong can sua code, phong khi Groq thay doi han muc hoac deprecate model.
GROQ_MODEL       = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip()
GROQ_API_BASE    = os.environ.get("GROQ_API_BASE", "https://api.groq.com/openai/v1").strip()
GROQ_RPM_LIMIT   = int(os.environ.get("GROQ_RPM_LIMIT", "28"))     # requests/minute moi key (tran that 30, chua 2 lam dem)
GROQ_RPD_LIMIT   = int(os.environ.get("GROQ_RPD_LIMIT", "1000"))   # requests/day moi key
# GROQ_MIN_DELAY: giay giua 2 call CUNG 1 key. RPM=30 -> min 2s, dung 8s de an toan
# voi tool-calling (moi tin ton 2 call: 1 search + 1 final).
GROQ_MIN_DELAY   = float(os.environ.get("GROQ_MIN_DELAY", "8.0"))  # giay giua 2 call CUNG 1 key Groq

# [AN TOAN TPM] Gioi han so TIN (khong phai so request) duoc dua vao Groq moi
# phut, tinh tren TOAN BO he thong (khong phan biet key nao). 1 tin co the ton
# 1-4 lan goi Groq (moi vong tool search_news = 1 lan goi), nen chi throttle
# theo key/RPM la khong du — phai throttle o cap "tin" thi moi thuc su an toan.
# [SMART THROTTLE v4] Day chi la TOC DO NEN (baseline). Toc do THUC TE duoc
# _groq_item_throttle() tu dieu chinh len/xuong theo lich su thanh cong/429
# gan nhat qua he so _groq_adaptive_multiplier — cham on dinh thi tu tang toc
# trong gioi han an toan, vua bi 429 thi lap tuc giam toc manh.
# [gpt-oss-120b] TPM=8000/key x 8 keys = 64000 TPM tong. Moi tin ~2000-4000 tokens.
# Baseline 2.0 tin/phut x 3000 = 6000 tokens/phut << 64000 TPM tong -> an toan.
# Van chinh qua env GROQ_ITEMS_PER_MINUTE.
GROQ_ITEMS_PER_MINUTE = float(os.environ.get("GROQ_ITEMS_PER_MINUTE", "2.0"))
GROQ_ITEM_INTERVAL    = 60.0 / max(GROQ_ITEMS_PER_MINUTE, 0.1)

# --- [GROQ FALLBACK MODEL] (truoc: llama-3.1-8b-instant, nay: openai/gpt-oss-20b) ---
# Vai tro: PHASE 1 SEARCHER — goi Tavily search tool de lay noi dung bai viet
# truoc khi chuyen sang PHASE 2 SCORER (gpt-oss-120b).
# Chi dung khi primary scorer (gpt-oss-120b) het RPD tren TAT CA key thi model
# nay kiem luon ca 2 vai tro (search + score).
# openai/gpt-oss-20b co TPM cao hon llama va ho tro tool-calling tot hon.
#   (xem console.groq.com/docs/rate-limits de biet han muc dung cho model da chon)
GROQ_FALLBACK_MODEL              = os.environ.get("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b").strip()
GROQ_FALLBACK_RPM_LIMIT          = int(os.environ.get("GROQ_FALLBACK_RPM_LIMIT", "28"))       # tran that 30, buffer 2
GROQ_FALLBACK_RPD_LIMIT          = int(os.environ.get("GROQ_FALLBACK_RPD_LIMIT", "1000"))
GROQ_FALLBACK_MIN_DELAY          = float(os.environ.get("GROQ_FALLBACK_MIN_DELAY", "8.0"))    # giong primary
GROQ_FALLBACK_TPM_SOFT_BUDGET    = float(os.environ.get("GROQ_FALLBACK_TPM_SOFT_BUDGET", "192000"))  # 8 keys x 30k x 80%
GROQ_FALLBACK_CONTENT_CHARS_CAP  = int(os.environ.get("GROQ_FALLBACK_CONTENT_CHARS_CAP", "0")) or None  # None = FULL

# [SCAN-CYCLE] So tin cham diem TOI DA moi 1 vong lap scan_loop.
# Sau khi cham du SCORE_PER_CYCLE tin, bot THOAT KHOI batch va quay lai scan
# RSS ngay — dam bao RSS luon duoc quet moi ~30s du con nhieu tin pending.
# Chinh qua env SCORE_PER_CYCLE neu muon cham nhieu/it hon moi vong.
SCORE_PER_CYCLE = int(os.environ.get("SCORE_PER_CYCLE", "3"))

# [PHUC HOI 2026-07] RSS2JSON.COM — dung cho Google News tren cloud
# Google News block IP alwaysdata lan IP Cloudflare datacenter.
# rss2json.com co residential IP nen Google khong block.
# Chi ap dung IS_CLOUD + news.google.com; Kitco va PC giu nguyen.
# Env vars:
#   RSS2JSON_API_KEY  = (tuy chon) api key lay tai rss2json.com/me/api_key
#   RSS2JSON_API_BASE = (tuy chon) default: https://api.rss2json.com/v1/api.json
#   RSS2JSON_COUNT    = (tuy chon) so tin toi da/nguon, default: 50
RSS2JSON_API_KEY  = os.environ.get("RSS2JSON_API_KEY", "").strip()
RSS2JSON_API_BASE = os.environ.get("RSS2JSON_API_BASE",
                                    "https://www.toptal.com/developers/feed2json/convert").strip()
RSS2JSON_COUNT    = int(os.environ.get("RSS2JSON_COUNT", "50"))


# [CLOUD-ONLY] Khoang cach TOI THIEU giua 2 lan quet RSS THAT SU (network call).
# Truoc day: RSS duoc quet MOI vong lap (~30s) -> qua nhieu request -> 503.
# Gio: chi quet that su moi RSS_SCAN_INTERVAL_CLOUD_S giay (mac dinh 1800s =
# 30 phut — phu hop Render/cloud free tier). Giua 2 lan quet, bot VAN
# cham tin AI binh thuong — xem [AUTO RSS GATE] trong main loop.
# CHI ap dung khi IS_CLOUD; PC giu nguyen quet moi vong lap (~30s).
# Co the chinh qua env var RSS_SCAN_INTERVAL_CLOUD_S.
RSS_SCAN_INTERVAL_CLOUD_S = int(os.environ.get("RSS_SCAN_INTERVAL_CLOUD_S", "900"))

# [AN TOAN TPM v4] gpt-oss-120b: TPM=8000/key x 8 keys = 64000 TPM tong.
# Soft budget = 75% x 64000 = 48000 -- buffer an toan tranh hit tran.
GROQ_TPM_SOFT_BUDGET  = float(os.environ.get("GROQ_TPM_SOFT_BUDGET", "48000"))

# [SMART THROTTLE v4] Bien dieu khien he so tang/giam toc do tu dong.
#   - Moi lan 429 (TPM hoac RPM) xay ra: nhan multiplier len (cham lai NGAY).
#   - Moi chuoi thanh cong lien tiep du dai: giam dan multiplier ve 1.0 (tang
#     toc tro lai TU TU, khong bao gio vuot baseline de tranh spam).
# Gioi han [1.0 .. GROQ_ADAPTIVE_MAX] tranh cham vo han khi Groq co su co dai.
GROQ_ADAPTIVE_MAX          = float(os.environ.get("GROQ_ADAPTIVE_MAX", "4.0"))           # cap toi da × 4 (truoc: 6)
GROQ_ADAPTIVE_BACKOFF_MULT = float(os.environ.get("GROQ_ADAPTIVE_BACKOFF_MULT", "2.0"))   # × 2 moi lan 429
GROQ_ADAPTIVE_RECOVER_STREAK = int(os.environ.get("GROQ_ADAPTIVE_RECOVER_STREAK", "1"))   # 1 tin OK la giam 1 nac (truoc: 3)

# --- [TAVILY SEARCH TOOL CONFIG] ---
# Tavily free tier: 1000 credit/thang. Xoay nhieu key TAVILY_KEY_1.. de tang tong quota.
TAVILY_API_BASE  = os.environ.get("TAVILY_API_BASE", "https://api.tavily.com").strip()
TAVILY_RPM_LIMIT = int(os.environ.get("TAVILY_RPM_LIMIT", "60"))
TAVILY_RPD_LIMIT = int(os.environ.get("TAVILY_RPD_LIMIT", "1000"))

# --- [AUTO FULL-CONTENT + GIAM DAN KHI TPM] ---
# [CAP NHAT gpt-oss-120b] TPM gpt-oss-120b chi co 8000/key/phut (thap hon
# llama-4-scout 30k/phut rat nhieu). Voi full content ~4400 tokens/request,
# moi key chi xu ly duoc 1 request/phut -> dan toi domino 429 ca 6-7 key.
# Fix: dat GROQ_GATHER_CONTENT_CHARS_CAP = 3000 chars/nguon ngay tu dau:
#   3000 chars x 3 nguon ~= 2250 tokens content
#   + overhead ~800 tokens + completion ~600 tokens = ~3650 tokens/request
#   -> 2 requests/key/phut (3650 x 2 = 7300 < 8000 TPM) -> giam 429 manh.
# Gemini giu FULL (TPM Gemini du rong, khong anh huong).
#   - 0 hoac khong dat (None-like)  -> KHONG cat (full content tuyet doi)
#   - > 0                            -> cap an toan (chars/nguon) truoc khi
#                                        vao vong giam dan do TPM
GEMINI_GATHER_CONTENT_CHARS_CAP = int(os.environ.get("GEMINI_GATHER_CONTENT_CHARS_CAP", "0")) or None
GROQ_GATHER_CONTENT_CHARS_CAP   = int(os.environ.get("GROQ_GATHER_CONTENT_CHARS_CAP", "0")) or None  # None = FULL (co GROQ_FALLBACK_MODEL lam safety net)
# [AUTO GIAM DAN TU FULL] Khi GROQ_GATHER_CONTENT_CHARS_CAP=None (full), lan
# giam dau tien can 1 moc tham chieu "100%" de tinh % giam xuong (khong the
# nhan % voi None) — dung do dai THUC TE cua noi dung vua gui (network) lam
# moc, xem _groq_shrink_content().
# Buoc giam moi lan gap 429 TPM (%) va tran giam toi da (%) truoc khi bo cuoc
# giam tiep (van con cho retry/xoay key nhu binh thuong sau khi cham tran).
TPM_AUTO_REDUCE_STEP_PCT = int(os.environ.get("TPM_AUTO_REDUCE_STEP_PCT", "10"))
TPM_AUTO_REDUCE_MAX_PCT  = int(os.environ.get("TPM_AUTO_REDUCE_MAX_PCT", "80"))


RED, GREEN, YELLOW, CYAN, MAGENTA, RESET = "\033[91m", "\033[92m", "\033[93m", "\033[96m", "\033[95m", "\033[0m"
BG_RED, BG_GREEN = "\033[41m", "\033[42m"

# --- [BIEN THEO DOI HE THONG] ---
api_calls = 0
total_scraped = 0
session_elite = 0
current_task = "GUARDIAN ACTIVE"
_pc_alive_cache: bool = False   # Cache trang thai PC: True = PC dang chay, False = PC tat/chua biet

# ============================================================
# [FIX BUG 2] INTERRUPTIBLE SLEEP
# alwaysdata SIGTERM -> SIGKILL chi cho ~30s. Neu dang time.sleep(60s) thi
# Python KHONG xu ly signal cho den khi sleep xong -> SIGKILL force kill
# -> restart -> scan lai tu dau -> 429 loop.
#
# _interruptible_sleep: chia sleep thanh nhieu chunk 1s, kiem tra flag
# _shutdown_requested sau moi chunk. Khi SIGTERM den, flag duoc set ngay,
# sleep thoat sach, bot goi cleanup va exit an toan truoc khi bi SIGKILL.
# ============================================================

import signal as _signal
_shutdown_requested: bool = False

# [FIX SIGTERM] _shutdown_event: threading.Event de _interruptible_sleep thoat NGAY LAP TUC
# khi nhan SIGTERM, thay vi phai doi het chunk 1s hien tai.
# Ly do: alwaysdata SIGTERM -> SIGKILL chi cho ~30s. Neu dang sleep(60s) theo chunk=1s,
# thuc te thoat sau toi da 1s (chunk size), nhung voi nhieu lop sleep long (60s TPM wait),
# su kien rat ro rang. Voi Event.wait(timeout), OS wake up NGAY khi event duoc set tu
# signal handler — khong can loop, khong co latency.
# Backward-compatible: _shutdown_requested giu nguyen de cac check khac van hoat dong.
import threading as _threading_sig
_shutdown_event = _threading_sig.Event()

def _interruptible_sleep(seconds: float, chunk: float = 1.0):
    """
    Sleep co the bi ngat NGAY LAP TUC boi SIGTERM/SIGINT.

    [FIX v2] Dung threading.Event.wait(timeout) thay vi chunk loop:
      - Event.wait() block chinh xac `seconds` giay HOAC tra ve ngay khi
        _shutdown_event.set() duoc goi tu signal handler.
      - Khong con latency toi da = chunk (truoc: 1s) — thoat trong microsecond.
      - Giu _shutdown_requested check de tuong thich nguoc voi code cu.

    Dieu nay dac biet quan trong khi Gemini sleep 60s cho TPM reset:
      SIGTERM den -> _shutdown_event.set() -> wait() tra ve ngay -> bot shutdown an toan
      trong 30s truoc khi alwaysdata gui SIGKILL.
    """
    global _shutdown_requested
    if _shutdown_requested:
        return
    # Event.wait(timeout): block den khi event set HOAC timeout — an toan, khong busy-loop
    _was_set = _shutdown_event.wait(timeout=seconds)
    if _was_set or _shutdown_requested:
        _shutdown_requested = True
        print(f"[SLEEP] Bi ngat boi shutdown signal (requested after {seconds:.0f}s sleep)")

# ============================================================
# [ARTICLE CONTENT FETCHER]
# Pipeline:
#   1. requests tai HTML (thu lai MAX_RETRY_FETCH lan neu loi mang)
#   2. trafilatura extract noi dung sach (loai quang cao, nav, footer)
#   3. Neu qua dai -> extractive compress giu cac cau quan trong
#   4. That bai hoan toan -> title_only
#
# MAX_CONTENT_CHARS : nguong quyet dinh co nen hay khong (~2000 tokens)
# MAX_RETRY_FETCH   : so lan thu lai khi fetch loi mang
# FETCH_TIMEOUT     : timeout moi request (giay)
# ============================================================
MAX_CONTENT_CHARS = 15000  # [V6 FIX] Tang len 15000: tin thuong 8k-15k chars, luu vo tu khong can compress
CLOUD_CONTENT_MAX_CHARS = int(os.environ.get("CLOUD_CONTENT_MAX_CHARS", "").strip() or "500")  # [RENDER] Truncate content sau AI cham: chi luu 500 chars tom tat ngan de tiet kiem bang thong GitLab
MAX_RETRY_FETCH   = 2
FETCH_TIMEOUT     = 15

import urllib3
import warnings
# ── [FIX] Suppress InsecureRequestWarning TUYET DOI cho moi host ───────────
# urllib3 >= 2.x: warnings.warn() duoc goi moi request neu verify=False.
# "filterwarnings" chi filter theo (category, module, lineno) — neu cung 1
# module goi tu nhieu host khac nhau (gitlab.com, news.google.com...) thi
# Python WARNING REGISTRY cache tung (category, message, lineno) rieng biet
# -> warning van hien du da filter.
#
# Giai phap DUT DIEM: monkey-patch warnings.warn de drop tat ca
# InsecureRequestWarning truoc khi no di den bat ky handler nao.
# ────────────────────────────────────────────────────────────────────────────

# B1: filter chuan (defense-in-depth)
warnings.filterwarnings('ignore', category=urllib3.exceptions.InsecureRequestWarning)
warnings.simplefilter('ignore', urllib3.exceptions.InsecureRequestWarning)

# B2: tat o tang urllib3
urllib3.disable_warnings()
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# B3: tat o tang requests (boc ngoai urllib3)
try:
    import requests as _req_tmp
    _req_tmp.packages.urllib3.disable_warnings()
    _req_tmp.packages.urllib3.disable_warnings(
        _req_tmp.packages.urllib3.exceptions.InsecureRequestWarning
    )
except Exception:
    pass

# B4: tat kenh logging (urllib3 >= 2.x emit qua logger)
_logging.getLogger('urllib3').setLevel(_logging.ERROR)
_logging.getLogger('urllib3.connectionpool').setLevel(_logging.ERROR)
_logging.captureWarnings(True)

# B5: [NUCLEAR] monkey-patch warnings.warn — chan TRUOC khi Python xu ly
#     Bat duoc moi host (gitlab.com, news.google.com, v.v.) khong can liet ke.
_original_warn = warnings.warn
def _patched_warn(message, category=None, stacklevel=1, source=None, **kw):
    try:
        _cat = category if category is not None else type(message)
        if issubclass(_cat, urllib3.exceptions.InsecureRequestWarning):
            return   # drop hoan toan, khong ghi log, khong in
    except Exception:
        pass
    _original_warn(message, category=category, stacklevel=stacklevel,
                   source=source, **kw)
warnings.warn = _patched_warn


# ============================================================
# BROWSER ENGINE: UC driver (undetected_chromedriver) - Google News only
# Khong dung Playwright, chi UC nhu 10.py.
# ============================================================

# --- Compat aliases ---
def _get_selenium_driver():
    return None

def _quit_selenium_driver():
    pass  # UC driver dong sau moi request, khong can quit global



def _decode_google_news_url_base64(url: str) -> str | None:
    """
    Thu decode Base64 payload CBM... thanh URL bai bao that.
    Google News dung protobuf encoding - URL that co the nam trong bytes duoi nhieu dang.
    Pipeline:
      1. Regex tim https?:// truc tiep trong decoded bytes (truong hop may man)
      2. Scan tung offset tim chuoi bat dau bang 'http' (protobuf variable-length field)
      3. Fallback: goi requests HEAD de follow redirect, lay final URL
    Tra ve URL that neu thanh cong, None neu that bai.
    """
    import base64 as _b64

    _m = re.search(r'/(?:rss/)?articles/([A-Za-z0-9_\-]+)', url)
    if not _m:
        return None

    try:
        payload = _m.group(1)
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += '=' * padding
        decoded = _b64.urlsafe_b64decode(payload)

        # Thu 1: tim URL truc tiep bang regex (works khi URL khong co protobuf length prefix)
        _url_match = re.search(rb'https?://[^\x00-\x1f\x7f ]{10,}', decoded)
        if _url_match:
            real_url = _url_match.group(0).decode('utf-8', errors='ignore').rstrip('.')
            if 'news.google.com' not in real_url and len(real_url) > 20:
                return real_url

        # Thu 2: scan tung offset - protobuf string field: [tag][varint_len][utf8_bytes]
        # Google News URL thường bắt đầu bằng b'http'
        for i in range(len(decoded) - 8):
            if decoded[i:i+4] == b'http':
                chunk = decoded[i:]
                end = len(chunk)
                for ch in b'\x00\x0a\x12\x1a\x22':
                    pos = chunk.find(bytes([ch]), 4)
                    if pos > 0:
                        end = min(end, pos)
                try:
                    candidate = chunk[:end].decode('utf-8', errors='strict').rstrip('.')
                    if (candidate.startswith('http') and
                            'news.google.com' not in candidate and
                            len(candidate) > 20 and
                            re.match(r'https?://[^\s]+', candidate)):
                        return candidate
                except UnicodeDecodeError:
                    continue
    except Exception as e:
        print(f"[URL-DECODE] Base64 parse loi: {e}")

    # Thu 3: fallback - follow redirect bang requests HEAD (khong can browser)
    try:
        # BUG FIX: giu ?oc=5 params, chi chuyen /rss/ -> /articles/
        _u = url.replace('/rss/articles/', '/articles/', 1)
        if '?' not in _u:
            _u += '?hl=en-US&gl=US&ceid=US:en'
        norm = _u
        r = requests.head(
            norm,
            headers={**_FETCH_HEADERS, 'Accept': 'text/html,*/*'},
            timeout=8,
            allow_redirects=True,
            verify=False,
        )
        final = r.url
        if final and 'news.google.com' not in final and final.startswith('http'):
            print(f"[URL-DECODE] HEAD redirect OK: {final[:100]}")
            return final
    except Exception as e:
        print(f"[URL-DECODE] HEAD redirect loi: {e}")

    return None


def _decode_google_news_url(url: str) -> str:
    """Wrapper: thu Base64, fallback ve /articles/ URL cho Selenium."""
    if 'news.google.com' not in url:
        return url
    result = _decode_google_news_url_base64(url)
    if result:
        print(f"[URL-DECODE] Base64 OK: {result[:100]}")
        return result
    print(f"[URL-DECODE] Base64 fail, can Selenium resolve: {url[:80]}")
    return url.replace('/rss/articles/', '/articles/', 1)


def _normalize_google_news_url(url: str) -> str:
    """Wrapper tuong thich nguoc."""
    return _decode_google_news_url(url)


# ============================================================
# FETCH PIPELINE (refactored - khong duplicate, khong sleep co dinh)
#
# Buoc 1: Google News URL? -> thu Base64 decode nhanh (khong can browser)
# Buoc 2: Co URL bai that (tu Base64 hoac URL truc tiep) -> requests fetch
# Buoc 3: requests fail (JS-rendered) hoac van con Google URL ->
#         Selenium mo URL, cho URL thay doi (redirect), lay page_source
#         CACH NAY CHUAN: Selenium mo /articles/CBM... -> Google tu redirect
#         sang bai that, ta lay current_url NGAY KHI URL THAY DOI bang
#         WebDriverWait thay vi sleep co dinh.
# ============================================================

_FETCH_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                  'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,*/*',
    'Accept-Language': 'en-US,en;q=0.9',
    'Referer': 'https://www.google.com/',
}


def _requests_fetch(url: str) -> bytes | None:
    """Fetch URL bang requests. Tra ve content bytes hoac None."""
    try:
        r = requests.get(url, headers=_FETCH_HEADERS, timeout=FETCH_TIMEOUT,
                         verify=False, allow_redirects=True)
        if r.status_code == 200 and len(r.content) > 2000:
            print(f"[FETCH-REQ] OK {len(r.content)} bytes | {r.url[:80]}")
            return r.content
        print(f"[FETCH-REQ] HTTP {r.status_code} / {len(r.content)} bytes | {url[:80]}")
    except Exception as e:
        print(f"[FETCH-REQ] Loi: {e} | {url[:80]}")
    return None


# ── UC DRIVER (chi dung cho Google News URL) ───────────────────────────────
# undetected_chromedriver bypass Google bot detection tot hon Playwright
# vi no patch Chrome binary truc tiep (khong can stealth plugin).
# Dung LAZY, chi khoi tao khi can, dong ngay sau khi lay duoc URL.
# ────────────────────────────────────────────────────────────────────────────

def _resolve_sorry_url(sorry_url: str) -> str | None:
    """
    [HUONG 2] Xu ly Google /sorry/index?continue=<URL> — CAPTCHA bot-detect.
    Parse param 'continue' de lay URL goc, roi thu HEAD-redirect khong qua browser.
    Tra ve URL bai that neu thanh cong, None neu that bai.
    """
    import urllib.parse as _up
    try:
        parsed  = _up.urlparse(sorry_url)
        qs      = _up.parse_qs(parsed.query)
        targets = qs.get('continue', [])
        if not targets:
            return None
        continue_url = _up.unquote(targets[0])
        print(f"[SORRY] Parse continue URL: {continue_url[:100]}")

        # Thu HEAD redirect khong qua browser
        try:
            r = requests.head(
                continue_url,
                headers={**_FETCH_HEADERS, 'Accept': 'text/html,*/*'},
                timeout=10,
                allow_redirects=True,
                verify=False,
            )
            final = r.url
            if final and 'google.com' not in final and final.startswith('http'):
                print(f"[SORRY] HEAD redirect OK: {final[:100]}")
                return final
        except Exception as _he:
            print(f"[SORRY] HEAD that bai: {_he}")

        # Fallback: GET nhe de follow redirect
        try:
            r2 = requests.get(
                continue_url,
                headers=_FETCH_HEADERS,
                timeout=10,
                allow_redirects=True,
                verify=False,
                stream=True,   # khong doc body, chi lay URL cuoi
            )
            r2.close()
            final2 = r2.url
            if final2 and 'google.com' not in final2 and final2.startswith('http'):
                print(f"[SORRY] GET redirect OK: {final2[:100]}")
                return final2
        except Exception as _ge:
            print(f"[SORRY] GET that bai: {_ge}")

    except Exception as e:
        print(f"[SORRY] Parse loi: {e}")
    return None


def _uc_quit_safe(driver) -> None:
    """
    [FIX LEAK] Dong Chrome driver an toan, luon duoc goi tu finally block.
    Bao ve khoi:
      - driver.quit() treo vo han (uc co the block thread chinh)
      - Exception trong quit() lam mat traceback goc
    Dung thread timeout 5s: neu quit() khong xong -> Chrome bi OS kill khi process tat.
    """
    if driver is None:
        return
    def _do_quit():
        try:
            driver.quit()
        except Exception:
            pass
    import threading as _th
    _qt = _th.Thread(target=_do_quit, daemon=True)
    _qt.start()
    _qt.join(timeout=5)   # neu quit() treo: daemon thread tu tat, Chrome bi kill boi OS


def _uc_resolve_google_url(google_url: str) -> tuple[bytes | None, str]:
    """
    Dung undetected_chromedriver mo Google News URL, cho redirect sang bai that,
    roi lay HTML bang requests (nhu 10.py).

    Flow da nang cap (v6 — LEAK FIX):
      [HUONG 1] UC options chong headless-detect:
                --headless=new, window-size, disable AutomationControlled
      [HUONG 2] Neu gap /sorry/index (CAPTCHA): parse 'continue' param
                -> HEAD/GET redirect khong qua browser -> lay URL that
      [FLOW GOC] WebDriverWait <p> -> current_url -> requests fetch
                 -> fallback page_source <p>
      Thu lai toi da 2 lan, nghi 2s giua cac lan

    [v6 LEAK FIX] Moi attempt dung try/finally dam bao _uc_quit_safe() LUON chay
    du co exception, timeout, hay return som. Tranh Chrome process zombie tich luy
    gay OOM kill tren cloud (512MB free, moi instance ~80-120MB).
    """
    try:
        import undetected_chromedriver as uc
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
    except ImportError:
        print("[UC] undetected_chromedriver chua cai. Chay: pip install undetected-chromedriver")
        return None, google_url

    target = google_url.replace('/rss/articles/', '/articles/', 1)

    _EXCLUDE = ('google.com', 'gstatic.com', 'googleusercontent.com',
                'googleapis.com', 'goog.', 'schema.org', 'w3.org')

    def _is_article_url(u):
        return (u.startswith('http') and
                not any(x in u for x in _EXCLUDE) and
                len(u) > 30)

    for attempt in range(2):
        driver  = None
        _result = None   # (html_bytes, url) neu thanh cong, None neu that bai
        try:
            # ── [HUONG 1] UC options chong bot-detect ─────────────────────
            options = uc.ChromeOptions()
            options.add_argument('--headless=new')
            options.add_argument('--no-sandbox')
            options.add_argument('--disable-gpu')
            options.add_argument('--disable-dev-shm-usage')
            options.add_argument('--window-size=1920,1080')
            options.add_argument('--start-maximized')
            options.add_argument('--disable-blink-features=AutomationControlled')
            options.add_argument(
                '--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
            )
            # [V6.1 FIX] Bo add_experimental_option: khong tuong thich voi UC driver.

            # [V6.1 FIX] Bao ve khoi tao UC bang threading timeout (30s).
            _driver_ready = [None]
            _driver_exc   = [None]
            def _init_driver():
                try:
                    _driver_ready[0] = uc.Chrome(options=options)
                except Exception as _e:
                    _driver_exc[0] = _e

            _t = __import__('threading').Thread(target=_init_driver, daemon=True)
            _t.start()
            _t.join(timeout=30)
            if _t.is_alive() or _driver_ready[0] is None:
                _err = _driver_exc[0] or TimeoutError("UC Chrome khoi tao qua 30s")
                print(f"[UC] Khoi tao driver timeout/loi: {_err}")
                # driver=None -> finally _uc_quit_safe(None) = no-op, an toan
                if attempt == 0:
                    time.sleep(2)
                continue
            driver = _driver_ready[0]
            driver.set_page_load_timeout(20)

            # Xoa webdriver flag qua JS sau khi khoi tao
            try:
                driver.execute_cdp_cmd(
                    'Page.addScriptToEvaluateOnNewDocument',
                    {'source': 'Object.defineProperty(navigator, "webdriver", {get: () => undefined})'}
                )
            except Exception:
                pass

            driver.get(target)

            # Cho <p> xuat hien
            try:
                WebDriverWait(driver, 8).until(
                    EC.presence_of_element_located((By.TAG_NAME, 'p'))
                )
            except Exception:
                pass

            real_url = driver.current_url
            print(f"[UC] Redirect OK: {real_url[:100]}")

            # ── [HUONG 2] Phat hien /sorry/index -> parse continue URL ────
            if '/sorry/index' in real_url or '/sorry/' in real_url:
                print(f"[UC] Phat hien CAPTCHA /sorry/ (attempt {attempt+1}) — thu resolve...")
                # driver se bi quit trong finally block phia duoi
                resolved = _resolve_sorry_url(real_url)
                if resolved:
                    html = _requests_fetch(resolved)
                    if html:
                        print(f"[SORRY] Fetch bai that OK: {resolved[:80]}")
                        _result = (html, resolved)
                    else:
                        print(f"[SORRY] Co URL nhung fetch that: {resolved[:80]}")
                else:
                    print(f"[SORRY] Khong resolve duoc URL tu sorry page")
                if attempt == 0 and _result is None:
                    time.sleep(2)
                # fall through -> finally quit driver

            # ── Neu van con google.com (khong phai sorry) ─────────────────
            elif 'google.com' in real_url:
                print(f"[UC] Attempt {attempt+1}: van con google.com, thu doc URL tu HTML...")
                try:
                    page_src = driver.page_source
                    for pat in [
                        r'data-n-au="(https://[^"]{20,})"',
                        r'"url":"(https://[^"\\]{20,})"',
                        r'og:url[^>]+content="(https://[^"]{20,})"',
                        r'canonical[^>]+href="(https://[^"]{20,})"',
                    ]:
                        _found = False
                        for m in re.finditer(pat, page_src):
                            candidate = m.group(1)
                            if _is_article_url(candidate):
                                print(f"[UC] Tim thay URL tu HTML: {candidate[:100]}")
                                html = _requests_fetch(candidate)
                                if html:
                                    _result = (html, candidate)
                                    _found = True
                                break
                        if _found:
                            break
                except Exception as _parse_err:
                    print(f"[UC] Parse HTML that bai: {_parse_err}")
                if attempt == 0 and _result is None:
                    time.sleep(2)
                # fall through -> finally quit driver

            else:
                # ── URL that -> requests fetch ─────────────────────────────
                html = _requests_fetch(real_url)
                if html:
                    _result = (html, real_url)
                else:
                    # Fallback: lay <p> tu page_source
                    try:
                        paragraphs = driver.find_elements(By.TAG_NAME, 'p')
                        joined = " ".join(p.text for p in paragraphs if len(p.text) > 60)
                        if len(joined) > 100:
                            print(f"[UC] page_source <p> OK {len(joined)} chars | {real_url[:80]}")
                            _result = (joined.encode('utf-8', errors='replace'), real_url)
                    except Exception as _ps_err:
                        print(f"[UC] page_source fallback loi: {_ps_err}")

        except Exception as e:
            print(f"[UC] Attempt {attempt+1} loi: {type(e).__name__}: {str(e)[:80]}")
            if attempt == 0:
                time.sleep(2)

        finally:
            # [LEAK FIX v6] LUON quit driver du bat ky dieu gi xay ra trong try block.
            # _uc_quit_safe() dung thread timeout 5s: khong bao gio treo main thread.
            # driver=None (khoi tao that bai hoac da quit truoc) -> no-op an toan.
            _uc_quit_safe(driver)
            driver = None   # xoa tham chieu, giup GC thu hoi nhanh hon

        # Neu thanh cong: tra ve ngay, khong thu attempt tiep theo
        if _result is not None:
            return _result

    return None, google_url

def _fetch_article_html(url: str) -> tuple[bytes | None, str]:
    """
    Lay HTML bai bao. Pipeline don gian nhu 10.py:
      1. Google News URL -> thu Base64 decode nhanh (khong can browser)
      2. Co URL bai that -> requests
      3. requests fail / van Google URL -> UC driver (duy nhat, nhu 10.py)
    """
    real_url = url

    if 'news.google.com' in url:
        decoded = _decode_google_news_url_base64(url)
        if decoded:
            print(f"[FETCH] Base64 decode OK: {decoded[:100]}")
            real_url = decoded
        else:
            # Base64 fail -> UC driver (nhu 10.py)
            return _uc_resolve_google_url(url)

    html = _requests_fetch(real_url)
    if html:
        return html, real_url

    # requests fail (JS-rendered) -> UC
    print(f"[FETCH] requests fail -> UC: {real_url[:80]}")
    return _uc_resolve_google_url(real_url)



def _extractive_compress(text: str, max_chars: int = MAX_CONTENT_CHARS) -> str:
    """
    Nen noi dung bai bao bang extractive summarization (khong dung NLP lib).
    Giu lai: doan mo dau (20%), cac cau chua keyword quan trong (60%),
             doan ket (15%). Dam bao AI hieu boi canh day du.
    Uu tien cau chua so lieu (price level, %, data point).

    [FIX BUG NGHIEM TRONG - 2026-07] Truoc day ham nay bi CAT CUT giua chung
    (mot ham khac - _classify_news_weight - vo tinh bi dan vao giua than ham,
    lam Python hieu la _extractive_compress KET THUC ngay sau dong `if not
    sentences: return text[:max_chars]`). He qua: MOI khi text co sentences
    (truong hop binh thuong, > 30 ky tu/cau), ham roi khoi than ham ma KHONG
    co return -> tra ve None ngam dinh, thay vi doan tom tat that su ben duoi
    (total/n_intro/n_outro/middle_scored/result...) — doan do da tro thanh
    CODE CHET nam trong _classify_news_weight (khong bao gio chay toi vi
    _classify_news_weight da return "light"/"heavy" truoc do). Trieu chung
    thuc te: _reduce_content_by_pct() goi ham nay tra ve None -> crash
    TypeError "object of type 'NoneType' has no len()" khi log do dai sau do
    (vd trong nhanh auto-reduce TPM cua call_gemini_priority). Da tach lai
    thanh 2 ham doc lap, day du logic, dung cho.
    """
    IMPORTANT_KEYWORDS = [
        'gold', 'xauusd', 'fed', 'federal reserve', 'interest rate', 'inflation',
        'cpi', 'ppi', 'nfp', 'gdp', 'yield', 'dollar', 'usd', 'dxy',
        'war', 'geopolit', 'tariff', 'sanction', 'opec', 'oil',
        'bullish', 'bearish', 'breakout', 'support', 'resistance',
        'hawkish', 'dovish', 'rate cut', 'rate hike', 'pivot',
        'recession', 'panic', 'crisis', 'crash', 'surge', 'plunge',
        'forecast', 'outlook', 'target', 'expect', 'predict',
    ]

    sentences = [s.strip() for s in text.replace('\n', ' ').split('.') if len(s.strip()) > 30]
    if not sentences:
        return text[:max_chars]

    total   = len(sentences)
    n_intro = max(1, int(total * 0.20))
    n_outro = max(1, int(total * 0.15))
    intro   = sentences[:n_intro]
    outro   = sentences[max(0, total - n_outro):]

    middle_scored = []
    for i, sent in enumerate(sentences[n_intro:total - n_outro], start=n_intro):
        score    = sum(1 for kw in IMPORTANT_KEYWORDS if kw in sent.lower())
        has_num  = bool(re.search(r'\d+\.?\d*%?', sent))
        middle_scored.append((score + (0.5 if has_num else 0), i, sent))

    middle_scored.sort(key=lambda x: x[0], reverse=True)
    budget_chars   = max_chars - sum(len(s) for s in intro) - sum(len(s) for s in outro) - 200
    selected_mid   = []
    used_chars     = 0
    for _, orig_idx, sent in sorted(
        [x for x in middle_scored if x[0] > 0][:20],
        key=lambda x: x[1]
    ):
        if used_chars + len(sent) > budget_chars:
            break
        selected_mid.append(sent)
        used_chars += len(sent)

    result = '. '.join(intro + selected_mid + outro) + '.'
    return result[:max_chars]


def _classify_news_weight(title: str, gathered_text: str) -> str:
    """
    [AUTO SANDBOX v3 - 3-TIER] Phan loai tin de quyet dinh mode cham diem:

      - "light"  : Khong co du lieu (title_only / gathered_text < 80c)
                   -> THINKING (nhanh, tiet kiem, du cho tin khong co so lieu)

      - "medium" : Co du lieu nhung KHONG co so lieu / keyword quan trong
                   -> THINKING (tin dinh tinh, binh luan, phan tich vi mo khong so)
                   Tiet kiem sandbox cho cac tin chi can ly luan, khong can tinh toan.

      - "heavy"  : Co du lieu VA co so lieu hoac keyword kinh te/vi mo quan trong
                   -> SANDBOX Code Execution (AI tu viet code doi chieu, tinh %)
                   Chi dung khi THUC SU can cong cu tinh toan de cham diem chinh xac.

    Phan loai "heavy" khi title/gathered_text co:
      1. So lieu thuc: XX.X%, XX.Xbp, XX.X (gia tri thap phan), $XX.X
      2. Keyword macro quan trong (Fed/FOMC/CPI/NFP/GDP/yield/tariff/war...)
    """
    # --- Tier 1: Light (title_only / khong co du lieu) ---
    if not gathered_text or len(gathered_text.strip()) < 80:
        return "light"

    # --- Tier 2/3: Phan loai heavy vs medium ---
    # Gom ca title lan gathered_text de scan
    _scan_text = (title + " " + gathered_text).lower()

    # [1] Kiem tra so lieu thuc (regex):
    #   - XX.X% hoac XX%
    #   - $XX.X (gia tri dollar)
    #   - XXbp / XXbps (basis points)
    #   - So thap phan >= 2 chu so (XX.X) thuong xuat hien trong kinh te
    _has_numbers = bool(re.search(
        r'\d+\.?\d*\s*%'          # XX% hoac XX.X%
        r'|\$\s*\d+\.?\d*'        # $XX.X
        r'|\d+\s*b\.?p\.?s?'      # XXbp / XXbps
        r'|\d{1,3}\.\d{1,2}', # XX.X (so thap phan ngan — CPI: 3.2, yield: 4.35...)
        _scan_text
    ))

    if _has_numbers:
        return "heavy"

    # [2] Kiem tra keyword macro/vi mo quan trong can tinh toan
    _HEAVY_KEYWORDS_TIER3 = [
        # Fed / ngan hang trung uong / lai suat
        'fed ', 'federal reserve', 'fomc', 'central bank', 'ecb', 'boj', 'boe',
        'rate cut', 'rate hike', 'rate decision', 'interest rate',
        'monetary policy', 'hawkish', 'dovish', 'tapering', 'quantitative',
        # Du lieu kinh te cot loi (chi can xuat hien la co so lieu di kem)
        'cpi', 'ppi', 'pce', 'nfp', 'nonfarm payroll', 'payroll',
        'gdp', 'unemployment', 'jobless claims', 'initial claims',
        'retail sales', 'pmi', 'ism', 'trade balance', 'current account',
        'inflation', 'deflation', 'core inflation',
        # Trai phieu / USD / hang hoa
        'treasury yield', 'bond yield', '10-year', '2-year', 'yield curve',
        'dxy', 'dollar index',
        'crude oil', 'wti', 'brent', 'opec',
        # Thue quan / thuong mai (anh huong truc tiep den gia vang)
        'tariff', 'trade war', 'trade deal', 'sanctions', 'export ban',
        # Khung hoang / dia chinh tri nghiem trong
        'recession', 'default', 'bailout', 'bank run', 'financial crisis',
        'invasion', 'war', 'ceasefire', 'nuclear', 'military strike',
    ]

    for kw in _HEAVY_KEYWORDS_TIER3:
        if kw in _scan_text:
            return "heavy"

    # Khong co so lieu va khong co keyword nang -> medium (thinking du)
    return "medium"


def _reduce_content_by_pct(text: str, reduction_pct: int, min_chars: int = 600) -> str:
    """
    [AUTO TPM] Giam dan noi dung theo % khi gap loi TPM (token/phut), thay vi
    cat cung mot muc co dinh tu dau. Dung _extractive_compress() (da co san o
    tren) de GIU LAI phan quan trong nhat (mo dau + cau chua keyword/so lieu +
    ket luan) thay vi cat tho theo vi tri, giam chat luong it nhat co the.

    reduction_pct: 0 = giu nguyen (khong goi ham nay), 10/20/30/... = giam
    tuong ung % do dai so voi BAN GOC (khong phai giam luy tien tren ban da
    giam truoc do), de de kiem soat/du doan ket qua qua tung nac.
    """
    if not text or reduction_pct <= 0:
        return text
    keep_ratio   = max(0.10, 1.0 - (reduction_pct / 100.0))
    target_chars = max(min_chars, int(len(text) * keep_ratio))
    if target_chars >= len(text):
        return text
    return _extractive_compress(text, target_chars)


# --- [AUTO SANDBOX] Tu khoa nhan dien tin "nang do" (macro/anh huong manh) ---
# Dung chung tinh than voi IMPORTANT_KEYWORDS trong _extractive_compress(), mo
# rong them cac cai ten/su kien co the xuat hien trong noi dung Tavily gom ve.
_HEAVY_NEWS_KEYWORDS = [
    # Fed / ngan hang trung uong / lai suat
    'fed', 'federal reserve', 'fomc', 'central bank', 'ecb', 'boj', 'boe',
    'interest rate', 'rate cut', 'rate hike', 'rate decision', 'monetary policy',
    'hawkish', 'dovish', 'pivot', 'quantitative easing', 'tapering', 'powell',
    'yellen', 'lagarde',
    # Du lieu kinh te quan trong
    'inflation', 'cpi', 'ppi', 'pce', 'nfp', 'nonfarm payroll', 'gdp',
    'unemployment', 'jobless claims', 'retail sales', 'pmi', 'ism',
    # Trai phieu / dollar
    'yield', 'treasury', 'dxy', 'dollar index',
    # Dia chinh tri / chien tranh / nang luong
    'war', 'geopolit', 'invasion', 'strike', 'attack', 'sanction', 'ceasefire',
    'conflict', 'opec', 'oil price', 'tariff', 'trade war', 'trade deal',
    # Khung hoang / bat on thi truong
    'recession', 'crisis', 'crash', 'default', 'bailout', 'bank run',
    'panic', 'collapse',
]























def _extract_from_html_file(html_bytes: bytes, url: str = '') -> str:
    """
    [FIX] Ham nay bi thieu trong file goc - gay NameError khi chay.
    Dung trafilatura extract noi dung sach tu HTML bytes.
    Fallback: BeautifulSoup lay <p> neu trafilatura that bai.
    """
    if not html_bytes:
        return ''
    try:
        import trafilatura
        text = trafilatura.extract(
            html_bytes,
            url=url or None,
            include_comments=False,
            include_tables=True,
            no_fallback=False,
        )
        # [FIX 2] trafilatura da tra plain text — chi strip HTML tag thuc su (tranh cat '<5%' trong bai tai chinh)
        if text and len(text) > 100:
            if re.search(r'<[a-zA-Z][^>]*>', text):
                text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL|re.IGNORECASE)
                text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL|re.IGNORECASE)
                text = re.sub(r'<[a-zA-Z][^>]*>', '', text).strip()
            if len(text) > 100:
                return text
    except Exception as e:
        print(f"[EXTRACT] Trafilatura loi: {e}")

    # Fallback: BeautifulSoup
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_bytes, 'html.parser')
        for tag in soup(['script', 'style', 'nav', 'footer', 'header', 'aside', 'noscript', 'iframe', 'svg', 'form']):
            tag.decompose()
        paragraphs = soup.find_all('p')
        text = ' '.join(p.get_text(strip=True) for p in paragraphs if len(p.get_text(strip=True)) > 60)
        # BS4.get_text() da tra plain text; chi strip neu van con HTML tag sot
        if re.search(r'<[a-zA-Z][^>]*>', text):
            text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL|re.IGNORECASE)
            text = re.sub(r'<[a-zA-Z][^>]*>', '', text).strip()
        if len(text) > 100:
            return text
    except Exception as e:
        print(f"[EXTRACT] BeautifulSoup fallback loi: {e}")

    return ''


def _extract_real_url_from_entry(entry) -> str:
    """
    Lay URL bai bao THAT tu feedparser entry.
    RSS truc tiep (FXStreet, Kitco...) tra ve URL that trong entry.link hoac entry.id.
    Google News tra ve opaque URL - se duoc decode sau boi _decode_google_news_url.

    QUAN TRONG: entry.link cua Google News RSS thuong bi TRUNCATE.
    URL day du nam trong links[alternate].href (co ?oc=5 o cuoi).
    Phai uu tien lay URL dai nhat khi can decode (HEAD redirect can URL khong bi cat).

    Thu tu uu tien:
      1. entry.link khong phai google (URL that truc tiep)
      2. links[].href khong phai google (URL that tu alternate)
      3. entry.id khong phai google
      4. links[].href la google - lay URL DAY DU nhat (dai nhat)
      5. Fallback: entry.link (co the bi truncate)
    """
    # Thu 1: entry.link truc tiep (FXStreet, Kitco, CNBC tra URL that o day)
    try:
        lk = getattr(entry, 'link', '') or ''
        if lk and 'news.google.com' not in lk and lk.startswith('http'):
            return lk
    except Exception:
        pass

    # Thu 2: links voi rel=alternate - URL that (non-google)
    try:
        for lk in getattr(entry, 'links', []):
            href = lk.get('href', '')
            if href and 'news.google.com' not in href and href.startswith('http'):
                return href
    except Exception:
        pass

    # Thu 3: entry.id
    try:
        eid = getattr(entry, 'id', '') or ''
        if eid and 'news.google.com' not in eid and eid.startswith('http'):
            return eid
    except Exception:
        pass

    # Thu 4: links[].href la Google News - lay URL DAY DU (khong bi truncate)
    # entry.link thuong bi truncate, links[].href moi co ?oc=5 day du
    try:
        best_google_url = ''
        for lk in getattr(entry, 'links', []):
            href = lk.get('href', '')
            if href and 'news.google.com' in href and href.startswith('http'):
                if len(href) > len(best_google_url):
                    best_google_url = href
        if best_google_url:
            print(f"[URL-ENTRY] Dung Google URL day du tu links[]: {best_google_url[:100]}")
            return best_google_url
    except Exception:
        pass

    # Fallback: tra ve entry.link du co the bi truncate
    return getattr(entry, 'link', '') or ''



# [DA GO BO 2026-07] _FakeSourceHref / _RSS2JsonEntry / _fetch_rss_via_rss2json
# (adapter cho proxy rss2json.com) — khong con dung nua, quet RSS truc tiep
# tro lai tren ca PC lan cloud (xem RSS_SOURCES loop trong main()).


def _fetch_via_source_domain(title: str, source_domain: str):
    """
    Fallback: khi Google News redirect that bai, thu fetch truc tiep tu source domain.
    Chuyen title thanh URL slug va thu cac endpoint pho bien.
    Tra ve (html_bytes, real_url) neu OK, (None, None) neu that bai.
    """
    if not source_domain or not title:
        return None, None
    slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:80]
    domain = source_domain.replace('https://', '').replace('http://', '').rstrip('/')
    candidates = [
        f"https://www.{domain}/news/{slug}",
        f"https://{domain}/news/{slug}",
        f"https://www.{domain}/analysis/{slug}",
        f"https://{domain}/en-us/analysis/{slug}",
        f"https://www.{domain}/market-news/{slug}",
        f"https://www.{domain}/trading-guides/{slug}",
    ]
    for cu in candidates:
        try:
            r = requests.get(cu, headers=_FETCH_HEADERS, timeout=FETCH_TIMEOUT,
                             verify=False, allow_redirects=True)
            if r.status_code == 200 and len(r.content) > 3000:
                print(f"[SOURCE-FETCH] OK: {r.url[:100]}")
                return r.content, r.url
        except Exception:
            continue
    return None, None


def fetch_article_content(url: str, title: str, source_domain: str = '') -> tuple[str, str]:
    """
    [V6 - TITLE ONLY SCAN MODE]
    Ham nay van duoc giu de tuong thich nguoc (re-fetch fallback).
    Trong quy trinh moi, scan chi lay title; AI tu tim noi dung qua Google Search Grounding.

    Pipeline (chi dung khi re-fetch can thiet):
      1. Google News URL -> Base64 decode -> requests
      2. requests fail -> UC driver
      3. That bai -> title_only

    Tra ve (content_text, fetch_mode):
      'full'       - noi dung day du
      'compressed' - da nen extractive
      'title_only' - chi co tieu de
    """
    if not url:
        return f"Summary: {title}", 'title_only'

    html_bytes, real_url = _fetch_article_html(url)

    if not html_bytes:
        return f"Summary: {title}", 'title_only'

    text = _extract_from_html_file(html_bytes, real_url)

    # [FIX 7] _extract_from_html_file da bao gom BS4 fallback ben trong.
    # Khoi nay chi chay khi ca trafilatura lan BS4 deu that bai (text rong hoan toan).
    # Giu lai de backward-compat nhung tranh duplicate log neu _extract tra ve rong.
    if not text:
        print(f"[FETCH] _extract_from_html_file tra ve rong — da thu ca trafilatura + BS4 ben trong")

    if not text:
        print(f"[FETCH] Khong extract duoc noi dung -> title_only: {title[:60]}")
        return f"Summary: {title}", 'title_only'

    char_count = len(text)
    print(f"[FETCH] Extract OK: {char_count} chars | {real_url[:80]}")

    if char_count <= MAX_CONTENT_CHARS:
        return text, 'full'

    print(f"[FETCH] Qua dai ({char_count} chars), nen extractive...")
    compressed = _extractive_compress(text, MAX_CONTENT_CHARS)
    print(f"[FETCH] Nen xong: {char_count} -> {len(compressed)} chars")
    return compressed, 'compressed'


# ============================================================
# [V9] GEMINI SANDBOX SCORING ENGINE — 2 BUOC
# TAT Google Search Grounding native cua Gemini. Thay bang quy trinh 2 buoc:
#
#   BUOC 1 — GOM DATA (ben ngoai Gemini, truoc khi "nhot chuong"):
#     Dung Tavily Search API (_gather_news_data_for_gemini) de tim va gom
#     TOAN BO tieu de + noi dung day du cua cac bai lien quan toi tin dang xu ly.
#     Ly do phai gom TRUOC: khi Gemini chay trong sandbox Code Execution,
#     sandbox KHONG co Internet — AI khong the tu search luc do.
#
#   BUOC 2 — CHAM TIN TRONG SANDBOX (Code Execution, cach ly hoan toan):
#     Du lieu da gom o Buoc 1 duoc nhet thang vao prompt. Gemini duoc cap tool
#     Code Execution (mot sandbox Python NOI BO, khong Internet) de AI tu do
#     viet & chay code Python neu can — doi chieu so lieu, tinh toan % lech
#     du bao/thuc te, kiem tra logic — truoc khi chot diem cuoi cung.
#
# Fallback logic:
#   - Buoc 1 khong tim thay nguon nao qua Tavily -> AI chi phan tich tu title
#     (flag [TITLE_ONLY_ANALYSIS]).
#   - Buoc 1 tim thay nguon nhung khong khop chinh xac bai goc -> AI tu nhan
#     dinh va flag [SIMILAR_NEWS_USED] trong ket qua.
#   - Neu tool Code Execution loi quota (429) / tool error:
#     tam khoa tool, fallback ve cham diem khong tool, khong crash.
#
# fetch_mode:
#   'grounded'      — Buoc 1 gom duoc du lieu, AI xac nhan khop dung bai goc
#   'grounded_sim'  — Buoc 1 gom duoc du lieu nhung la tin TUONG TU
#   'title_only'    — Buoc 1 khong gom duoc gi, AI chi dung title
# ============================================================

# Cac loi grounding ma ta biet: quota, permission, tool not available
_GROUNDING_FATAL_ERRORS = {
    "RESOURCE_EXHAUSTED",   # 429 grounding quota
    "PERMISSION_DENIED",    # Key khong ho tro grounding
    "INVALID_ARGUMENT",     # Tool config sai
}

# Cache trang thai grounding de tranh thu lai lien tuc khi bi cam
_grounding_disabled_until: float = 0.0   # timestamp, 0 = enabled
_grounding_disable_reason: str   = ""

# [LOCATION BLOCK] Gemini tra 400 FAILED_PRECONDITION "User location is not supported"
# khi server alwaysdata bi chan tam thoi. Tat ca key cung server deu bi → khong retry.
# Sau GEMINI_LOCATION_BLOCK_S giay moi thu lai (default 30 phut).
_gemini_location_block_until: float = 0.0
GEMINI_LOCATION_BLOCK_S: int = 1800  # 30 phut cooldown

def _is_grounding_available() -> bool:
    """Kiem tra grounding con kha dung khong (chua bi disable)."""
    global _grounding_disabled_until, _grounding_disable_reason
    if _grounding_disabled_until == 0.0:
        return True
    if time.time() > _grounding_disabled_until:
        _grounding_disabled_until = 0.0
        _grounding_disable_reason = ""
        print("[GROUNDING] Cache het han, thu lai grounding...")
        return True
    remaining = _grounding_disabled_until - time.time()
    print(f"[GROUNDING] Tam khoa ({_grounding_disable_reason}) — con {remaining:.0f}s")
    return False

def _disable_grounding_temporarily(reason: str, seconds: float = 120.0):
    """Tam khoa grounding sau loi nghiem trong."""
    global _grounding_disabled_until, _grounding_disable_reason
    _grounding_disabled_until = time.time() + seconds
    _grounding_disable_reason = reason
    print(f"[GROUNDING] TAM KHOA {seconds:.0f}s — ly do: {reason}")


def _build_genai_client(api_key: str):
    """
    Tao google-genai Client voi API key cu the.
    [CLOUD] Neu co GEMINI_PROXY_URL (Cloudflare Worker): dung base_url cua SDK.
    [CLOUD] Neu chi co GOOGLE_SCRIPT_RSS_URL: KHONG dung base_url vi GAS khong
            ho tro sub-path /exec/v1beta/... -> redirect ve login page (401 HTML).
            Thay vao do, dung _genai_generate_via_gas() goi truc tiep qua requests.
    """
    if IS_CLOUD and GEMINI_PROXY_URL:
        # Cloudflare Worker hoac proxy ho tro arbitrary path -> dung SDK base_url
        _base = GEMINI_PROXY_URL.rstrip("/") + "/"
        return _genai.Client(
            api_key=api_key,
            http_options={"base_url": _base},
        )
    # PC hoac cloud khong co proxy tuong minh -> goi Gemini API truc tiep
    return _genai.Client(api_key=api_key)


# --- [NANG CAP - STRUCTURED OUTPUTS CHO GEMINI, DONG BO VOI response_format
# json_object cua Groq] ---
# [AUTO JSON 100%] Truoc day Gemini CHI duoc yeu cau "output ONLY the JSON"
# qua PROMPT (text instruction) — van co xac suat nho Gemini "ngao" (chen
# markdown fences ```json, thieu key, hoac lac dinh dang) giong nhu Groq da
# tung gap phai. Gio bat "Structured Outputs" — co che CUNG cua chinh Gemini
# API (response_mime_type="application/json" + response_schema), KHONG phai
# chi dua vao prompt — Gemini SE BI EP ve mat ky thuat phai sinh ra JSON dung
# schema nay, khong the sinh markdown/text thua/thieu key.
#
# [GIOI HAN QUAN TRONG] response_schema KHONG the dung DONG THOI voi "tools"
# (function calling / code execution) trong CUNG 1 request — day la gioi han
# cua chinh Gemini API. Vi vay CHI bat structured outputs o cac nhanh KHONG
# dung tool (thinking-only hoac khong-tool), con nhanh SANDBOX (code_exec,
# tin "heavy") van phai dua vao prompt-instruction + JSON extraction/repair
# nhu cu (khong the ep schema khi dang bat tools cung luc).
_GEMINI_SCORE_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "diem":    {"type": "NUMBER",  "description": "Diem tac dong 0.0-10.0, 1 chu so thap phan."},
        "summary": {"type": "STRING",  "description": "Tieng Viet khong dau, toi da 10 tu, tin hieu giao dich."},
        "content": {"type": "STRING",  "description": "Tom tat noi dung/so lieu quan trong lam can cu cham diem."},
    },
    "required": ["diem", "summary", "content"],
}


def _build_grounding_tools(use_url_context: bool = True) -> list:
    """
    [NANG CAP — CODE EXECUTION SANDBOX] Xay dung danh sach tools cho google-genai SDK.

    TRUOC DAY: GoogleSearch + UrlContext (Gemini tu search Internet - grounding native).
    BAY GIO : Google Search Grounding bi TAT hoan toan. Du lieu tin tuc da duoc
    gom san o BUOC 1 (ben ngoai, qua Tavily — xem _gather_news_data_for_gemini)
    va nhet thang vao prompt. O day chi con BAT 1 tool duy nhat:

      Code Execution — cho Gemini mot sandbox Python NOI BO (KHONG Internet) de
      tu chay code neu can (doi chieu so lieu, tinh %, kiem tra logic...) truoc
      khi chot diem. Vi sandbox khong co mang, AI khong the tu search o day —
      day chinh la ly do BUOC 1 phai gom du lieu day du TRUOC khi "nhot chuong".

    Tham so use_url_context giu lai de tuong thich chu ky goi ham cu (khong
    con tac dung — url_context la tool phu thuoc Google Search, da bi tat).

    [SDK] Dung _genai_types.Tool(code_execution=...) thay vi dict raw JSON.
    """
    try:
        tools = [_genai_types.Tool(code_execution=_genai_types.ToolCodeExecution())]
    except Exception as e:
        print(f"[TOOLS] Khong tao duoc Code Execution tool ({e}) — chay khong tool nao.")
        tools = []
    return tools


def _extract_grounding_metadata(candidate: dict) -> dict:
    """
    Trich xuat metadata tu grounding result de log va debug.
    Tra ve dict: {searched: bool, queries: list[str], sources: list[str], chunks: int}
    """
    meta = {"searched": False, "queries": [], "sources": [], "chunks": 0}

    try:
        gm = candidate.get("groundingMetadata", {})
        if not gm:
            return meta

        meta["searched"] = True

        # [FIX] Chi lay webSearchQueries that, bo searchEntryPoint.renderedContent (HTML/CSS widget)
        for q in gm.get("webSearchQueries", []):
            q = q.strip()
            if q and q not in meta["queries"]:
                meta["queries"].append(q)

        # Sources / grounding chunks
        for chunk in gm.get("groundingChunks", []):
            web = chunk.get("web", {})
            src = web.get("uri", web.get("title", ""))
            if src:
                meta["sources"].append(src[:120])
        meta["chunks"] = len(gm.get("groundingChunks", []))

    except Exception as e:
        print(f"[GROUNDING-META] Loi doc metadata: {e}")

    return meta


def _detect_not_found_signal(response_text: str, title: str) -> bool:
    """
    Phat hien Gemini bao khong tim thay tin goc.
    Dua tren cac cum tu pho bien ma model tra ve.
    """
    NOT_FOUND_PATTERNS = [
        "not found", "could not find", "unable to find",
        "no results", "no article", "article not available",
        "article has been deleted", "page not found",
        "cannot access", "access denied", "404",
        "similar news", "related news instead",
        "could not locate", "no specific article",
        "bai bao khong tim thay", "khong tim thay",
        "khong truy cap duoc",
    ]
    rt_lower = response_text.lower()
    return any(pat in rt_lower for pat in NOT_FOUND_PATTERNS)


def _parse_grounded_response(raw_response: dict) -> tuple[str, str, dict]:
    """
    Trich xuat:
      - text: noi dung phan hoi tu AI (co the la JSON hoac text thuong)
      - fetch_mode: 'grounded' | 'grounded_sim' | 'title_only'
      - meta: grounding metadata dict

    Xu ly cac truong hop edge:
      - Candidate thieu content/parts
      - finishReason SAFETY / RECITATION / MAX_TOKENS
      - groundingMetadata hoan toan vang
      - Response co nhieu parts (text + tool_result)
    """
    fetch_mode = "title_only"
    full_text  = ""
    meta       = {"searched": False, "queries": [], "sources": [], "chunks": 0}

    try:
        if "candidates" not in raw_response or not raw_response["candidates"]:
            block_reason = raw_response.get("promptFeedback", {}).get("blockReason", "UNKNOWN")
            print(f"[GROUNDING-PARSE] Khong co candidates | blockReason={block_reason}")
            return "", "title_only", meta

        candidate     = raw_response["candidates"][0]
        finish_reason = candidate.get("finishReason", "UNKNOWN")

        # Safety block -> content vi pham chinh sach -> bo qua
        if finish_reason == "SAFETY":
            print(f"[GROUNDING-PARSE] finishReason=SAFETY — bo qua")
            return "", "title_only", meta

        # RECITATION -> copyright block -> tra marker de caller biet fallback
        # KHONG tra "" binh thuong, de caller phan biet voi "response rong do loi khac"
        if finish_reason == "RECITATION":
            print(f"[GROUNDING-PARSE] finishReason=RECITATION — danh dau de fallback title_only")
            return "__RECITATION__", "title_only", meta

        content = candidate.get("content", {})
        parts   = content.get("parts", [])

        if not parts:
            print(f"[GROUNDING-PARSE] Candidate thieu parts | finishReason={finish_reason}")
            return "", "title_only", meta

        # Gop toan bo text tu cac parts (co the co nhieu part: text + function_call + ...)
        # [FIX] Noi truc tiep KHONG dung "\n" — vi Gemini grounding hay chia 1 chuoi JSON
        # thanh nhieu part nho (dac biet doan co grounding citation). Neu diem chia roi
        # dung giua 1 string value trong JSON, noi bang "\n" se chen 1 newline RAW vao
        # giua chuoi -> json.loads() bao "Invalid control character" -> extract_json that bai.
        text_parts = []
        for p in parts:
            t = p.get("text", "").strip()
            if t:
                text_parts.append(t)
        full_text = "".join(text_parts).strip()

        if not full_text:
            print(f"[GROUNDING-PARSE] Tat ca parts deu rong | finishReason={finish_reason}")
            return "", "title_only", meta

        # Doc grounding metadata
        meta = _extract_grounding_metadata(candidate)

        # Quyet dinh fetch_mode
        if meta["searched"] and meta["chunks"] > 0:
            # Co grounding real, kiem tra xem co phai tin tuong tu khong
            not_found = _detect_not_found_signal(full_text, "")
            fetch_mode = "grounded_sim" if not_found else "grounded"
        elif meta["searched"]:
            # AI co search nhung khong lay duoc chunk cu the
            fetch_mode = "grounded_sim"
        else:
            fetch_mode = "title_only"

        if finish_reason == "MAX_TOKENS":
            print(f"[GROUNDING-PARSE] CANH BAO: MAX_TOKENS, response bi cat")

    except Exception as e:
        import traceback
        print(f"[GROUNDING-PARSE] Loi parse: {e}")
        print(traceback.format_exc())

    return full_text, fetch_mode, meta



def _parse_grounded_response_sdk(
    sdk_response,
    prelim_mode: str = "title_only",
    prelim_sources: list = None,
    prelim_queries: list = None,
    tool_available: bool = None,
) -> tuple[str, str, dict]:
    """
    [SDK] Trich xuat text, fetch_mode, metadata tu google-genai SDK response object.
    Tuong duong _parse_grounded_response() nhung nhan SDK object thay vi dict thuong.

    [NANG CAP — SANDBOX] Truoc day "searched"/"sources"/"queries" doc tu
    candidate.grounding_metadata (chi co khi dung tool Google Search native).
    Gio Gemini dung tool Code Execution (khong sinh grounding_metadata) nen
    "da tim thay du lieu hay chua" duoc quyet dinh o BUOC 1 BEN NGOAI (Tavily —
    xem _gather_news_data_for_gemini) va truyen vao qua prelim_mode/prelim_sources/
    prelim_queries. Ham nay chi con doc TEXT + finishReason tu response, roi
    ket hop voi ket qua Buoc 1 de quyet dinh fetch_mode cuoi cung.

    Xu ly cac edge case:
      - finishReason SAFETY / RECITATION / MAX_TOKENS
      - Nhieu candidates/parts
      - Sandbox co the chen them part executable_code/code_execution_result —
        chi log de debug, khong anh huong toi viec trich text JSON cuoi cung.
    """
    fetch_mode = "title_only"
    full_text  = ""
    meta       = {"searched": False, "queries": [], "sources": [], "chunks": 0}

    try:
        if sdk_response is None:
            print("[GROUNDING-SDK-PARSE] Response la None")
            return "", "title_only", meta

        # Lay candidates tu SDK response
        candidates = getattr(sdk_response, "candidates", None)
        if not candidates:
            block_reason = "UNKNOWN"
            try:
                block_reason = str(getattr(sdk_response, "prompt_feedback", ""))
            except Exception:
                pass
            print(f"[GROUNDING-SDK-PARSE] Khong co candidates | blockReason={block_reason}")
            return "", "title_only", meta

        candidate     = candidates[0]
        finish_reason = "STOP"
        try:
            fr = getattr(candidate, "finish_reason", None)
            finish_reason = fr.name if hasattr(fr, "name") else str(fr) if fr else "STOP"
        except Exception:
            pass

        if finish_reason == "SAFETY":
            print(f"[GROUNDING-SDK-PARSE] finishReason=SAFETY — bo qua")
            return "", "title_only", meta

        if finish_reason == "RECITATION":
            print(f"[GROUNDING-SDK-PARSE] finishReason=RECITATION — fallback title_only")
            return "__RECITATION__", "title_only", meta

        # Lay text tu content parts
        try:
            content_obj = getattr(candidate, "content", None)
            # [FIX] getattr(..., []) chi tra default khi attribute KHONG TON TAI.
            # SDK google-genai doi khi tra content.parts = None (attribute co that, gia
            # tri None) — vd response chi co thinking-block/tool-call, khong co text part.
            # Luc do getattr tra thang None -> "for p in parts" nem
            # "'NoneType' object is not iterable" -> roi vao except -> fallback .text cung
            # fail lang le -> full_text rong -> bi coi la "response rong" -> retry oan,
            # trong khi Gemini da tra loi thanh cong that (token da tinh phi).
            # Dung "or []" de bat ca 2 truong hop: attribute thieu VA attribute=None.
            parts = (getattr(content_obj, "parts", None) or []) if content_obj else []
            text_parts = []
            for p in parts:
                t = getattr(p, "text", None) or ""
                t = t.strip()
                if t:
                    text_parts.append(t)
            # [FIX] Noi truc tiep KHONG dung "\n" — ly do giong het _parse_grounded_response()
            # o tren: SDK grounding cung chia part giua chuoi JSON, "\n" se chen newline raw
            # vao giua string value -> vo JSON.
            full_text = "".join(text_parts).strip()
        except Exception as _pe:
            # Fallback: thu .text truc tiep
            try:
                full_text = (sdk_response.text or "").strip()
            except Exception as _pe2:
                # [FIX] Log ro nguyen nhan fallback that bai thay vi nuot lang le —
                # neu khong se khong biet vi sao full_text van rong sau ca 2 lop fallback.
                print(f"[GROUNDING-SDK-PARSE] Fallback .text cung that bai: {_pe2}")
            print(f"[GROUNDING-SDK-PARSE] Parts extraction loi: {_pe}")

        if not full_text:
            print(f"[GROUNDING-SDK-PARSE] Tat ca parts deu rong | finishReason={finish_reason}")
            return "", "title_only", meta

        # [NANG CAP — SANDBOX] "searched"/"sources"/"queries" gio lay tu ket qua
        # Buoc 1 (Tavily, ben ngoai) thay vi grounding_metadata cua SDK — tool
        # Code Execution khong sinh ra grounding_metadata.
        meta["searched"] = (prelim_mode == "grounded")
        meta["sources"]  = list(prelim_sources or [])
        meta["queries"]  = list(prelim_queries or [])
        meta["chunks"]   = len(meta["sources"])

        # [FIX LOG MO HO - SANDBOX] Truoc day CHI log khi AI THAT SU chay code
        # (_ran_code=True) va im lang hoan toan khi khong chay -> nguoi doc log
        # de hieu nham la "loi/khong hoat dong" khi thay tin co "[SANDBOX]" con
        # tin khac thi khong. Thuc te day la HANH VI BINH THUONG: Gemini duoc
        # CAP QUYEN dung tool Code Execution nhung TU QUYET DINH co dung hay
        # khong tuy tin (tin don gian khong can doi chieu so lieu thi khong
        # chay code cung dung). Gio LUON log 1 trong 2 dong ro rang de phan
        # biet "khong chay vi AI thay khong can" voi "tool khong duoc cap"
        # (truong hop sau da duoc log rieng qua mode_tag="no_tool+..." o noi goi).
        try:
            _ran_code = any(
                getattr(p, "executable_code", None) is not None
                or getattr(p, "code_execution_result", None) is not None
                for p in parts
            )
            if _ran_code:
                print("[SANDBOX] Gemini DA CHAY Code Execution trong luc cham tin nay.")
            elif tool_available:
                print("[SANDBOX] Tool Code Execution CO SAN nhung Gemini KHONG chay "
                      "(tu danh gia khong can doi chieu so lieu bang code cho tin nay).")
        except Exception:
            pass

        # Quyet dinh fetch_mode dua tren Buoc 1 (co gom duoc du lieu khong) +
        # tu nhan dinh cua AI trong text (co flag [SIMILAR_NEWS_USED] hay khong).
        if meta["searched"]:
            not_found = _detect_not_found_signal(full_text, "")
            fetch_mode = "grounded_sim" if not_found else "grounded"
        else:
            fetch_mode = "title_only"

        if finish_reason == "MAX_TOKENS":
            print(f"[GROUNDING-SDK-PARSE] CANH BAO: MAX_TOKENS, response bi cat")

    except Exception as e:
        import traceback as _tb
        print(f"[GROUNDING-SDK-PARSE] Loi parse: {e}")
        print(_tb.format_exc())

    return full_text, fetch_mode, meta


# ============================================================
# KEY ROTATION MANAGER
# Moi key co RateLimiter rieng (RPM/RPD doc lap)
# Xoay round-robin TRUOC khi goi, khong doi 429 moi xoay
# ============================================================
class KeyRotationManager:
    def __init__(self, keys, rpm_limit, rpd_limit, rpd_tag="", min_delay=None):
        # BUG FIX: loc bo cac key rong - tranh crash khi goi API voi key=""
        valid_keys = [k for k in keys if k and k.strip()]
        if not valid_keys:
            raise ValueError("GEMINI_API_KEYS rong! Them it nhat 1 key hop le (khong phai chuoi rong).")
        self.keys    = valid_keys
        self.n       = len(valid_keys)
        # [MODEL DU PHONG] rpd_tag: "" = model chinh, "lite" = model du phong.
        # Dung de luu file RPD RIENG BIET cho tung model (xem rpd_save_current/_rpd_file_path).
        self.rpd_tag  = rpd_tag
        # [FIX MIN-DELAY BUG] min_delay rieng cho tung manager (vd Groq dung
        # GROQ_MIN_DELAY thay vi bi ep dung chung MIN_DELAY_BETWEEN_CALLS cua Gemini).
        self.limiters = [RateLimiter(rpm_limit, rpd_limit, rpd_tag=rpd_tag, min_delay=min_delay)
                          for _ in valid_keys]
        self._index  = 0

    def reset_all_if_needed(self):
        """
        [FIX BUG RPD - MODEL DU PHONG/LITE KHONG RESET DUNG NGAY] Truoc day moi
        RateLimiter tu kiem tra va reset rieng CHINH NO trong reset_day_if_needed(),
        chi duoc goi khi key DO duoc can_call() cham toi (tuc la khi no thuc su
        toi luot trong vong xoay round-robin). Voi cac manager it duoc dung (vd
        model du phong "lite" — chi kich hoat khi model chinh het RPD, co the ca
        chuc key khong duoc goi toi trong nhieu ngay lien tuc), qua ngay moi CHI
        co 1-2 key (nhung key vua may duoc xoay toi) duoc reset ve 0, con lai
        VAN GIU nguyen count cu cua hom truoc trong bo nho. Khi key vua reset goi
        rpd_save_current(tag), no LUU CA MANAGER (tat ca key) vao file — ket qua
        la file cua NGAY MOI bi ghi de boi 1 snapshot LAI TRON: vai key =0 (vua
        reset), da so con lai van ~max cu -> nhin nhu "khong duoc reset".

        Fix: kiem tra CA MANAGER — neu BAT KY limiter nao da qua moc reset, RESET
        DONG THOI toan bo limiters trong manager nay ve 0 TRUOC KHI bat dau vong
        xoay key, roi luu file 1 lan duy nhat voi TOAN BO da ve 0 dung nghia.
        Goi o dau acquire_next() — ap dung cho MOI manager (chinh/du phong/groq/
        tavily), khong chi rieng "lite", nhung tac dung ro nhat o cac manager it
        duoc poll thuong xuyen.

        [FIX v2 - QUAN TRONG] Ban dau ham nay CHI kiem tra limiter DAU TIEN
        (gia dinh tat ca limiter cung manager luon dong bo cung 1 day_reset_at).
        Gia dinh nay SAI trong thuc te: RateLimiter.can_call() van con goi
        self.reset_day_if_needed() RIENG cho tung instance (giu de tuong thich
        nguoc/an toan). Neu 1 key (vd K1, index 0) tinh co da duoc can_call()
        cham toi va TU reset+advance day_reset_at cua NO sang moc TIEP THEO
        (ngay mai) TRUOC KHI reset_all_if_needed() nay kip chay cho ca manager,
        thi kiem tra "chi limiter dau tien" se thay day_reset_at[0] da o tuong
        lai (ngay mai) va KET LUAN SAI la "chua toi gio reset" -> bo qua khong
        reset cac limiter con lai van con dang stuck o count cu — DAY CHINH LA
        NGUYEN NHAN file rpd_lite van khong duoc reset dung sau ban fix dau
        tien. Sua lai: kiem tra TAT CA limiter (any(...)), chi can 1 cai da qua
        moc la coi ca manager can dong bo lai tu dau.
        """
        if not self.limiters:
            return
        now = time.time()
        # [FIX v2] Dung any() tren TOAN BO limiter, KHONG chi limiter dau tien —
        # xem giai thich chi tiet trong docstring o tren.
        if not any(now >= lim.day_reset_at for lim in self.limiters):
            return
        old_counts = [lim.day_count for lim in self.limiters]
        new_reset_at = RateLimiter._next_reset_ts()
        for lim in self.limiters:
            lim.day_count    = 0
            lim.day_reset_at = new_reset_at
        _tag_label = f" [{self.rpd_tag}]" if self.rpd_tag else ""
        _reset_vn  = datetime.fromtimestamp(new_reset_at, tz=_VN_TZ).strftime('%H:%M VN')
        print(f"[RATE]{_tag_label} Reset RPD CA {self.n} KEY (da dung: {old_counts}). "
              f"Reset tiep theo: {_reset_vn}")
        try:
            rpd_save_current(self.rpd_tag)
        except Exception:
            pass

    def acquire_next(self):
        """
        Chon key tiep theo round-robin va acquire slot.
        Neu tat ca key het slot: cho key mo slot som nhat.
        [FIX BUG 3] Dung while True thay vi de quy tranh stack overflow
        khi tat ca key bi 429 lien tuc nhieu gio.
        [FIX HANG] Neu tat ca key het RPD hoac bi penalty dai: raise RuntimeError
        thay vi ngu 86400s -> caller (call_gemini_priority) se return None an toan.
        """
        # [FIX BUG RPD] Reset DONG BO ca manager truoc khi xoay key — xem
        # reset_all_if_needed() phia tren. Dam bao file RPD cua ngay moi luon
        # phan anh dung TOAN BO key ve 0, khong bi ket qua "nua reset nua cu" o
        # cac manager it duoc poll (dien hinh la model du phong "lite").
        self.reset_all_if_needed()
        while True:
            if _shutdown_requested:
                raise RuntimeError("Shutdown requested — thoat acquire_next")
            for attempt in range(self.n):
                idx     = (self._index + attempt) % self.n
                limiter = self.limiters[idx]
                ok, reason = limiter.can_call()
                if ok:
                    limiter.acquire()
                    self._index = (idx + 1) % self.n
                    print(f"[KEY] Su dung K{idx+1}/{self.n} | {reason}")
                    return self.keys[idx], idx

            wait_info = self._find_shortest_wait()
            if wait_info is None:
                # [FIX HANG] Tat ca key het RPD hoac bi penalty qua dai (>300s).
                # Khong co key nao co the phuc hoi trong thoi gian hop ly.
                # Raise de caller thoat, tranh ngu 86400s.
                raise RuntimeError(
                    f"[KEY] Het tat ca {self.n} key (RPD exhausted / long penalty) "
                    f"— khong the tiep tuc phien nay"
                )
            print(f"[KEY] Tat ca {self.n} key het slot. Cho {wait_info['wait']:.0f}s (Key {wait_info['idx']+1})...")
            set_task(f"ALL KEYS BUSY - Cho {wait_info['wait']:.0f}s")
            _interruptible_sleep(wait_info['wait'])

    def _find_shortest_wait(self):
        # [FIX HANG] Chi tinh wait cho key con kha dung (chua het RPD va chua bi penalty dai).
        # Key bi RPD exhausted (day_count >= rpd_limit) hoac bi penalty > 300s (auth/RPD trick)
        # se bi bo qua — tranh _find_shortest_wait tra ve 86400s khien acquire_next() ngu 24h.
        best = {"wait": float("inf"), "idx": -1}
        now  = time.time()
        for idx, limiter in enumerate(self.limiters):
            limiter.reset_day_if_needed()
            # Bo qua key da het RPD — khong the dung cho den ngay mai
            if limiter.day_count >= limiter.rpd_limit:
                continue
            # Bo qua key bi penalty qua 60s (RPD exhausted = +86400s, auth = +86400s)
            # Giam tu 300s xuong 60s: key bi 429-RPM chi bi +30s penalty -> van duoc dua vao
            # tinh wait; key bi RPD/auth bi +86400s -> bi loai ra ngay.
            penalty_remaining = limiter.last_call_time - now
            if penalty_remaining > 60:
                continue
            min_delay_wait = max(0.0, limiter.min_delay - (now - limiter.last_call_time))
            rpm_wait = 0.0
            if limiter.minute_window:
                oldest   = limiter.minute_window[0]
                age      = now - oldest
                if age < 60:
                    rpm_wait = max(0.0, 60.0 - age + 1.0)
            total_wait = max(min_delay_wait, rpm_wait)
            if total_wait < best["wait"]:
                best = {"wait": total_wait, "idx": idx}
        if best["idx"] == -1:
            # Tat ca key het RPD hoac bi penalty dai — tra ve None de acquire_next() thoat
            return None
        return best

    _MAX_429_PENALTY = 900.0  # cap 15 phut cho 1 lan penalty 429, tranh header di khoa key qua lau

    def mark_key_error(self, key_index, status_code, retry_after=None, kind=None):
        """
        Ghi nhan loi 429 cho 1 key cu the.
        [AUTO] Neu server tra ve header retry-after (Groq va Tavily deu co),
        dung CHINH XAC gia tri do thay vi doan cung +30s — bam sat thoi gian
        server thuc su yeu cau cho, tranh cho thua (lang phi) hoac cho thieu
        (bi 429 lai ngay). retry_after=None -> giu hanh vi cu (+30s).

        [FIX] retry_after co the la str (raw header) hoac so (da parse san boi
        _parse_retry_after). Parse an toan bang try/except — neu gia tri di
        dang (khong phai so, am, NaN...) thi fallback ve 30s thay vi crash va
        lam key khong bi penalty (bi 429 lai ngay lap tuc).
        [CAP] Gioi han penalty toi da _MAX_429_PENALTY (mac dinh 900s = 15p)
        de 1 header retry-after bat thuong (vd server tra nham vai gio) khong
        khoa chet 1 key qua lau — RPD that su van duoc xu ly rieng o cho khac.

        [AUTO-FIX v2] Tham so moi `kind` (tu classify_and_log_429): neu
        kind == "rpd" (key da THUC SU het quota NGAY, xac dinh qua header
        x-ratelimit-remaining-requests=0 + reset > 1h, khong phai doan mo),
        thi KHONG dung penalty ngan (30-900s) nua vi vo ich — server se van
        tra 429 lien tuc trong nhieu gio toi. Thay vao do danh dau
        day_count = rpd_limit NGAY LAP TUC de acquire_next()/can_call() loai
        han key nay khoi vong xoay cho toi khi reset_day_if_needed() (dung
        moc reset thuc te cua tung ngay, khong phai 24h cung nhac tu thoi
        diem loi) — tranh bot cu retry vo ich vao key da chet hom nay.
        """
        if status_code != 429:
            return
        limiter = self.limiters[key_index]

        if kind == "rpd":
            limiter.day_count = limiter.rpd_limit
            print(f"[KEY] K{key_index+1} XAC NHAN het RPD hom nay (header remaining=0, "
                  f"reset >1h) - danh dau exhausted, loai khoi vong xoay den ngay mai.")
            return

        penalty = 30.0
        if retry_after is not None:
            try:
                _val = float(retry_after)
                if _val > 0:
                    penalty = _val
            except (TypeError, ValueError):
                print(f"[KEY] K{key_index+1} retry-after khong hop le "
                      f"({retry_after!r}) - dung default 30s")
        penalty = min(max(penalty, 1.0), self._MAX_429_PENALTY)
        _kind_label = f" [{kind}]" if kind else ""
        print(f"[KEY] K{key_index+1} bi 429{_kind_label} - penalty +{penalty:.0f}s"
              f"{' (tu retry-after/header)' if retry_after is not None else ''}")
        limiter.last_call_time = time.time() + penalty

    def has_available_key_excluding(self, excluded_idx):
        """
        Kiem tra con it nhat 1 key KHAC excluded_idx co the goi ngay khong.
        Key bi penalty (last_call_time > now), day RPM, het RPD -> khong tinh.
        Dung de quyet dinh skip sleep khi 429.
        """
        now = time.time()
        for idx, limiter in enumerate(self.limiters):
            if idx == excluded_idx:
                continue
            limiter.reset_day_if_needed()
            if limiter.day_count >= limiter.rpd_limit:
                continue
            while limiter.minute_window and (now - limiter.minute_window[0]) >= 60:
                limiter.minute_window.popleft()
            if len(limiter.minute_window) >= limiter.rpm_limit:
                continue
            if limiter.last_call_time > now:
                continue  # dang bi penalty tu mark_key_error
            return True
        return False

    def total_slots_available(self):
        """
        Tong so slot con trong tren tat ca key (RPM window).
        Dung thay cho rate_limiter[0].status() de tinh batch_size.
        """
        now   = time.time()
        total = 0
        for limiter in self.limiters:
            limiter.reset_day_if_needed()
            if limiter.day_count >= limiter.rpd_limit:
                continue
            while limiter.minute_window and (now - limiter.minute_window[0]) >= 60:
                limiter.minute_window.popleft()
            if limiter.last_call_time > now:
                continue  # key dang bi penalty
            free = limiter.rpm_limit - len(limiter.minute_window)
            if free > 0:
                total += free
        return total

    def all_rpd_exhausted(self):
        """
        [MODEL DU PHONG] True neu TAT CA key trong manager nay da het RPD hom nay
        (day_count >= rpd_limit). Dung de quyet dinh co nhay sang model du phong
        khong. Goi reset_day_if_needed() truoc de dam bao count phan anh dung
        ngay RPD hien tai (tranh false-positive qua dem sau moc reset London).
        """
        for limiter in self.limiters:
            limiter.reset_day_if_needed()
            if limiter.day_count < limiter.rpd_limit:
                return False
        return True

    def status_all(self):
        parts = []
        for i, limiter in enumerate(self.limiters):
            rpm_cur, rpm_max, rpd_cur, rpd_max = limiter.status()
            _cur_tpm = limiter.current_tpm()
            _ceil    = limiter.tpm_ceiling
            if _ceil is not None:
                _pct  = int(_cur_tpm / _ceil * 100) if _ceil > 0 else 0
                tpm_s = f" tpm={_cur_tpm:,}/{_ceil:,}({_pct}%)"
            else:
                tpm_s = f" tpm={_cur_tpm:,}/probe"
            parts.append(f"K{i+1}:[{rpm_cur}/{rpm_max}rpm {rpd_cur}/{rpd_max}rpd{tpm_s}]")
        return " | ".join(parts)


class RateLimiter:
    # [FIX RPD v5] Reset RPD theo GIO MO PHIEN LONDON (khong con dung Pacific midnight).
    # Moc reset: 08:00 gio London (Europe/London), tu dong DST qua pytz:
    #   - GMT (mua dong, UTC+0) -> 08:00 London = 08:00 UTC
    #   - BST (mua he,   UTC+1) -> 08:00 London = 07:00 UTC
    # Luu y: day cung chinh la 2 moc UTC ma Gemini dung de reset quota thuc te
    # (00:00 Pacific: PST=08:00 UTC mua dong, PDT=07:00 UTC mua he) — Anh va My
    # lech UTC dung 8 tieng nen 2 quy uoc trung khop hau het trong nam, chi lech
    # ~1 tuan vao thang 3 va thang 10-11 (My va EU doi DST khac ngay nhau).
    # => KHONG hardcode gio UTC co dinh. _next_reset_ts() duoc patch sang
    # _rpd_next_reset_ts() (dung pytz Europe/London) sau khi RateLimiter duoc dinh nghia.
    _LONDON_RESET_HOUR_UTC = 8   # legacy fallback (mua dong/GMT), khong con dung truc tiep

    @staticmethod
    def _next_reset_ts() -> float:
        """
        Fallback thuan UTC (chua co DST) — CHI dung neu pytz/Europe/London khong
        kha dung. Binh thuong ham nay da duoc patch sang _rpd_next_reset_ts()
        (dung Europe/London, tu dong GMT/BST) ngay sau khi class duoc dinh nghia.
        """
        now_utc = datetime.now(tz=timezone.utc)
        reset_today = now_utc.replace(
            hour=RateLimiter._LONDON_RESET_HOUR_UTC,
            minute=0, second=0, microsecond=0
        )
        if now_utc >= reset_today:
            # Da qua gio reset hom nay: reset tiep theo la ngay mai
            return (reset_today + timedelta(days=1)).timestamp()
        return reset_today.timestamp()

    def __init__(self, rpm_limit, rpd_limit, rpd_tag="", min_delay=None):
        self.rpm_limit      = rpm_limit
        self.rpd_limit      = rpd_limit
        # [MODEL DU PHONG] rpd_tag: "" = model chinh, "lite" = model du phong.
        # Dung de biet luu/doc file RPD nao khi reset_day_if_needed() tu goi
        # rpd_save_current(self.rpd_tag).
        self.rpd_tag        = rpd_tag
        # [FIX MIN-DELAY BUG] Truoc day min-delay giua 2 call CUNG 1 key luon
        # dung chung 1 hang so global MIN_DELAY_BETWEEN_CALLS (= GEMINI_MIN_DELAY),
        # khien GROQ_MIN_DELAY khai bao rieng cho Groq khong bao gio duoc dung
        # (dead code) — Groq key bi ban qua nhanh, gop phan gay 429 TPM lien tuc.
        # Gio moi RateLimiter co the nhan min_delay RIENG; None -> dung mac dinh
        # global (giu nguyen hanh vi cu cho Gemini).
        self.min_delay      = min_delay if min_delay is not None else MIN_DELAY_BETWEEN_CALLS
        self.minute_window  = deque()
        self.day_count      = 0
        # [FIX RPD v5] day_reset_at: timestamp UTC cua lan reset ke tiep.
        # _next_reset_ts() da duoc patch sang _rpd_next_reset_ts() (dung London TZ).
        self.day_reset_at   = RateLimiter._next_reset_ts()
        self.last_call_time = 0
        # [V7 TPM] Tracking tokens thuc te trong 1 phut (sliding window)
        self.tpm_window     = deque()
        self.tpm_ceiling    = None   # phat hien dong tai runtime qua 429 TPM
        # [FIX 429-RPD] Dem so lan 429 lien tiep KHONG xac dinh duoc loai (khong co
        # structured QuotaFailure tu Google) tren key nay. Dung de escalate an toan:
        # 1-2 lan mo ho -> coi nhu RPM tam thoi (rotate/backoff binh thuong).
        # >= nguong (xem UNKNOWN_429_ESCALATE_THRESHOLD) ma van mo ho -> nghi ngo
        # thuc su het RPD, danh dau exhausted de tranh loop vo ich ca ngay.
        # Reset ve 0 ngay khi key nay goi API thanh cong tro lai.
        self.unknown_429_count = 0
        _reset_vn  = datetime.fromtimestamp(self.day_reset_at, tz=_VN_TZ).strftime('%H:%M VN')
        _tag_label = f" [{self.rpd_tag}]" if self.rpd_tag else ""
        print(f"[RATE]{_tag_label} RPD reset ke tiep luc {_reset_vn} (08:00 gio mo phien London)")

    def reset_day_if_needed(self):
        """
        [FIX RPD v5] Reset dem RPD khi qua gio reset chinh xac (08:00 gio London).
        _next_reset_ts() da duoc patch sang _rpd_next_reset_ts() (co DST GMT/BST).
        Sau khi reset: luu local + upload GitLab ngay de instance kia cung biet ngay moi.
        [FIX PENALTY] Khi ngay reset, xoa luon last_call_time (penalty cu) de tranh
        penalty 86400s tu hom qua van con hieu luc sang hom nay, khien toan bo key
        bi bao 'het slot' du day_count=0 (hien thi 0/15rpd) nhung last_call_time > now.
        """
        now = time.time()
        if now >= self.day_reset_at:
            old_count = self.day_count
            self.day_count    = 0
            self.day_reset_at = RateLimiter._next_reset_ts()
            # [FIX] Xoa penalty cu khi sang ngay moi — quota Gemini API reset theo ngay,
            # penalty 86400s tu hom qua khong con co nghia nua. Neu khong xoa, key
            # bi block ca ngay moi du day_count=0 vi last_call_time > now van True.
            if self.last_call_time > now:
                _pen_rem = self.last_call_time - now
                self.last_call_time = 0
                _tag_label_pen = f" [{self.rpd_tag}]" if self.rpd_tag else ""
                print(f"[RATE]{_tag_label_pen} Xoa penalty cu ({_pen_rem:.0f}s con lai) "
                      f"do day reset — key san sang dung lai ngay.")
            _reset_vn  = datetime.fromtimestamp(self.day_reset_at, tz=_VN_TZ).strftime('%H:%M VN')
            _tag_label = f" [{self.rpd_tag}]" if self.rpd_tag else ""
            print(f"[RATE]{_tag_label} Reset RPD (da dung {old_count} calls). Reset tiep theo: {_reset_vn}")
            # Luu + upload ngay sau reset de GitLab/instance kia thay count=0 cua ngay moi
            # [MODEL DU PHONG] Luu dung file RPD theo tag cua limiter nay ("" = chinh, "lite" = du phong)
            try:
                rpd_save_current(self.rpd_tag)
            except Exception:
                pass

    def record_tokens(self, tokens_used: int):
        """Ghi nhan so token thuc te cua 1 call vao sliding window 60s."""
        now = time.time()
        self.tpm_window.append((now, tokens_used))

    def current_tpm(self) -> int:
        """TPM hien tai trong 60s gan nhat."""
        now = time.time()
        while self.tpm_window and (now - self.tpm_window[0][0]) >= 60:
            self.tpm_window.popleft()
        return sum(t for _, t in self.tpm_window)

    def tpm_headroom(self, tpm_limit: int) -> int:
        """So token con co the dung trong phut nay ma khong vuot tpm_limit."""
        return max(0, tpm_limit - self.current_tpm())

    def can_call(self):
        self.reset_day_if_needed()
        now = time.time()
        while self.minute_window and (now - self.minute_window[0]) >= 60:
            self.minute_window.popleft()
        if self.day_count >= self.rpd_limit:
            return False, f"Het quota ngay ({self.day_count}/{self.rpd_limit} RPD)"
        # [FIX HANG] Check penalty truoc RPM: key bi +86400s penalty se tra False ngay
        # tranh acquire_next() pick key nay roi wait_until_ready() nghi 86400s
        if self.last_call_time > now + 1.0:   # > now+1s = dang bi penalty that su
            _pen = self.last_call_time - now
            return False, f"Key dang bi penalty {_pen:.0f}s"
        if len(self.minute_window) >= self.rpm_limit:
            return False, f"Qua gioi han phut ({len(self.minute_window)}/{self.rpm_limit} RPM)"
        return True, "OK"

    def wait_until_ready(self, task_setter=None):
        # [FIX HANG] Cap elapsed >= 0 de tranh penalty +86400s khien wait = 86400s.
        # Key bi penalty (last_call_time = now+86400) se co elapsed am -> elapsed duoc
        # cap = 0 -> tinh wait dung. acquire_next()/_find_shortest_wait() da loai key
        # penalty truoc roi, nhung phong thu them o day cho chac.
        _MAX_WAIT_CAP = 120.0  # Cap 120s: du cho RPM 60s + buffer, khong bao gio 86400s
        while True:
            if _shutdown_requested:
                raise RuntimeError("Shutdown — thoat wait_until_ready")
            now     = time.time()
            # [KEY FIX] elapsed = max(0, ...) tranh am khi last_call_time = now + 86400
            elapsed = max(0.0, now - self.last_call_time)
            if elapsed < self.min_delay:
                wait = min(self.min_delay - elapsed, _MAX_WAIT_CAP)
                if task_setter:
                    task_setter(f"RATE GUARD: cho {wait:.1f}s (min delay)")
                _interruptible_sleep(wait)
                continue

            ok, reason = self.can_call()
            if ok:
                return

            # Het RPD (day_count >= rpd_limit) nhung minute_window co the rong
            if not self.minute_window:
                raise RuntimeError("Het RPD — khong the wait_until_ready")
            oldest = self.minute_window[0]
            wait   = min(max(1.0, 60.0 - (time.time() - oldest) + 1.0), _MAX_WAIT_CAP)
            if task_setter:
                task_setter(f"RPM FULL ({len(self.minute_window)}/{self.rpm_limit}) - cho {wait:.0f}s")
            print(f"[RATE] RPM day! Slot mo lai sau {wait:.0f}s...")
            _interruptible_sleep(wait)

    def record_call(self):
        now = time.time()
        self.minute_window.append(now)
        self.last_call_time = now
        self.day_count     += 1

    def refund_rpd(self):
        """
        [FIX RPD-REFUND] Hoan tra 1 RPD count khi call KHONG duoc server xu ly.
        Ap dung cho: 503 Service Unavailable, timeout (server chua xu ly request).
        KHONG ap dung cho: 429 (server da doc va tu choi), call thanh cong.

        Logic:
          - day_count -= 1 (hoang tra ve truoc acquire)
          - minute_window: pop entry cuoi (entry vua duoc append boi record_call)
            chi pop neu non-empty va entry do la 'recent' (< 5s truoc) -- tranh
            pop sai entry neu co race condition nhieu thread (hien tai single-thread OK).
          - Khong reset last_call_time: giu nguyen de MIN_DELAY_BETWEEN_CALLS hoat dong
            dung (tranh goi lai ngay lap tuc tren cung key vua bi 503).
        """
        self.day_count = max(0, self.day_count - 1)
        # Hoan tra RPM slot: pop entry cuoi neu no duoc them < 5s truoc
        if self.minute_window:
            now = time.time()
            if now - self.minute_window[-1] < 5.0:
                self.minute_window.pop()

    def acquire(self):
        # [FIX HANG] wait_until_ready() co the raise RuntimeError khi:
        #   1. _shutdown_requested = True
        #   2. Key het RPD va minute_window rong (khong co oldest de tinh rpm_wait)
        # Raise len de acquire_next() bat va raise tiep -> caller return None an toan.
        self.wait_until_ready(task_setter=set_task)
        self.record_call()

    def status(self):
        now = time.time()
        while self.minute_window and (now - self.minute_window[0]) >= 60:
            self.minute_window.popleft()
        return len(self.minute_window), self.rpm_limit, self.day_count, self.rpd_limit


# ============================================================
# KHOI TAO GLOBAL
# ============================================================
def set_task(msg):
    global current_task
    current_task = msg

# [FIX ORDER-OF-INIT] key_manager duoc khoi tao BEN DUOI (sau khi
# RateLimiter._next_reset_ts da duoc patch sang _rpd_next_reset_ts).
# Ly do: RateLimiter.__init__() goi RateLimiter._next_reset_ts() ngay khi
# tao — neu khoi tao key_manager TRUOC khi patch, 24 RateLimiter se dung
# ham fallback cu (hardcode UTC 08:00, KHONG co DST) de tinh day_reset_at
# lan dau -> sai lech 1 tieng vao mua he (BST) cho lan reset dau tien.
# rate_limiter: KHONG dung limiter[0] cung ten - thay bang key_manager.total_slots_available()

# ============================================================
# [RPD PERSISTENCE v5] Luu RPD usage moi key ra file theo ngay + GitLab sync
#
# Thiet ke:
#   - Ngay RPD = ngay theo GIO MO PHIEN LONDON (08:00 Europe/London), KHONG con
#     dung Pacific midnight. London co DST tu dong: GMT=UTC+0 (mua dong),
#     BST=UTC+1 (mua he) -> dung pytz 'Europe/London' thay vi hardcode UTC+0.
#     [Luu y] 08:00 London quy doi UTC trung khop hau het trong nam voi 00:00
#     Pacific (moc Gemini thuc su reset quota), vi Anh-My lech UTC dung 8 tieng
#     va ca 2 deu dich DST cung chieu; chi lech ~1 tuan quanh thang 3 va 10-11
#     (ngay doi gio khac nhau giua US va EU).
#
#   [FIX v5] _rpd_next_reset_ts(): tinh "08:00 London KE TIEP" chinh xac, dung
#     pytz.normalize() sau localize() de xu ly dung offset GMT/BST kho ca khi
#     thoi diem tinh nam sat ranh gioi chuyen DST. Luon dung time.time() (unix)
#     de so sanh voi reset_today.timestamp() thay vi so sanh 2 datetime-aware
#     (tranh bug khi london_now >= reset_today luon True).
#     => reset ke tiep = tomorrow_reset (binh thuong) / today_reset (clock drift).
#
#   - Moi call thanh cong: luu local NGAY (atomic, ~us), upload GitLab BACKGROUND (non-block)
#   - Throttle GitLab upload: max 1 commit moi _RPD_UPLOAD_INTERVAL giay (default 10s)
#     => 2 instance (PC + cloud) dong bo nhanh hon, overhead ~0ms cho main thread.
#   - Sau daily reset (reset_day_if_needed): luu + upload ngay de instance kia thay ngay moi.
#   - Khoi dong: pull GitLab truoc (lay count moi nhat tu PC/cloud kia),
#     merge voi file local (lay MAX moi key, khong mat count nao),
#     ap vao key_manager.limiters[].day_count.
#   - Cleanup file local cu: chi xoa file ngay khac today (theo London).
#   - Upload tren ca PC lan cloud (dung chung API key set).
# ============================================================

import datetime as _rpd_dt

# Timezone London (co DST tu dong: GMT mua dong / BST mua he) — RPD reset theo
# gio mo phien London thay vi Pacific midnight.
try:
    _LONDON_TZ = pytz.timezone('Europe/London')
except Exception:
    _LONDON_TZ = None  # fallback: GMT cung (UTC+0), sai 1h vao mua he (BST) — chap nhan duoc

# Gio mo phien London (24h, gio dia phuong London) dung lam moc reset RPD hang ngay.
# Co the override qua env RPD_RESET_HOUR_LONDON. Mac dinh 08:00 = chuan mo phien London.
RPD_RESET_HOUR_LONDON = int(os.environ.get("RPD_RESET_HOUR_LONDON", "8"))

def _rpd_london_now() -> _rpd_dt.datetime:
    """Tra ve datetime hien tai theo gio London (co DST tu dong: GMT/BST, dung pytz)."""
    utc_now = _rpd_dt.datetime.now(tz=_rpd_dt.timezone.utc)
    if _LONDON_TZ:
        return utc_now.astimezone(_LONDON_TZ)
    # Fallback khi pytz khong co 'Europe/London': UTC+0 (GMT cung, khong DST)
    return utc_now.astimezone(_rpd_dt.timezone(
        _rpd_dt.timedelta(hours=0), name="GMT_FALLBACK"
    ))

def _rpd_reset_moment_london(ref: _rpd_dt.datetime) -> _rpd_dt.datetime:
    """
    Tra ve thoi diem {RPD_RESET_HOUR_LONDON}:00:00 gio London CUNG NGAY DUONG LICH
    voi `ref` (ref phai la datetime da o timezone London).

    [FIX DST] Dung _LONDON_TZ.localize() tu naive datetime roi normalize() thay vi
    chi .replace(hour=...) tren datetime da aware — vi pytz gan tzinfo la 1 offset
    CO DINH tai thoi diem astimezone(), .replace() don thuan se giu nguyen offset do
    du wall-clock moi co the roi vao mua DST khac (sai lech 1h quanh ngay chuyen gio).
    localize()+normalize() luon tinh lai offset chinh xac cho dung ngay/gio duoc yeu cau.
    """
    naive_reset = ref.replace(
        hour=RPD_RESET_HOUR_LONDON, minute=0, second=0, microsecond=0, tzinfo=None
    )
    if _LONDON_TZ:
        return _LONDON_TZ.normalize(_LONDON_TZ.localize(naive_reset))
    return naive_reset.replace(tzinfo=_rpd_dt.timezone(_rpd_dt.timedelta(hours=0), name="GMT_FALLBACK"))

def _rpd_today_str() -> str:
    """
    Tra ve 'ngay RPD' hien tai (YYYYMMDD), tinh theo moc reset
    {RPD_RESET_HOUR_LONDON}:00 gio London (tu dong DST GMT/BST qua pytz).
    Truoc moc reset trong ngay hien tai -> van thuoc 'ngay RPD' cua HOM QUA
    (chua reset). Tu moc reset tro di -> thuoc 'ngay RPD' HOM NAY.
    Khong phu thuoc timezone cua server (cloud=UTC, PC=UTC+7).
    """
    london_now  = _rpd_london_now()
    reset_today = _rpd_reset_moment_london(london_now)
    if london_now < reset_today:
        london_now = london_now - _rpd_dt.timedelta(days=1)
    return london_now.strftime("%Y%m%d")

def _rpd_next_reset_ts() -> float:
    """
    [FIX v5] Tinh Unix timestamp cua lan reset {RPD_RESET_HOUR_LONDON}:00 gio
    London KE TIEP (tuong lai).

    RPD reset theo gio mo phien London (mac dinh 08:00), tu dong DST qua pytz
    Europe/London (GMT mua dong / BST mua he). Ham nay luon tra ve mot moc
    TUONG LAI (> now) de RateLimiter.day_reset_at luon tien ve phia truoc va
    khong bi stuck.

    Logic:
      1. Lay moc reset hom nay (RPD_RESET_HOUR_LONDON:00:00 London), da xu ly
         dung DST qua localize()+normalize().
      2. Neu now_unix >= reset_today.timestamp(): reset ke tiep = moc reset
         cua NGAY MAI (tinh lai tu dau, khong cong gio don thuan, de tranh sai
         lech neu dung luc chuyen DST giua 2 ngay).
      3. Nguoc lai (edge case: chua den moc reset hom nay): tra ve reset_today.

    Duoc patch vao RateLimiter._next_reset_ts() sau khi dinh nghia xong.
    """
    london_now  = _rpd_london_now()
    now_unix    = time.time()
    reset_today = _rpd_reset_moment_london(london_now)
    if now_unix >= reset_today.timestamp():
        # Da qua moc reset hom nay -> tinh lai moc reset cho ngay hom sau
        reset_next = _rpd_reset_moment_london(london_now + _rpd_dt.timedelta(days=1))
        return reset_next.timestamp()
    # Edge case (clock drift / timezone glitch): chua den moc reset hom nay
    return reset_today.timestamp()

def _rpd_filename_base(date_str: str = None, tag: str = "") -> str:
    """
    [MODEL DU PHONG] Ten file RPD thuan (khong path) theo model:
      tag=""     (model chinh)   -> rpd_YYYYMMDD.json
      tag="lite" (model du phong)-> rpd_lite_YYYYMMDD.json
    """
    ds = date_str or _rpd_today_str()
    if tag:
        return f"rpd_{tag}_{ds}.json"
    return f"rpd_{ds}.json"

_RPD_FNAME_RE = re.compile(r"^rpd_(?:([a-zA-Z0-9]+(?:_[a-zA-Z0-9]+)*)_)?(\d{8})\.json$")

def _rpd_parse_filename(fname: str):
    """
    [MODEL DU PHONG] Parse ten file rpd_*.json -> (tag, date_str) hoac None neu khong khop.
    'rpd_20260701.json' -> ("", "20260701")
    'rpd_lite_20260701.json' -> ("lite", "20260701")
    """
    m = _RPD_FNAME_RE.match(fname)
    if not m:
        return None
    tag = m.group(1) or ""
    return tag, m.group(2)

def _rpd_file_path(date_str: str = None, tag: str = "") -> str:
    """Duong dan file RPD tren disk (local). Cloud (alwaysdata) dung /tmp/, PC dung thu muc hien tai."""
    base = _rpd_filename_base(date_str, tag)
    # [FIX] Truoc day check == "RENDER" cung, nen sau khi go bo Render (BOT_ENV
    # gio chi con PC/ALWAYSDATA) dieu kien nay khong bao gio dung nua — sua
    # lai thanh "!= PC" de tiep tuc dung /tmp/ tren alwaysdata nhu du dinh.
    if BOT_ENV != "PC":
        return "/tmp/" + base
    return base

def _rpd_gitlab_name(date_str: str = None, tag: str = "") -> str:
    """Ten file RPD trong GitLab repo (luon la filename thuan, khong co path prefix)."""
    return _rpd_filename_base(date_str, tag)

def _rpd_cleanup_old_files():
    """
    Xoa cac file rpd_*.json tren disk co ngay KHAC today (theo London).
    Goi khi khoi dong, sau khi _rpd_today_str() da san sang.
    Silent fail: loi xoa file khong pha vong lap chinh.
    """
    today = _rpd_today_str()
    # Cloud (alwaysdata): file o /tmp/; PC: file o thu muc hien tai
    # [FIX] Cung loi == "RENDER" nhu tren — sua thanh "!= PC"
    search_dirs = ["/tmp"] if BOT_ENV != "PC" else ["."]
    for d in search_dirs:
        try:
            for fname in os.listdir(d):
                # [MODEL DU PHONG] Parse ca "rpd_YYYYMMDD.json" va "rpd_lite_YYYYMMDD.json"
                parsed = _rpd_parse_filename(fname)
                if parsed is None:
                    continue
                _tag, ds = parsed
                if ds != today:
                    try:
                        os.remove(os.path.join(d, fname))
                        print(f"[RPD] Xoa file RPD cu: {fname}")
                    except Exception:
                        pass
        except Exception:
            pass


def _rpd_gitlab_cleanup_old_files():
    """
    Xoa cac file rpd_*.json tren GitLab co ngay KHAC today (theo London).
    Goi khi khoi dong (trong rpd_restore_from_file), sau _rpd_cleanup_old_files().

    Chien luoc:
      1. List tat ca file trong repo qua GitLab Trees API (recursive=False, chi root).
      2. Loc file ten dang rpd_YYYYMMDD.json co ngay != today.
      3. Xoa tung file qua DELETE /repository/files/:path (GitLab Files API).
         - Truoc moi DELETE: GET file de lay last_commit_id moi nhat.
         - Neu GitLab tra 400 ref conflict: re-fetch last_commit_id + retry (toi da 3 lan).
         - Backoff nhe giua cac lan retry: 1s, 2s.
         - Giong pattern retry trong _gitlab_upload_file().
      4. Chay trong background thread daemon=True (non-blocking khi startup).
      5. Silent fail: moi loi deu duoc log, khong bao gio raise ra ngoai.

    Ghi chu:
      - GitLab Trees API co the phan trang (max 100 items/trang), ham nay
        xu ly het cac trang de dam bao khong bo sot file cu.
      - Moi file cu xoa bang 1 DELETE request rieng (GitLab API yeu cau vay).
      - Khong can download noi dung file truoc khi xoa.
    """
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return   # Chua cau hinh GitLab — bo qua

    def _do_gitlab_cleanup():
        today = _rpd_today_str()
        proj_encoded = urllib.parse.quote(GITLAB_PROJECT_ID, safe='')
        headers      = {"PRIVATE-TOKEN": GITLAB_TOKEN, "Content-Type": "application/json"}
        list_url     = f"{GITLAB_API_BASE}/projects/{proj_encoded}/repository/tree"

        # ── Buoc 1: List tat ca file root cua repo (co phan trang) ──────────
        all_files = []
        page = 1
        while True:
            try:
                r = requests.get(
                    list_url,
                    params={"ref": GITLAB_BRANCH, "per_page": 100, "page": page},
                    headers=headers,
                    timeout=15,
                    verify=False,
                )
                if r.status_code != 200:
                    print(f"[RPD-GL-CLEAN] List tree that bai: status={r.status_code} — bo qua")
                    return
                items = r.json()
                if not items:
                    break   # Het trang
                all_files.extend(items)
                # Kiem tra header X-Next-Page de biet con trang tiep theo khong
                next_page = r.headers.get("X-Next-Page", "").strip()
                if not next_page:
                    break
                page += 1
            except Exception as e:
                print(f"[RPD-GL-CLEAN] Loi list tree trang {page}: {e}")
                return

        # ── Buoc 2: Loc file rpd_*.json (ca model chinh & du phong) co ngay != today ──
        old_files = []
        for item in all_files:
            fname = item.get("name", "")
            if item.get("type") != "blob":
                continue
            # [MODEL DU PHONG] Nhan dien ca "rpd_YYYYMMDD.json" va "rpd_lite_YYYYMMDD.json"
            parsed = _rpd_parse_filename(fname)
            if parsed is None:
                continue
            _tag, ds = parsed
            if ds != today:
                old_files.append(fname)

        if not old_files:
            print(f"[RPD-GL-CLEAN] Khong co file RPD cu tren GitLab (today={today})")
            return

        # ── Buoc 3: Xoa tung file cu (co retry + last_commit_id) ───────────
        for fname in old_files:
            encoded_path = urllib.parse.quote(fname, safe='')
            del_url = (
                f"{GITLAB_API_BASE}/projects/{proj_encoded}"
                f"/repository/files/{encoded_path}"
            )
            file_url = del_url   # cung endpoint, dung cho GET last_commit_id

            # Helper: lay last_commit_id moi nhat tu GitLab (tranh ref conflict)
            def _fetch_last_commit_id(url=file_url):
                try:
                    r_get = requests.get(
                        url,
                        params={"ref": GITLAB_BRANCH},
                        headers=headers,
                        timeout=10,
                        verify=False,
                    )
                    if r_get.status_code == 200:
                        return r_get.json().get("last_commit_id", "")
                except Exception:
                    pass
                return ""

            # Lay last_commit_id truoc lan xoa dau tien
            last_commit_id = _fetch_last_commit_id()

            deleted = False
            for attempt in range(3):   # Retry toi da 3 lan (giong _gitlab_upload_file)
                payload = {
                    "branch":         GITLAB_BRANCH,
                    "commit_message": (
                        f"[V88-Bot] Xoa file RPD cu: {fname} "
                        f"(today={today})"
                    ),
                }
                # Dinh kem last_commit_id neu lay duoc — GitLab dung de kiem tra race
                if last_commit_id:
                    payload["last_commit_id"] = last_commit_id

                try:
                    r = requests.delete(
                        del_url,
                        headers=headers,
                        json=payload,
                        timeout=15,
                        verify=False,
                    )
                    if r.status_code in (200, 204):
                        print(f"[RPD-GL-CLEAN] Da xoa GitLab: {fname}"
                              + (f" (attempt {attempt+1})" if attempt > 0 else ""))
                        deleted = True
                        break
                    elif r.status_code == 404:
                        print(f"[RPD-GL-CLEAN] File khong ton tai (da xoa truoc do?): {fname}")
                        deleted = True
                        break
                    elif r.status_code == 400 and 'reference' in r.text.lower() and attempt < 2:
                        # Ref conflict: re-fetch last_commit_id moi nhat roi thu lai
                        print(f"[RPD-GL-CLEAN] Ref conflict {fname} attempt {attempt+1} "
                              f"— re-fetch last_commit_id va thu lai...")
                        last_commit_id = _fetch_last_commit_id()
                        time.sleep(1.0 * (attempt + 1))   # Backoff nhe: 1s, 2s
                    else:
                        print(f"[RPD-GL-CLEAN] Xoa that bai {fname} attempt {attempt+1}: "
                              f"status={r.status_code} | {r.text[:120]}")
                        break   # Loi khac (khong phai ref conflict) — khong retry
                except Exception as e:
                    print(f"[RPD-GL-CLEAN] Loi xoa {fname} attempt {attempt+1}: {e}")
                    break

            if not deleted:
                print(f"[RPD-GL-CLEAN] FAIL sau {attempt+1} lan thu: {fname}")

    # Chay trong background thread — khong block startup
    try:
        t = _threading.Thread(target=_do_gitlab_cleanup, name="rpd-gl-cleanup", daemon=True)
        t.start()
    except Exception:
        # Fallback dong bo neu Thread() that bai (hiem)
        try:
            _do_gitlab_cleanup()
        except Exception:
            pass

# ── Core helpers: read / write local file ─────────────────────────────────

def _get_rpd_mgr(tag: str):
    """
    Helper: tra ve manager tuong ung voi tag (dung chung boi nhieu ham RPD).
      ""       -> key_manager          (Gemini chinh)
      "lite"   -> key_manager_fallback (Gemini du phong)
      "groq"   -> groq_key_manager
      "groq_fallback" -> groq_key_manager_fallback
      "tavily" -> tavily_key_manager
    Tra ve None neu manager chua duoc khoi tao (GROQ_ENABLED=False, v.v.).
    """
    if tag == "lite":
        return key_manager_fallback
    elif tag == "groq":
        return groq_key_manager
    elif tag == "groq_fallback":
        return groq_key_manager_fallback
    elif tag == "tavily":
        return tavily_key_manager
    else:
        return key_manager


def _rpd_apply_counts_to_mem(tag: str, counts: dict) -> list:
    """
    [CORE SYNC] Cap nhat in-memory limiter.day_count tu dict counts khi
    counts[k] > gia tri hien tai. Tra ve danh sach cac key da duoc update.

    An toan: assignment nguyen tu (GIL), khong can lock rieng.
    Dung sau khi merge GitLab → file de dam bao in-memory LUON >= GitLab,
    tranh vong lap oscillation:
      save_current (in-mem=30) → file=30
      upload_merge (file=60)   → file=60
      save_current (in-mem=30) → file=30  ← overwrite!  [BUG]
    Voi _rpd_apply_counts_to_mem: sau merge in-mem=60 → save_current ghi 60. ✓
    """
    mgr = _get_rpd_mgr(tag)
    if mgr is None:
        return []
    updated = []
    for k, v in counts.items():
        try:
            idx = int(k)
            if 0 <= idx < len(mgr.limiters):
                cur = mgr.limiters[idx].day_count
                if int(v) > cur:
                    mgr.limiters[idx].day_count = int(v)
                    updated.append(f"K{idx+1}:{cur}->{v}")
        except Exception:
            pass
    return updated


# Throttle cho periodic RPD pull (khac voi upload throttle)
_rpd_sync_last_ts:  float = 0.0
_RPD_SYNC_INTERVAL: float = 60.0   # pull toi da 1 lan/60s


def _rpd_sync_all_from_gitlab():
    """
    [PERIODIC RPD PULL] Pull TẤT CẢ RPD files tu GitLab va cap nhat in-memory.

    Giai quyet root cause cua "luc duoc luc khong":
      - Cloud IDLE (PC dang chay): cloud khong goi API → khong goi rpd_save_current
        → background upload khong chay → in-memory cloud KHONG BIET PC dung them bao nhieu.
      - PC main loop: cloud co the dung them trong khi PC dang chay → PC can biet.

    Logic: voi moi tag (main/lite/groq/tavily):
      1. Download file RPD hom nay tu GitLab
      2. Neu hop le (dung ngay, khong stale) → _rpd_apply_counts_to_mem()
         (chi tang, khong bao gio giam — an toan tuyet doi)
      3. Ghi merged xuong file local (de startup lan sau doc duoc)

    Throttle: toi da 1 lan / 60s (tranh spam GitLab API).
    """
    global _rpd_sync_last_ts
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return
    now = time.time()
    if now - _rpd_sync_last_ts < _RPD_SYNC_INTERVAL:
        return
    _rpd_sync_last_ts = now

    _all_tags = ["", "lite", "groq", "tavily"]  # groq_fallback dung chung file groq
    _synced = []
    for tag in _all_tags:
        mgr = _get_rpd_mgr(tag)
        if mgr is None:
            continue
        try:
            gname = _rpd_gitlab_name(tag=tag)
            raw   = _gitlab_download_file(gname)
            if not raw:
                continue
            gl_data = json.loads(raw.decode("utf-8"))
            if gl_data.get("date") != _rpd_today_str():
                continue
            if _rpd_is_stale_snapshot(gl_data):
                continue
            gl_counts = gl_data.get("keys", {})
            if not gl_counts:
                continue
            # Cap nhat in-memory (chi tang, khong giam)
            upd = _rpd_apply_counts_to_mem(tag, gl_counts)
            # Ghi merged xuong file local (in-mem da cap nhat → doc lai cho file khop)
            merged_counts = rpd_get_all_counts(tag)  # lay tu in-mem sau khi ap dung
            fpath = _rpd_file_path(tag=tag)
            if os.path.exists(fpath):
                try:
                    with open(fpath, encoding="utf-8") as _f:
                        local_data = json.load(_f)
                    local_data["keys"]    = merged_counts
                    local_data["updated"] = _rpd_dt.datetime.utcnow().isoformat()
                    tmp = fpath + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as _f:
                        json.dump(local_data, _f)
                    os.replace(tmp, fpath)
                except Exception:
                    pass
            tag_lbl = tag or "main"
            if upd:
                _synced.append(f"{tag_lbl}:[{', '.join(upd)}]")
        except Exception:
            pass
    if _synced:
        print(f"[RPD-SYNC] Pull GitLab → in-mem update: {' | '.join(_synced)}")


def rpd_get_all_counts(tag: str = "") -> dict:
    """
    [MODEL DU PHONG + GROQ] Lay dict {str_key_idx: day_count} hien tai tu manager
    tuong ung voi tag. Dung _get_rpd_mgr() de tra ve dung manager.
    """
    mgr = _get_rpd_mgr(tag)
    if mgr is None:
        return {}
    return {str(i): lim.day_count for i, lim in enumerate(mgr.limiters)}

def rpd_save_today(key_rpd_dict: dict, tag: str = ""):
    """
    Luu RPD counts xuong file local (atomic write: ghi .tmp roi os.replace).
    Thread-safe vi os.replace() la atomic tren ca Linux lan Windows.
    [MODEL DU PHONG] tag: "" = file model chinh, "lite" = file model du phong (file rieng biet).
    """
    fpath = _rpd_file_path(tag=tag)
    payload = {
        "date":      _rpd_today_str(),
        "model_tag": tag,
        "updated":   _rpd_dt.datetime.utcnow().isoformat(),
        "keys":      key_rpd_dict,
    }
    try:
        tmp = fpath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, fpath)
    except Exception as e:
        print(f"[RPD] Luu local loi ({tag or 'main'}): {e}")

def _rpd_most_recent_boundary_ts() -> float:
    """
    [FIX RESET-ON-RESTART - QUAN TRONG] Tra ve Unix timestamp cua moc reset
    08:00 London GAN NHAT DA TRIOU QUA (<= now).

    Dung de phat hien du lieu RPD "STALE" (duoc luu TRUOC moc reset nay) NGAY
    CA KHI file van mang dung "date" cua hom nay. Day la nguyen nhan goc cua
    bug "rpd_lite khong duoc reset": neu bot bi TAT/MO LAI (restart) VAO LUC
    da qua moc reset cua ngay hom do, RateLimiter.day_reset_at cua CA 20 key
    duoc tinh LAI TU DAU tai luc khoi tao (luon la moc TUONG LAI ke tiep, tuc
    la NGAY MAI) — khien reset_all_if_needed() (chay luc runtime, xem
    KeyRotationManager.acquire_next()) khong bao gio thay "da qua moc reset"
    NUA trong suot phan con lai cua ngay do, va cu the la GIU NGUYEN so lieu
    (co the da stale) duoc doc tu file luc restore, khong reset duoc.

    Fix: kiem tra staleness ngay tai buoc DOC FILE (rpd_load_today /
    _rpd_gitlab_pull) bang cach so sanh "updated" timestamp trong file voi moc
    nay — thay vi chi so sanh "date" (chuoi ngay, de bi dung nham la "hop le").
    """
    london_now  = _rpd_london_now()
    reset_today = _rpd_reset_moment_london(london_now)
    if time.time() >= reset_today.timestamp():
        return reset_today.timestamp()
    reset_yesterday = _rpd_reset_moment_london(london_now - _rpd_dt.timedelta(days=1))
    return reset_yesterday.timestamp()


def _rpd_is_stale_snapshot(data: dict) -> bool:
    """
    [FIX RESET-ON-RESTART] True neu "updated" timestamp trong file NAM TRUOC
    moc reset gan nhat da qua — nghia la du lieu nay duoc ghi TU TRUOC KHI
    ngay RPD hien tai thuc su bat dau (du "date" field co the da (sai) ghi la
    hom nay do bug lich su), nen KHONG duoc tin cay de restore, phai coi nhu
    khong co (buoc caller phai reset ve 0).
    """
    _updated_str = data.get("updated")
    if not _updated_str:
        return False  # khong co timestamp -> khong the xac dinh, cho qua (an toan)
    try:
        _updated_dt = _rpd_dt.datetime.fromisoformat(_updated_str)
        if _updated_dt.tzinfo is None:
            _updated_dt = _updated_dt.replace(tzinfo=timezone.utc)
        _updated_ts = _updated_dt.timestamp()
    except Exception:
        return False  # parse loi -> khong chan, de cac lop khac xu ly
    return _updated_ts < _rpd_most_recent_boundary_ts()


def rpd_load_today(tag: str = "") -> dict:
    """
    Doc RPD local file hom nay (theo London date).
    Tra ve dict {str_idx: count} neu OK, {} neu file khong ton tai / ngay lech / loi parse.
    [MODEL DU PHONG] tag: "" = file model chinh, "lite" = file model du phong.
    """
    fpath = _rpd_file_path(tag=tag)
    if not os.path.exists(fpath):
        return {}
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("date") != _rpd_today_str():
            # File ngay cu — bo qua, se bi cleanup sau
            return {}
        if _rpd_is_stale_snapshot(data):
            # [FIX RESET-ON-RESTART] "date" ghi la hom nay nhung "updated" lai
            # TRUOC moc reset gan nhat — du lieu nay thuc chat la STALE (tu
            # truoc khi ngay RPD hien tai bat dau), khong duoc tin. Coi nhu
            # khong co du lieu de caller (_rpd_restore_one) reset ve 0.
            print(f"[RPD] File local ({tag or 'main'}) STALE (updated truoc moc reset) — bo qua, se reset ve 0.")
            return {}
        return data.get("keys", {})
    except Exception as e:
        print(f"[RPD] Doc local loi ({tag or 'main'}): {e}")
        return {}

# ── GitLab sync (upload background, pull blocking khi startup) ────────────

_rpd_last_upload_ts: dict = {"": 0.0, "lite": 0.0}   # [MODEL DU PHONG] throttle rieng cho tung tag
_RPD_UPLOAD_INTERVAL = 10.0   # giay: throttle GitLab commit (10s du nhanh cho 2 instance)

def _rpd_gitlab_upload_bg(tag: str = ""):
    """
    Upload file RPD len GitLab (background thread, non-blocking).

    [READ-MERGE-WRITE v2 — THONG NHAT VOI DB SYNC]
    Thiet ke:
      1. Throttle rieng theo tag (main/lite/groq/tavily) — 10s min gap.
      2. Background thread daemon=True — khong block main loop.
      3. READ: download GitLab version hien tai.
      4. MERGE: MAX(gitlab_count, local_count) cho moi key.
      5. APPLY TO MEM: cap nhat in-memory limiter.day_count (neu GitLab cao hon).
         → Giai quyet oscillation bug: save_current ghi in-mem=30 → file=30,
           merge ghi file=60, nhung save_current tiep theo ghi lai in-mem=30 → file=30.
         → Voi step 5: in-mem duoc cap nhat len 60 → save_current ghi 60. ✓
      6. WRITE: ghi merged xuong file local (atomic).
      7. UPLOAD: day merged len GitLab.
    """
    global _rpd_last_upload_ts
    now = time.time()
    if now - _rpd_last_upload_ts.get(tag, 0.0) < _RPD_UPLOAD_INTERVAL:
        return  # throttle
    _rpd_last_upload_ts[tag] = now  # cap nhat TRUOC khi spawn (tranh race)

    def _do_upload():
        try:
            if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
                return
            fpath = _rpd_file_path(tag=tag)
            if not os.path.exists(fpath):
                return
            gname    = _rpd_gitlab_name(tag=tag)
            tag_lbl  = tag or "main"
            _merged_ok = False

            # ── READ-MERGE-WRITE ──────────────────────────────────────────
            try:
                gl_raw = _gitlab_download_file(gname)
                if gl_raw:
                    gl_data = json.loads(gl_raw.decode("utf-8"))
                    gl_ok   = (gl_data.get("date") == _rpd_today_str()
                               and not _rpd_is_stale_snapshot(gl_data))
                    if gl_ok:
                        gl_counts = gl_data.get("keys", {})
                        if gl_counts:
                            # Doc local
                            with open(fpath, encoding="utf-8") as _f:
                                local_data = json.load(_f)
                            local_counts = local_data.get("keys", {})
                            # MERGE: MAX(gitlab, local)
                            all_keys = set(gl_counts) | set(local_counts)
                            merged = {
                                k: max(int(gl_counts.get(k, 0)),
                                       int(local_counts.get(k, 0)))
                                for k in all_keys
                            }
                            # APPLY TO MEM: cap nhat in-memory neu GitLab co so cao hon
                            _upd = _rpd_apply_counts_to_mem(tag, merged)
                            if _upd:
                                print(f"[RPD] In-mem sync ({tag_lbl}) tu GitLab: "
                                      f"{', '.join(_upd)}")
                            # GHI merged xuong file (atomic)
                            local_data["keys"]    = merged
                            local_data["updated"] = _rpd_dt.datetime.utcnow().isoformat()
                            tmp = fpath + ".tmp"
                            with open(tmp, "w", encoding="utf-8") as _f:
                                json.dump(local_data, _f)
                            os.replace(tmp, fpath)
                            _merged_ok = True
            except Exception as _me:
                print(f"[RPD] Merge warning ({tag_lbl}): {_me} — fallback upload local")

            # ── UPLOAD ───────────────────────────────────────────────────
            ok = _gitlab_upload_file(fpath, gname)
            if ok:
                _n = "merge+" if _merged_ok else ""
                print(f"[RPD] GitLab {_n}upload OK: {gname}")
            else:
                print(f"[RPD] GitLab upload that bai: {gname}")

        except Exception as _ue:
            print(f"[RPD] Upload bg loi ({tag or 'main'}): {_ue}")

    try:
        t = _threading.Thread(
            target=_do_upload,
            name=f"rpd-gl-upload-{tag or 'main'}",
            daemon=True,
        )
        t.start()
    except Exception:
        try:
            _do_upload()
        except Exception:
            pass

def _rpd_gitlab_pull(tag: str = "") -> dict:
    """
    Pull RPD file hom nay tu GitLab (blocking — chi goi khi startup).
    Tra ve dict {str_idx: count} neu co du lieu hop le, {} neu khong co / loi.
    Ca PC lan cloud deu pull (lay count moi nhat tu instance kia).
    [MODEL DU PHONG] tag: "" = file model chinh, "lite" = file model du phong.
    [RETRY] Thu lai 3 lan (delay 5s) neu GitLab fail hoac tra stale —
    tranh truong hop cloud dang upload dung luc PC startup (intermittent).
    """
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return {}
    gname   = _rpd_gitlab_name(tag=tag)
    _tag_lbl = tag or 'main'
    print(f"[RPD] Pull tu GitLab: {gname} ...")
    for _attempt in range(3):          # thu toi da 3 lan
        if _attempt > 0:
            time.sleep(5)              # cho 5s roi thu lai
            print(f"[RPD] Pull retry {_attempt}/2 ({_tag_lbl}): {gname} ...")
        try:
            raw = _gitlab_download_file(gname)
        except Exception as e:
            print(f"[RPD] GitLab pull exception ({_tag_lbl}) attempt={_attempt}: {e}")
            continue                    # thu lan tiep
        if not raw:
            print(f"[RPD] GitLab chua co file {gname} — bat dau moi.")
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            if data.get("date") != _rpd_today_str():
                print(f"[RPD] GitLab file ngay {data.get('date')} != today {_rpd_today_str()} — bo qua.")
                return {}
            if _rpd_is_stale_snapshot(data):
                # [FIX RESET-ON-RESTART] Data tu truoc moc reset — kho co nhung
                # neu cloud chua upload du lieu moi thi thu lai sau 5s.
                _tag_lbl2 = _tag_lbl
                print(f"[RPD] GitLab file ({_tag_lbl2}) STALE (updated truoc moc reset) "
                      f"— {'thu lai sau 5s' if _attempt < 2 else 'bo qua, se reset ve 0.'}")
                if _attempt < 2:
                    continue           # thu lai hy vong cloud da upload moi
                return {}
            counts = data.get("keys", {})
            print(f"[RPD] GitLab pull OK ({_tag_lbl}): {counts}")
            return counts
        except Exception as e:
            print(f"[RPD] GitLab parse loi ({_tag_lbl}) attempt={_attempt}: {e}")
            continue
    # Het 3 lan retry
    print(f"[RPD] GitLab pull that bai sau 3 lan thu ({_tag_lbl}) — bat dau moi.")
    return {}

# ── Public API ─────────────────────────────────────────────────────────────

def rpd_save_current(tag: str = ""):
    """
    Snapshot RPD counts hien tai sau moi Gemini API call thanh cong:
      1. Luu local ngay (atomic, ~us).
      2. Kick background upload GitLab (non-blocking, throttle 30s).
    Khong bao gio raise exception.
    [MODEL DU PHONG] tag: "" = model chinh, "lite" = model du phong — file RIENG BIET.
    """
    try:
        counts = rpd_get_all_counts(tag)
        rpd_save_today(counts, tag)
        _rpd_gitlab_upload_bg(tag)
    except Exception as e:
        print(f"[RPD] rpd_save_current loi ({tag or 'main'}): {e}")

_RPD_DAY_MARKER_FILE = "rpd_last_reset_day.txt"


def _rpd_read_day_marker() -> str:
    """
    [THIET KE MOI - MARKER DOC LAP] Doc ngay RPD (YYYYMMDD) da duoc xac nhan
    "reset moi hoan toan" GAN NHAT, tu 1 file MARKER RIENG BIET — hoan toan
    tach biet voi cac file dem count (rpd_*.json). Day la nguon su that DUY
    NHAT de biet "hom nay da tung duoc reset dung chua", KHONG phu thuoc vao
    viec doc/doan "updated" timestamp hay "date" field ben trong chinh file
    dem (von co the mang du lieu tu bug lich su, hoac du lieu that nhung
    "trong giong" stale dan den nham lan).

    Neu file marker khong ton tai hoac loi doc -> tra ve "" (rong), bat buoc
    caller phai coi day la "ngay dau tien", kich hoat force-fresh cho toan bo
    4 manager mot cach an toan (thà force du 1 lan khong can thiet, con hon
    bo sot 1 lan can thiet).
    """
    try:
        if os.path.exists(_RPD_DAY_MARKER_FILE):
            with open(_RPD_DAY_MARKER_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception:
        pass
    return ""


def _rpd_write_day_marker(day_str: str):
    """Ghi ngay RPD vua duoc xac nhan reset xong vao file marker (local + GitLab)."""
    try:
        with open(_RPD_DAY_MARKER_FILE, "w", encoding="utf-8") as f:
            f.write(day_str)
    except Exception as e:
        print(f"[RPD] Loi ghi day-marker local: {e}")
    try:
        if GITLAB_TOKEN and GITLAB_PROJECT_ID and os.path.exists(_RPD_DAY_MARKER_FILE):
            _gitlab_upload_file(_RPD_DAY_MARKER_FILE, _RPD_DAY_MARKER_FILE)
    except Exception as e:
        print(f"[RPD] Loi upload day-marker len GitLab: {e}")


def _rpd_pull_day_marker_from_gitlab() -> str:
    """
    Pull file marker tu GitLab (de dong bo giua PC va cloud — ai reset truoc
    thi ben kia cung biet, tranh 2 instance reset lech ngay nhau).
    """
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return ""
    try:
        url = (
            f"{GITLAB_API_BASE}/projects/{urllib.parse.quote(GITLAB_PROJECT_ID, safe='')}/"
            f"repository/files/{urllib.parse.quote(_RPD_DAY_MARKER_FILE, safe='')}/raw"
        )
        r = requests.get(url, params={"ref": GITLAB_BRANCH},
                          headers={"PRIVATE-TOKEN": GITLAB_TOKEN}, timeout=15, verify=False)
        if r.status_code == 200:
            return r.text.strip()
    except Exception:
        pass
    return ""


def _rpd_ensure_new_day_reset():
    """
    [THIET KE MOI - CHINH] Goi 1 LAN DUY NHAT o dau rpd_restore_from_file(),
    TRUOC khi lam bat ky viec merge/restore nao. Day la vong bao ve DAU TIEN
    va QUAN TRONG NHAT, thay the hoan toan cho viec doan-stale-qua-timestamp
    (van giu lai o rpd_load_today()/_rpd_gitlab_pull() nhu 1 lop phong thu
    phu, nhung KHONG con la co che chinh nua).

    Logic: so sanh ngay RPD hom nay (_rpd_today_str()) voi ngay da luu trong
    marker (local UU tien, GitLab de doi chieu 2 instance). Neu KHAC nhau
    (hoac marker chua tung ton tai) -> day CHAC CHAN la lan dau tien trong
    ngay RPD hien tai -> XOA CU/TAO MOI TOAN BO 4 MANAGER (chinh, du phong,
    groq, tavily) NGAY LAP TUC, KHONG merge/ke thua bat ky so lieu nao du cu
    hay moi — roi ghi lai marker = hom nay.

    Neu TRUNG khop -> KHONG lam gi ca, de rpd_restore_from_file() tiep tuc
    quy trinh merge/restore binh thuong nhu cu (an toan, vi da xac nhan hom
    nay khong phai lan dau).
    """
    today = _rpd_today_str()
    local_marker  = _rpd_read_day_marker()
    gitlab_marker = _rpd_pull_day_marker_from_gitlab()
    # Neu BAT KY nguon nao (local hoac GitLab) da xac nhan "hom nay" -> coi la
    # da reset roi, KHONG force lai (tranh 2 instance dam vao nhau lam mat du
    # lieu that trong ngay cua nhau).
    if local_marker == today or gitlab_marker == today:
        if local_marker != today:
            # Local chua co, nhung GitLab da co (vd cloud reset truoc, PC moi
            # mo sau) -> dong bo local theo, KHONG can force lai.
            try:
                with open(_RPD_DAY_MARKER_FILE, "w", encoding="utf-8") as f:
                    f.write(today)
            except Exception:
                pass
        return

    print(f"[RPD] === NGAY RPD MOI ({today}) — chua tung reset trong ngay nay "
          f"(marker cu: local={local_marker!r} gitlab={gitlab_marker!r}). "
          f"XOA CU/TAO MOI toan bo 4 file RPD (chinh/du phong/groq/tavily). ===")

    _rpd_force_fresh_day(key_manager, "")
    _rpd_force_fresh_day(key_manager_fallback, "lite")
    if GROQ_ENABLED and groq_key_manager is not None:
        _rpd_force_fresh_day(groq_key_manager, "groq")
    # Tavily: doc lap voi GROQ_ENABLED — cloud dung Tavily cho Gemini grounding
    # nen phai sync RPD du co hay khong co Groq.
    if tavily_key_manager is not None:
        _rpd_force_fresh_day(tavily_key_manager, "tavily")

    _rpd_write_day_marker(today)


def _rpd_force_fresh_day(manager, tag: str = ""):
    """
    [THIET KE MOI - XOA CU, TAO MOI] Thay vi co gang PHAT HIEN roi VA lai du
    lieu stale tai cho (merge + staleness-check rieng le, de sinh loi nhu da
    gap phai — vd rpd_lite khong duoc reset dung du da vas 2-3 lop truoc do),
    chuyen han sang huong don gian va chac chan hon theo dung y nguoi dung de
    xuat: MOI KHI phat hien day la LAN DAU trong ngay RPD hien tai ma KHONG co
    nguon nao (local/GitLab) mang du lieu hop le cho hom nay (da qua loc
    date + "updated" timestamp o rpd_load_today()/_rpd_gitlab_pull()), thi:

      1. Reset TOAN BO limiter trong manager ve 0 (trong memory).
      2. GHI DE ngay 1 file MOI hoan toan cho hom nay (local + GitLab), TOAN
         BO key = 0 — KHONG merge/ke thua bat ky so lieu cu nao du la gi.

    File CU (ngay khac) da duoc _rpd_cleanup_old_files()/_rpd_gitlab_cleanup_
    old_files() xoa tu truoc (goi rieng, khong lien quan ham nay). Ham nay chi
    xu ly truong hop file "hom nay" bi thieu HOAC bi coi la khong dang tin cay.

    Ket qua: du bot bi tat/mo lai bao nhieu lan trong ngay, tai BAT KY thoi
    diem nao, luon co dung 1 nguon su that cho "hom nay" — khong con phu
    thuoc vao viec ca 20 key co duoc "cham toi" dong deu hay khong.
    """
    for lim in manager.limiters:
        lim.day_count    = 0
        lim.day_reset_at = RateLimiter._next_reset_ts()
    fresh = {str(i): 0 for i in range(len(manager.limiters))}
    rpd_save_today(fresh, tag)
    try:
        if GITLAB_TOKEN and GITLAB_PROJECT_ID:
            fpath = _rpd_file_path(tag=tag)
            gname = _rpd_gitlab_name(tag=tag)
            if os.path.exists(fpath):
                ok = _gitlab_upload_file(fpath, gname)
                if ok:
                    global _rpd_last_upload_ts
                    _rpd_last_upload_ts[tag] = time.time()
    except Exception as e:
        label = tag or "main"
        print(f"[RPD] ({label}) Loi upload file moi len GitLab: {e}")
    label = tag or "main"
    print(f"[RPD] ({label}) NGAY MOI (hoac khong co du lieu dang tin cay) — "
          f"da TAO MOI file rong (0/{len(manager.limiters)} key), khong merge du lieu cu.")


def _rpd_restore_one(manager, tag: str = ""):
    """
    Khoi phuc RPD counts cho 1 manager tu GitLab + local file (goi khi startup).
    Merge MAX(gitlab, local) → ap vao memory → luu file → upload GitLab.
    Neu ca 2 nguon deu rong/stale → force-fresh (xoa cu, tao moi sach).
    """
    label = tag or "main"

    gl_counts    = _rpd_gitlab_pull(tag)
    local_counts = rpd_load_today(tag)

    if not gl_counts and not local_counts:
        _rpd_force_fresh_day(manager, tag)
        return

    # MERGE: MAX moi key de khong mat call count nao tu instance nao
    all_keys = set(gl_counts) | set(local_counts)
    merged   = {
        k: max(int(gl_counts.get(k, 0)), int(local_counts.get(k, 0)))
        for k in all_keys
    }

    # APPLY TO MEM: dung helper chung (dam bao nhat quan voi runtime merge)
    _rpd_apply_counts_to_mem(tag, merged)
    restored = sum(1 for k in merged if k.isdigit() and int(k) < len(manager.limiters))
    print(f"[RPD] ({label}) Restore OK: {restored}/{len(manager.limiters)} keys | counts={merged}")

    # Luu local + upload blocking khi startup (dam bao dong bo truoc khi goi API)
    rpd_save_today(merged, tag)
    try:
        if GITLAB_TOKEN and GITLAB_PROJECT_ID:
            fpath = _rpd_file_path(tag=tag)
            gname = _rpd_gitlab_name(tag=tag)
            if os.path.exists(fpath):
                ok = _gitlab_upload_file(fpath, gname)
                if ok:
                    print(f"[RPD] ({label}) Startup upload GitLab OK: {gname}")
                global _rpd_last_upload_ts
                _rpd_last_upload_ts[tag] = time.time()
    except Exception as e:
        print(f"[RPD] ({label}) Startup upload GitLab loi: {e}")

def rpd_restore_from_file():
    """
    Khoi phuc RPD counts khi bot khoi dong — cho CA model chinh va model du phong.

    Thu tu:
      1. Xoa file local cu (ngay cu theo gio London) de don dep — ap dung chung
         cho ca 2 pattern file (rpd_YYYYMMDD.json va rpd_lite_YYYYMMDD.json).
      2. Voi TUNG model (chinh + du phong), thuc hien doc lap:
         a. Pull GitLab (lay count moi nhat tu instance kia: PC <-> cloud).
         b. Doc file local (count tu phien truoc tren may nay neu co).
         c. Merge: lay MAX(gitlab[k], local[k]) cho moi key.
         d. Ap merged vao <manager>.limiters[].day_count.
         e. Luu local + upload GitLab ngay (de ca 2 instance co cung gia tri).

    Neu khong co du lieu gi: count=0 tat ca key (binh thuong khi ngay dau dung bot).
    """
    _rpd_cleanup_old_files()
    _rpd_gitlab_cleanup_old_files()   # Xoa file RPD cu tren GitLab (background, ca 2 model)

    london_str = _rpd_london_now().strftime("%Y-%m-%d %H:%M:%S %Z")
    tz_name    = _rpd_london_now().tzname()
    print(f"[RPD] Khoi dong | Ngay RPD (London): {_rpd_today_str()} | Gio hien tai: {london_str}")
    print(f"[RPD] RPD reset luc {RPD_RESET_HOUR_LONDON:02d}:00 {tz_name} (co DST tu dong GMT/BST)")

    # [THIET KE MOI - QUAN TRONG NHAT] Kiem tra marker doc lap TRUOC KHI lam
    # bat ky merge/restore nao — day la co che CHINH de dam bao dung 100% moi
    # ngay RPD deu bat dau tu 0 that su, khong phu thuoc vao "trong noi dung
    # file dem co ve stale hay khong" (cach cu de bi du lieu da bi loi tu
    # truoc danh lua, vi no van co "updated" timestamp hop le sau moc reset
    # nhung gia tri ben trong van sai). Xem _rpd_ensure_new_day_reset().
    _rpd_ensure_new_day_reset()

    # [MODEL DU PHONG] Restore rieng biet cho model chinh va model du phong
    _rpd_restore_one(key_manager, "")
    _rpd_restore_one(key_manager_fallback, "lite")

    # [GROQ] Restore rieng cho groq_key_manager — chi khi GROQ_ENABLED=True.
    if GROQ_ENABLED and groq_key_manager is not None:
        _rpd_restore_one(groq_key_manager, "groq")
        _rpd_restore_one(groq_key_manager_fallback, "groq_fallback")
    # [TAVILY] Restore doc lap voi GROQ_ENABLED — cloud su dung Tavily cho Gemini
    # grounding du khong co Groq. Phai sync de tranh over-use quota khi ca 2
    # instance (PC + cloud) chay dong thoi.
    if tavily_key_manager is not None:
        _rpd_restore_one(tavily_key_manager, "tavily")

# ── Patch RateLimiter._next_reset_ts dung London TZ chinh xac ────────────
# Thuc hien SAU khi _rpd_next_reset_ts() da duoc dinh nghia.
# Patch nay ghi de method goc (hardcode UTC+8) bang phien ban co DST dung
# (Europe/London, tu dong GMT/BST) theo gio mo phien London.
RateLimiter._next_reset_ts = staticmethod(_rpd_next_reset_ts)

# [FIX ORDER-OF-INIT] Khoi tao key_manager O DAY (sau patch) de 24 RateLimiter
# tinh day_reset_at bang ham London/DST chinh xac ngay tu dau, khong bi sai
# lech 1 tieng vao mua he (BST) o lan reset dau tien.
key_manager  = KeyRotationManager(GEMINI_API_KEYS, RPM_LIMIT, RPD_LIMIT)

# [MODEL DU PHONG] key_manager_fallback: dung CHUNG bo GEMINI_API_KEYS voi key_manager
# (cung so luong key, cung thu tu) nhung RateLimiter RIENG BIET (rpd_tag="lite") ->
# RPD/RPM cua model du phong (GEMINI_MODEL_FALLBACK) hoan toan doc lap voi model chinh.
# Khoi tao ngay sau key_manager, cung 1 cho, cung ly do order-of-init (patch DST truoc).
key_manager_fallback = KeyRotationManager(GEMINI_API_KEYS, RPM_LIMIT_FALLBACK, RPD_LIMIT_FALLBACK, rpd_tag="lite")

# --- [GROQ MODEL] groq_key_manager / [TAVILY SEARCH] tavily_key_manager ---
# Cung 1 class KeyRotationManager, dung rpd_tag rieng ("groq"/"tavily") de file
# quota RPD tach biet hoan toan voi Gemini (khong dung chung file rpd_YYYYMMDD.json).
#
# [NANG CAP] Tavily gio la tool GOM DATA chinh cho CA Groq LAN Gemini (buoc 1 —
# tim + gom tieu de/noi dung tin THAY the cho Google Search Grounding cua Gemini
# da bi TAT — xem _gather_news_data_for_gemini()). Vi vay tavily_key_manager
# duoc khoi tao DOC LAP, chi can co TAVILY_API_KEYS, KHONG con phu thuoc
# GROQ_ENABLED nhu truoc (truoc day Tavily chi phuc vu Groq).
# groq_key_manager van chi khoi tao khi GROQ_ENABLED=True (co du GROQ_KEY_* +
# TAVILY_KEY_*) — neu khong de None, moi noi goi phai check None truoc khi dung.
tavily_key_manager = (
    KeyRotationManager(TAVILY_API_KEYS, TAVILY_RPM_LIMIT, TAVILY_RPD_LIMIT, rpd_tag="tavily")
    if TAVILY_API_KEYS else None
)
if GROQ_ENABLED:
    groq_key_manager = KeyRotationManager(GROQ_API_KEYS, GROQ_RPM_LIMIT, GROQ_RPD_LIMIT,
                                           rpd_tag="groq", min_delay=GROQ_MIN_DELAY)
    # [GROQ FALLBACK] Cung 8 key, cung class, nhung rpd_tag rieng -> RPD doc lap
    # (Groq tinh RPD rieng theo tung model, nen 1000 req/day cua gpt-oss khong
    # anh huong den 1000 req/day cua GROQ_FALLBACK_MODEL tren cung key).
    groq_key_manager_fallback = KeyRotationManager(GROQ_API_KEYS, GROQ_FALLBACK_RPM_LIMIT,
                                                    GROQ_FALLBACK_RPD_LIMIT,
                                                    rpd_tag="groq_fallback",
                                                    min_delay=GROQ_FALLBACK_MIN_DELAY)
    print(f"[CONFIG] Groq model DA BAT: {GROQ_MODEL} (primary) | {GROQ_FALLBACK_MODEL} (fallback) | {len(GROQ_API_KEYS)} Groq key")
else:
    groq_key_manager = None
    groq_key_manager_fallback = None

if tavily_key_manager is not None:
    print(f"[CONFIG] Tavily search DA BAT (gom du lieu cho Gemini sandbox"
          f"{' + Groq' if GROQ_ENABLED else ''}): {len(TAVILY_API_KEYS)} Tavily key")
else:
    print("[CONFIG] CANH BAO: KHONG co TAVILY_KEY_* -> Gemini se chi cham diem "
          "title_only (khong gom duoc du lieu tin tuc qua Tavily).")


def _combined_slots_available() -> int:
    """
    [FIX FALLBACK] Slots kha dung de xu ly batch, tinh CA model du phong.

    Truoc day vong lap batch (xem "PROCESSING pending" trong main()) chi goi
    key_manager.total_slots_available() — khi model chinh het RPD TOAN BO
    (vd dung het 24 key luc 20/20rpd), ham nay tra ve 0 va batch bi dung
    han ("[RATE] Batch tam dung: tat ca key het slot RPM") — bot dung xu ly
    tin CA KHI model du phong (flash-lite) van con nguyen quota. Logic nhay
    model ben trong call_gemini_priority() vi vay khong bao gio co co hoi
    chay, vi vong lap ngoai da break truoc khi kip goi ham do.

    Ham nay tra ve:
      - slots cua model chinh, neu model chinh CHUA het RPD toan bo (con it
        nhat 1 key con quota ngay hom nay — du dang bi cooldown RPM tam thoi)
      - slots cua model du phong, neu model chinh DA het RPD toan bo (dung
        dung dieu kien all_rpd_exhausted() ma call_gemini_priority() dung
        de quyet dinh nhay model, dam bao 2 noi luon dong bo)
    """
    if key_manager.all_rpd_exhausted():
        return key_manager_fallback.total_slots_available()
    return key_manager.total_slots_available()


# [FIX] rpd_restore_from_file() duoc defer sang main() sau khi tat ca function
# da duoc dinh nghia — tranh NameError: '_gitlab_download_file' chua ton tai.



def is_near_m5_close():
    if TEST_MODE:
        return False
    now             = datetime.now()
    seconds_in_m5   = (now.minute % 5) * 60 + now.second
    if seconds_in_m5 >= (300 - LOCK_SECONDS): return True
    if seconds_in_m5 <= 60:                   return True
    return False


# ============================================================
# [M5 TIME BUDGET CHECKER]
# Uoc tinh thoi gian con lai trong cua so OPENING truoc khi
# PRE-CLOSE LOCK kich hoat, roi quyet dinh:
#   - Co du thoi gian fetch full article khong?
#   - Co du thoi gian goi Gemini khong?
# Tranh khoi dong tac vu nang roi bi lock giua chung -> lang phi.
#
# Hang so thuc do (worst-case, giay):
#   FETCH_TIMEOUT=15 x MAX_RETRY_FETCH=2 = 30s requests
#   UC driver page_load=20 + WebDriverWait=8 + retry=2+sleep=2 = ~52s
#   => BUDGET_FETCH_FULL  = 65s  (requests + UC + buffer)
#   => BUDGET_FETCH_LIGHT = 20s  (chi requests, khong UC)
#   Gemini timeout=30 x MAX_RETRIES=4 + 429 wait toi da = ~150s worst
#   => BUDGET_GEMINI = 60s  (1 attempt OK thuong mat 5-15s, buffer them)
#
# Tra ve dict:
#   'seconds_left'   : giay con lai den lock (int)
#   'can_fetch_full' : bool — du time cho UC driver + retry
#   'can_fetch_light': bool — du time cho requests thuan tuy
#   'can_gemini'     : bool — du time goi Gemini 1 lan
#   'label'          : chuoi mo ta ngan de log
# ============================================================

# Nguong thoi gian (giay) — do tu log thuc te
# Thuc do: Gemini grounding thuong mat 13-35s/tin (xem [elapsed=Xs] trong log)
# MIN_DELAY_BETWEEN_CALLS=10s giua cac call
# LOCK_SECONDS=60s buffer cuoi nen (tang len vi thinking mode)
# => BUDGET_GEMINI = 100s: thinking call mat 45-80s thuc te + 20s buffer
# NOTE: Co che ngoai le (GATE 1/2 + AI_WORK_TIMEOUT) bao ve neu AI that su bi tre.
# Khong can budget qua lon vi bot da cho phep AI hoan thanh khi lock kich hoat.
BUDGET_FETCH_FULL  = 65    # fetch UC driver + retry + buffer
BUDGET_FETCH_LIGHT = 20    # fetch requests thuan tuy
BUDGET_GEMINI      = 100   # [V7 THINKING] tang tu 45s: thinking call thuc te 45-80s + 20s buffer

def m5_time_budget(_silent: bool = False) -> dict:
    """
    Tinh thoi gian con lai trong cua so OPENING va quyet dinh
    tac vu nao con kha thi truoc khi M5 lock kich hoat.

    TEST_MODE=True: luon tra ve du thoi gian (lock disabled).
    _silent=True  : bo qua print log (tranh log thừa khi truyen budget xuống retry loop).
    """
    if TEST_MODE:
        return {
            'seconds_left':    9999,
            'can_fetch_full':  True,
            'can_fetch_light': True,
            'can_gemini':      True,
            'label':           'TEST_MODE — no lock',
        }

    now           = datetime.now()
    sec_in_m5     = (now.minute % 5) * 60 + now.second

    # Dang trong POST-OPEN WAIT (0-60s) -> tinh tu luc cua so mo
    if sec_in_m5 <= 60:
        seconds_left = (300 - LOCK_SECONDS) - 60   # = 210s khi vua mo
    # Dang trong OPENING (60 - 270s)
    elif sec_in_m5 < (300 - LOCK_SECONDS):
        seconds_left = (300 - LOCK_SECONDS) - sec_in_m5
    # Da trong PRE-CLOSE LOCK
    else:
        seconds_left = 0

    budget = {
        'seconds_left':    seconds_left,
        'can_fetch_full':  seconds_left >= BUDGET_FETCH_FULL,
        'can_fetch_light': seconds_left >= BUDGET_FETCH_LIGHT,
        'can_gemini':      seconds_left >= BUDGET_GEMINI,
        'label':           f"{seconds_left}s left",
    }

    if not _silent:
        print(
            f"[BUDGET] {budget['label']} | "
            f"fetch_full={'OK' if budget['can_fetch_full'] else 'SKIP'} "
            f"fetch_light={'OK' if budget['can_fetch_light'] else 'SKIP'} "
            f"gemini={'OK' if budget['can_gemini'] else 'SKIP'}"
        )
    return budget


def remove_accents(text):
    import unicodedata
    return "".join(c for c in unicodedata.normalize('NFD', text) if unicodedata.category(c) != 'Mn')



def is_near_m5_close():
    if TEST_MODE:
        return False
    now             = datetime.now()
    seconds_in_m5   = (now.minute % 5) * 60 + now.second
    if seconds_in_m5 >= (300 - LOCK_SECONDS): return True
    if seconds_in_m5 <= 60:                   return True
    return False


# ============================================================
# [M5 TIME BUDGET CHECKER]
# Uoc tinh thoi gian con lai trong cua so OPENING truoc khi
# PRE-CLOSE LOCK kich hoat, roi quyet dinh:
#   - Co du thoi gian fetch full article khong?
#   - Co du thoi gian goi Gemini khong?
# Tranh khoi dong tac vu nang roi bi lock giua chung -> lang phi.
#
# Hang so thuc do (worst-case, giay):
#   FETCH_TIMEOUT=15 x MAX_RETRY_FETCH=2 = 30s requests
#   UC driver page_load=20 + WebDriverWait=8 + retry=2+sleep=2 = ~52s
#   => BUDGET_FETCH_FULL  = 65s  (requests + UC + buffer)
#   => BUDGET_FETCH_LIGHT = 20s  (chi requests, khong UC)
#   Gemini timeout=30 x MAX_RETRIES=4 + 429 wait toi da = ~150s worst
#   => BUDGET_GEMINI = 60s  (1 attempt OK thuong mat 5-15s, buffer them)
#
# Tra ve dict:
#   'seconds_left'   : giay con lai den lock (int)
#   'can_fetch_full' : bool — du time cho UC driver + retry
#   'can_fetch_light': bool — du time cho requests thuan tuy
#   'can_gemini'     : bool — du time goi Gemini 1 lan
#   'label'          : chuoi mo ta ngan de log
# ============================================================

# Nguong thoi gian (giay) — do tu log thuc te
# Thuc do: Gemini grounding thuong mat 13-35s/tin (xem [elapsed=Xs] trong log)
# MIN_DELAY_BETWEEN_CALLS=10s giua cac call
# LOCK_SECONDS=60s buffer cuoi nen (tang len vi thinking mode)
# => BUDGET_GEMINI = 100s: thinking call mat 45-80s thuc te + 20s buffer
# NOTE: Co che ngoai le (GATE 1/2 + AI_WORK_TIMEOUT) bao ve neu AI that su bi tre.
# Khong can budget qua lon vi bot da cho phep AI hoan thanh khi lock kich hoat.
BUDGET_FETCH_FULL  = 65    # fetch UC driver + retry + buffer
BUDGET_FETCH_LIGHT = 20    # fetch requests thuan tuy
BUDGET_GEMINI      = 100   # [V7 THINKING] tang tu 45s: thinking call thuc te 45-80s + 20s buffer

def m5_time_budget(_silent: bool = False) -> dict:
    """
    Tinh thoi gian con lai trong cua so OPENING va quyet dinh
    tac vu nao con kha thi truoc khi M5 lock kich hoat.

    TEST_MODE=True: luon tra ve du thoi gian (lock disabled).
    _silent=True  : bo qua print log (tranh log thừa khi truyen budget xuống retry loop).
    """
    if TEST_MODE:
        return {
            'seconds_left':    9999,
            'can_fetch_full':  True,
            'can_fetch_light': True,
            'can_gemini':      True,
            'label':           'TEST_MODE — no lock',
        }

    now           = datetime.now()
    sec_in_m5     = (now.minute % 5) * 60 + now.second

    # Dang trong POST-OPEN WAIT (0-60s) -> tinh tu luc cua so mo
    if sec_in_m5 <= 60:
        seconds_left = (300 - LOCK_SECONDS) - 60   # = 210s khi vua mo
    # Dang trong OPENING (60 - 270s)
    elif sec_in_m5 < (300 - LOCK_SECONDS):
        seconds_left = (300 - LOCK_SECONDS) - sec_in_m5
    # Da trong PRE-CLOSE LOCK
    else:
        seconds_left = 0

    budget = {
        'seconds_left':    seconds_left,
        'can_fetch_full':  seconds_left >= BUDGET_FETCH_FULL,
        'can_fetch_light': seconds_left >= BUDGET_FETCH_LIGHT,
        'can_gemini':      seconds_left >= BUDGET_GEMINI,
        'label':           f"{seconds_left}s left",
    }

    if not _silent:
        print(
            f"[BUDGET] {budget['label']} | "
            f"fetch_full={'OK' if budget['can_fetch_full'] else 'SKIP'} "
            f"fetch_light={'OK' if budget['can_fetch_light'] else 'SKIP'} "
            f"gemini={'OK' if budget['can_gemini'] else 'SKIP'}"
        )
    return budget


def remove_accents(text):
    import unicodedata
    return "".join(c for c in unicodedata.normalize('NFD', text) if unicodedata.category(c) != 'Mn')


def extract_json(raw: str) -> str | None:
    """
    Trich xuat JSON tu response cua Gemini:
    - Co markdown fence ```json ... ```
    - Dung single quote thay double quote
    - Response bi cat ngay giua (truncated)
    BUG FIX: chi replace single-quote khi parse loi, va chi thay the
             quote o vi tri key/value JSON (tranh lam hong apostrophe trong text tieng Anh).
    """
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    text = fence_match.group(1).strip() if fence_match else raw.strip()

    if not fence_match:
        brace_match = re.search(r"(\{[\s\S]*\})", text)
        text = brace_match.group(1).strip() if brace_match else text

    # Patch cac truong hop JSON bi cat (thieu dong ngoac dong)
    if text.count("{") > text.count("}"):
        text = text + "}"

    # Thu parse thang truoc
    try:
        json.loads(text)
        return text
    except json.JSONDecodeError:
        pass

    # BUG FIX: chi replace single quote o vi tri JSON delimiter (khong phai apostrophe trong gia tri)
    # Pattern: thay the ' bao quanh key hoac value cua JSON object
    fixed = re.sub(r"'([^']*)'(\s*:)", r'"\1"\2', text)   # key: 'foo': -> "foo":
    fixed = re.sub(r":\s*'([^']*)'", r': "\1"', fixed)     # value: 'bar' -> "bar"
    try:
        json.loads(fixed)
        return fixed
    except json.JSONDecodeError:
        return None


# --- [NGUONG TIN NANG DO] ---
HEAVY_IMPACT_BUY_THRESHOLD  = 8.5
HEAVY_IMPACT_SELL_THRESHOLD = 2.0
HEAVY_IMPACT_DECAY_MINUTES  = 90

# --- [TREND MOMENTUM] ---
MOMENTUM_WINDOW_MINUTES = 30
MOMENTUM_MIN_SAMPLES    = 2

# --- [CONTRADICTION DETECTOR] ---
CONFLICT_WINDOW_MINUTES = 60
CONFLICT_BUY_THRESHOLD  = 7.5
CONFLICT_SELL_THRESHOLD = 3.0

# --- [KEYWORD AMPLIFIER] ---
KEYWORD_AMPLIFIERS = [
    ("emergency",    +1.5, "unexpected emergency event"),
    ("surprise",     +1.2, "market surprise / shock"),
    ("unexpected",   +1.0, "unexpected data deviation"),
    ("shock",        +1.2, "market shock event"),
    ("panic",        +1.5, "panic / safe-haven surge"),
    ("crisis",       +1.3, "crisis = safe-haven bullish"),
    ("war",          +1.5, "geopolitical war = gold surge"),
    ("invasion",     +1.5, "military action = gold surge"),
    ("revised",      +0.5, "data revision = re-pricing"),
    ("beats",        +0.7, "data beats = strong catalyst"),
    ("misses",       +0.7, "data miss = strong catalyst"),
    ("surges",       +0.8, "sharp directional move"),
    ("plunges",      +0.8, "sharp directional move"),
    ("crashes",      +0.9, "crash = strong signal"),
    ("unchanged",    -0.5, "no change = no catalyst"),
    ("as expected",  -0.6, "priced in = no surprise"),
    ("in line with", -0.5, "consensus met = neutral"),
    ("steady",       -0.3, "stability = low volatility"),
    ("holds",        -0.2, "no change in direction"),
]


# --- [NOISE TITLE FILTER] ---
# Loc tin khong phai breaking news: weekly forecast, video recap, monthly outlook...
# Nhung dang tin nay co score thap, nhieu signal, keo lech avg_score.
# Pattern khop TOAN BO title (case-insensitive). Them pattern moi vao cuoi list.
# [DESIGN] Dat o ingestion (truoc DB) de tranh o nhiem DB tu dau —
#   khong filter sau khi da score vi waste 1 Gemini call.
NOISE_TITLE_PATTERNS: list[re.Pattern] = [
    # Tin dang video / podcast
    re.compile(r'\[video\]',                    re.IGNORECASE),
    re.compile(r'\bvideo\b.*\bforecast\b',      re.IGNORECASE),
    re.compile(r'\bforecast\b.*\bvideo\b',      re.IGNORECASE),
    re.compile(r'\bpodcast\b',                  re.IGNORECASE),
    re.compile(r'\bwebinar\b',                  re.IGNORECASE),
    # Weekly / Monthly / Quarterly outlook (khong phai tin breaking)
    re.compile(r'\bweekly\s+(?:forex\s+)?forecast\b',  re.IGNORECASE),
    re.compile(r'\bweekly\s+(?:market\s+)?outlook\b',  re.IGNORECASE),
    re.compile(r'\bweekly\s+(?:market\s+)?wrap\b',     re.IGNORECASE),
    re.compile(r'\bweekly\s+(?:market\s+)?recap\b',    re.IGNORECASE),
    re.compile(r'\bmonthly\s+(?:market\s+)?outlook\b', re.IGNORECASE),
    re.compile(r'\bquarterly\s+(?:market\s+)?outlook\b', re.IGNORECASE),
    # "next 30 days", "next week", "this week outlook"
    re.compile(r'\bnext\s+30\s+days?\b',        re.IGNORECASE),
    re.compile(r'\bthis\s+week[\'s]*\s+(?:forecast|outlook|preview)\b', re.IGNORECASE),
    re.compile(r'\bnext\s+week[\'s]*\s+(?:forecast|outlook|preview)\b', re.IGNORECASE),
    # "Markets this week", "Week ahead"
    re.compile(r'\bweek\s+ahead\b',             re.IGNORECASE),
    re.compile(r'\bmarkets?\s+this\s+week\b',   re.IGNORECASE),
]

def _is_noise_title(title: str) -> bool:
    """
    Tra ve True neu title khop voi bat ky pattern NOISE nao.
    Dung de skip tin khong phai breaking news ngay tai RSS ingestion.
    """
    for pat in NOISE_TITLE_PATTERNS:
        if pat.search(title):
            return True
    return False


def get_session_context():
    """
    Xac dinh phien giao dich hien tai dung pytz.
    London: 08:00-17:00 local | NY: 08:00-17:00 local | Tokyo: 09:00-18:00 local
    """
    tz_lon = pytz.timezone('Europe/London')
    tz_ny  = pytz.timezone('America/New_York')
    tz_tok = pytz.timezone('Asia/Tokyo')

    now_lon = datetime.now(tz_lon)
    now_ny  = datetime.now(tz_ny)
    now_tok = datetime.now(tz_tok)

    if now_lon.weekday() >= 5:
        return "[SESSION: WEEKEND CLOSED | Market closed. No trading.]"

    def mins(dt): return dt.hour * 60 + dt.minute

    is_lon = (8 * 60) <= mins(now_lon) < (17 * 60)
    is_ny  = (8 * 60) <= mins(now_ny)  < (17 * 60)
    is_tok = (9 * 60) <= mins(now_tok) < (18 * 60)

    if is_lon and is_ny:
        return "[SESSION: LONDON-NY OVERLAP | HIGHEST volatility window. Both sessions active. All news x1.5 impact.]"
    elif is_ny:
        return "[SESSION: NEW YORK SESSION | PEAK volatility. FED/CPI/NFP news have x2 impact here.]"
    elif is_lon:
        return "[SESSION: LONDON OPEN | High volatility. EUR/GBP flows dominant. Watch DXY carefully.]"
    elif is_tok:
        return "[SESSION: ASIAN SESSION | Low volatility. Gold moves small. News impact reduced ~30%.]"
    else:
        return "[SESSION: OFF-HOURS | Very thin liquidity. News impact minimal unless extreme.]"


def get_keyword_flags(title: str) -> str:
    """
    Phan tich tu khoa trong title tin hien tai.
    Tra ve chuoi mo ta cac keyword phat hien duoc va muc do boost/damp.
    """
    title_lower = title.lower()
    flags = []
    total_boost = 0.0
    for kw, boost, reason in KEYWORD_AMPLIFIERS:
        if kw in title_lower:
            direction = f"+{boost}" if boost > 0 else str(boost)
            flags.append(f"  [{direction}] '{kw}' -> {reason}")
            total_boost += boost

    if not flags:
        return ""

    direction_str = f"NET BOOST: {total_boost:+.1f}" if total_boost != 0 else "NET: 0"
    return "\n".join([f"Keywords detected ({direction_str}):"] + flags)


def _get_impact_decay_tag(diem, age_minutes):
    """
    Tra ve tag mo ta muc do con anh huong cua 1 tin nang do.
    Tra ve None neu tin binh thuong hoac da het vung anh huong.
    """
    is_heavy_buy  = diem >= HEAVY_IMPACT_BUY_THRESHOLD
    is_heavy_sell = diem <= HEAVY_IMPACT_SELL_THRESHOLD

    if not (is_heavy_buy or is_heavy_sell):
        return None
    if age_minutes > HEAVY_IMPACT_DECAY_MINUTES:
        return None

    remain_pct = max(0, 100 - int(age_minutes / HEAVY_IMPACT_DECAY_MINUTES * 100))
    direction  = "BUY SURGE" if is_heavy_buy else "SELL CRASH"

    if age_minutes <= 15:
        urgency = "!!! IMPACT STILL LIVE"
    elif age_minutes <= 45:
        urgency = "!! IMPACT FADING"
    else:
        urgency = "! IMPACT RESIDUAL"

    return f"[{urgency} | {direction} | {age_minutes:.0f}min ago | ~{remain_pct}% strength left]"


def get_trend_momentum(db, current_timestamp):
    """
    Tinh momentum gia trong MOMENTUM_WINDOW_MINUTES phut gan nhat.
    Chia window thanh 3 doan, tinh avg score moi doan.
    Tra ve chuoi mo ta xu huong: RISING / FALLING / MIXED / STABLE.
    """
    window_sec = MOMENTUM_WINDOW_MINUTES * 60
    cutoff     = current_timestamp - window_sec

    # [FIX] Dung pub_ts (publish time) thay timestamp (scan time) de loc window dung
    _pts = lambda n: n.get('pub_ts') or n.get('timestamp', 0)
    recent = sorted(
        [n for n in db
         if n.get('status') == 'DONE'
         and cutoff <= _pts(n) < current_timestamp],
        key=_pts
    )

    if len(recent) < MOMENTUM_MIN_SAMPLES:
        return ""

    scores     = [n['diem'] for n in recent]
    total      = len(scores)
    buy_count  = sum(1 for s in scores if s >= CONFLICT_BUY_THRESHOLD)
    sell_count = sum(1 for s in scores if s <= CONFLICT_SELL_THRESHOLD)
    neu_count  = total - buy_count - sell_count
    dominant   = "BUY" if buy_count > sell_count else ("SELL" if sell_count > buy_count else "NEUTRAL")

    seg       = max(1, total // 3)
    avg_early = sum(scores[:seg])  / seg
    avg_late  = sum(scores[-seg:]) / seg
    delta     = avg_late - avg_early

    if   delta >  1.0: trend_dir = "RISING  ↑↑"
    elif delta >  0.4: trend_dir = "RISING  ↑"
    elif delta < -1.0: trend_dir = "FALLING ↓↓"
    elif delta < -0.4: trend_dir = "FALLING ↓"
    else:              trend_dir = "STABLE  →"

    avg_all   = sum(scores) / total
    score_str = " → ".join(f"{s:.1f}" for s in scores[-5:])

    return (
        f"[TREND MOMENTUM ({MOMENTUM_WINDOW_MINUTES}min) | "
        f"Trend: {trend_dir} | Avg: {avg_all:.1f} | "
        f"BUY:{buy_count} SELL:{sell_count} NEU:{neu_count} | "
        f"Dominant: {dominant} | Recent scores: {score_str}]"
    )


def get_contradiction_signal(db, current_timestamp):
    """
    Phat hien mau thuan thi truong: trong CONFLICT_WINDOW_MINUTES phut vua qua
    co ca tin BUY manh lan SELL manh -> AI nen than trong khi cham diem.
    """
    window_sec = CONFLICT_WINDOW_MINUTES * 60
    cutoff     = current_timestamp - window_sec

    # [FIX] Dung pub_ts (publish time) thay timestamp (scan time)
    _pts = lambda n: n.get('pub_ts') or n.get('timestamp', 0)
    recent = [
        n for n in db
        if n.get('status') == 'DONE'
        and cutoff <= _pts(n) < current_timestamp
    ]

    buy_signals  = [n for n in recent if n['diem'] >= CONFLICT_BUY_THRESHOLD]
    sell_signals = [n for n in recent if n['diem'] <= CONFLICT_SELL_THRESHOLD]

    if not buy_signals or not sell_signals:
        return ""

    top_buy  = max(buy_signals,  key=lambda x: x['diem'])
    top_sell = min(sell_signals, key=lambda x: x['diem'])

    # [FIX] age tính từ pub_ts → hiển thị "Xmin ago" đúng tuổi thực của tin
    buy_age  = (current_timestamp - _pts(top_buy))  / 60
    sell_age = (current_timestamp - _pts(top_sell)) / 60

    return (
        f"[MARKET CONFLICT DETECTED | "
        f"BUY signal: score={top_buy['diem']:.1f} ({buy_age:.0f}min ago) | "
        f"SELL signal: score={top_sell['diem']:.1f} ({sell_age:.0f}min ago) | "
        f"=> Be CONSERVATIVE. Wait for clearer direction.]"
    )


def build_daily_digest(db, current_timestamp):
    """
    Tong hop boi canh toan ngay: tone thi truong, score thong ke,
    top bullish/bearish catalyst, turning points (dao chieu lon).
    Giup AI hieu narrative ngay hom do truoc khi cham tin moi.

    [NANG CAP] Dung TOAN BO tin trong ngay giao dich (tu 00:00 UTC hom nay)
    de tinh avg_score — khong gioi han so luong tin, dam bao digest chinh xac.
    """
    _pts = lambda n: n.get('pub_ts') or n.get('timestamp', 0)

    # Cutoff = 00:00:00 UTC hom nay — toan bo ngay giao dich
    _day_start = datetime.fromtimestamp(current_timestamp, tz=timezone.utc) \
                         .replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    all_today = sorted(
        [n for n in db
         if n.get('status') == 'DONE'
         and _day_start <= _pts(n) < current_timestamp],
        key=_pts
    )

    if not all_today:
        return "[DAILY DIGEST: No news scored today yet. Score this news based on fundamentals only.]"

    scores    = [n['diem'] for n in all_today]
    avg_score = sum(scores) / len(scores)
    max_score = max(scores)
    min_score = min(scores)

    buy_count  = sum(1 for s in scores if s >= 7.0)
    sell_count = sum(1 for s in scores if s <= 3.0)
    neu_count  = len(scores) - buy_count - sell_count

    if   avg_score >= 6.5:  day_tone = "STRONGLY BULLISH"
    elif avg_score >= 5.7:  day_tone = "MILDLY BULLISH"
    elif avg_score <= 3.5:  day_tone = "STRONGLY BEARISH"
    elif avg_score <= 4.3:  day_tone = "MILDLY BEARISH"
    else:                   day_tone = "CHOPPY / MIXED"

    top_buys  = sorted(all_today, key=lambda x: x['diem'], reverse=True)[:3]
    top_sells = sorted(all_today, key=lambda x: x['diem'])[:3]

    turning_points = []
    for i in range(1, len(all_today)):
        delta = all_today[i]['diem'] - all_today[i-1]['diem']
        if abs(delta) >= 2.5:
            direction = "↑ SURGE" if delta > 0 else "↓ REVERSAL"
            turning_points.append(
                f"  {all_today[i].get('vn_pub','?')} {direction} "
                f"({all_today[i-1]['diem']:.1f} → {all_today[i]['diem']:.1f}): "
                f"{all_today[i]['title'][:60]}"
            )

    mode_counts = {}
    for n in all_today:
        mode = n.get('fetch_mode', 'unknown')
        mode_counts[mode] = mode_counts.get(mode, 0) + 1
    mode_str = " | ".join(f"{m}:{c}" for m, c in sorted(mode_counts.items()))

    lines = [
        f"\n{'='*60}",
        f"DAILY CONTEXT DIGEST ({len(all_today)} news scored today | {mode_str})",
        f"{'='*60}",
        f"Day Tone  : {day_tone}",
        f"Avg Score : {avg_score:.2f} | Max: {max_score:.1f} | Min: {min_score:.1f}",
        f"Signal Mix: BUY(≥7): {buy_count} | SELL(≤3): {sell_count} | NEUTRAL: {neu_count}",
        "",
        "TOP BULLISH CATALYSTS today:",
    ]
    for n in top_buys:
        if n['diem'] >= 6.0:
            lines.append(
                f"  [{n.get('vn_pub','?')}] Score={n['diem']:.1f} [{n.get('fetch_mode','?')}] "
                f"| {n['title'][:70]}"
            )
            lines.append(f"    → {n.get('summary','')[:80]}")

    lines.append("TOP BEARISH CATALYSTS today:")
    for n in top_sells:
        if n['diem'] <= 4.0:
            lines.append(
                f"  [{n.get('vn_pub','?')}] Score={n['diem']:.1f} [{n.get('fetch_mode','?')}] "
                f"| {n['title'][:70]}"
            )
            lines.append(f"    → {n.get('summary','')[:80]}")

    if turning_points:
        lines.append("TURNING POINTS (score reversal ≥2.5):")
        lines.extend(turning_points[:5])

    lines.append(
        "\nINSTRUCTION: Use this daily digest to calibrate your score. "
        "If today is a BULLISH day, neutral news should lean slightly above 5.0. "
        "If BEARISH, lean slightly below. Turning points indicate narrative shifts — "
        "if latest news contradicts the turning point, it may be a NEW reversal."
    )
    lines.append(f"{'='*60}")
    return "\n".join(lines)


def build_context_from_db(db, current_timestamp, news_title=""):
    """
    Tong hop toan bo boi canh thi truong truoc khi AI cham diem 1 tin:
      0. Daily digest      - Boi canh tong the ca ngay (bullish/bearish/choppy)
      1. Session context   - Phien giao dich hien tai
      2. Trend momentum    - Xu huong gia 30p gan nhat
      3. Contradiction     - Phat hien mau thuan BUY/SELL trong 60p
      4. Pinned impact     - Tin nang do con trong vung anh huong
      5. Normal context    - 10 tin gan nhat cung ngay
      6. Keyword flags     - Phan tich tu khoa tin hien tai
    """
    # [FIX] Dung 00:00 UTC hom nay lam cutoff — toan bo ngay giao dich
    # Dong bo voi build_daily_digest va _cleanup_old_news.
    _pts = lambda n: n.get('pub_ts') or n.get('timestamp', 0)
    _ctx_cutoff = datetime.fromtimestamp(current_timestamp, tz=timezone.utc) \
                          .replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    done_today = [
        n for n in db
        if n.get('status') == 'DONE'
        and _ctx_cutoff <= _pts(n) < current_timestamp
    ]

    daily_digest  = build_daily_digest(db, current_timestamp)
    session_line  = get_session_context()
    momentum_line = get_trend_momentum(db, current_timestamp)
    conflict_block = get_contradiction_signal(db, current_timestamp)

    heavy_pinned = []
    normal_news  = []

    for n in done_today:
        diem      = n.get('diem', 5.0)
        age_min   = (current_timestamp - _pts(n)) / 60.0  # [FIX] pub_ts
        decay_tag = _get_impact_decay_tag(diem, age_min)
        if decay_tag:
            heavy_pinned.append((n, age_min, decay_tag))
        else:
            normal_news.append(n)

    heavy_pinned.sort(key=lambda x: x[1])
    normal_news.sort(key=lambda x: x.get('timestamp', 0), reverse=True)

    max_total  = 10
    max_heavy  = min(len(heavy_pinned), 3)
    max_normal = max_total - max_heavy

    news_lines = []
    if heavy_pinned:
        news_lines.append("  -- [TIN NANG DO CON HIEU UNG - PINNED] --")
        for n, age_min, decay_tag in heavy_pinned[:max_heavy]:
            pub        = n.get('vn_pub', '')
            title      = n.get('title', '')[:80]
            diem       = n.get('diem', 5.0)
            summ       = n.get('summary', '')[:60]
            fetch_mode = n.get('fetch_mode', 'title_only')
            news_lines.append(
                f"  [{pub}] Score={diem:.1f} {decay_tag} [src:{fetch_mode}]\n"
                f"    >> {title} | {summ}"
            )
        news_lines.append("  -- [END PINNED] --")

    for n in normal_news[:max_normal]:
        pub        = n.get('vn_pub', '')
        title      = n.get('title', '')[:80]
        diem       = n.get('diem', 5.0)
        summ       = n.get('summary', '')[:60]
        fetch_mode = n.get('fetch_mode', 'title_only')
        news_lines.append(f"  [{pub}] Score={diem:.1f} [src:{fetch_mode}] | {title} | {summ}")

    kw_block    = get_keyword_flags(news_title) if news_title else ""
    total_shown = max_heavy + min(len(normal_news), max_normal)

    parts = [
        f"\n\n{'='*60}",
        f"MARKET CONTEXT SNAPSHOT (for scoring the incoming news)",
        f"{'='*60}",
    ]

    if daily_digest:
        parts.append(daily_digest)

    parts.append(f"\n[1] TRADING SESSION\n  {session_line}")

    if momentum_line:
        parts.append(f"\n[2] TREND MOMENTUM\n  {momentum_line}")

    if conflict_block:
        parts.append(f"\n[3] MARKET CONFLICT\n  {conflict_block}")

    if news_lines:
        parts.append(
            f"\n[4] NEWS HISTORY ({total_shown} items | "
            f"Pinned: {max_heavy} | Normal: {min(len(normal_news), max_normal)})\n"
            + "\n".join(news_lines)
        )

    if kw_block:
        parts.append(f"\n[5] KEYWORD ANALYSIS (current news title)\n  {kw_block}")

    parts.append(f"\n{'='*60}")
    parts.append(
        "INSTRUCTION: Use ALL context above to score the news below. "
        "Session amplifies/dampens impact. Momentum suggests direction bias. "
        "Conflict = be conservative. Pinned impact = market already moved. "
        "Keyword flags = fine-tune final score. Stay within 0.0-10.0."
    )
    parts.append(f"{'='*60}\n")

    full_context = "\n".join(parts)

    # [FIX] Gioi han context de Gemini con du token output JSON
    MAX_CONTEXT_CHARS = 6000
    if len(full_context) > MAX_CONTEXT_CHARS:
        print(f"[CONTEXT] Qua dai ({len(full_context)} chars) — cat xuong {MAX_CONTEXT_CHARS}")
        # Slim: giu digest ngan + 5 tin gan nhat + keyword
        digest_short = "\n".join(daily_digest.split("\n")[:12]) if daily_digest else ""
        slim_news = normal_news[:5]
        slim_lines = [f"  [{n.get('vn_pub','')}] Score={n.get('diem',5.0):.1f} | {n.get('title','')[:70]} | {n.get('summary','')[:50]}" for n in slim_news]
        slim_parts = [
            f"\n{'='*50}", "MARKET CONTEXT (condensed)", f"{'='*50}",
            digest_short,
            f"[SESSION] {session_line}",
        ]
        if momentum_line: slim_parts.append(f"[MOMENTUM] {momentum_line}")
        if slim_lines: slim_parts += [f"[RECENT NEWS]"] + slim_lines
        if kw_block: slim_parts.append(f"[KEYWORDS] {kw_block}")
        slim_parts.append("INSTRUCTION: Use context to score XAU/USD impact (0.0-10.0). Output JSON only.")
        slim_parts.append(f"{'='*50}\n")
        full_context = "\n".join(slim_parts)
        if len(full_context) > MAX_CONTEXT_CHARS:
            full_context = full_context[:MAX_CONTEXT_CHARS] + "\n[...truncated]\n"
        print(f"[CONTEXT] Sau slim: {len(full_context)} chars")

    return full_context


# ============================================================
# [V6] CONTENT COMPRESSOR — goi khi AI tra ve noi dung qua dai
#
# Nguong: MAX_CONTENT_CHARS (8000 chars ~ 2000 tokens)
# Neu grounded_content vuot nguong:
#   - Goi 1 Gemini call nhe (khong grounding, khong context)
#   - Yeu cau AI tóm tắt chuyen nghiep, giu du lieu quan trong
#   - Ket qua: noi dung sach, suc tich, du cho cac logic khac dung
# Neu Gemini loi: fallback ve extractive compress (heuristic)
# ============================================================

def _compress_content_via_gemini(content: str, title: str, active_key: str) -> str:
    """
    Goi Gemini de tom tat noi dung bai bao qua dai thanh ban suc tich.
    [SDK] Dung google-genai SDK thay vi v1beta REST URL.

    Yeu cau AI:
      - Giu nguyen: so lieu (gia, %, cac chi so kinh te), ten to chuc, nguon trich dan
      - Giu nguyen: lap luan chinh, du bao, cac su kien quan trong
      - Loai bo: quang cao, lien ket, header/footer, cau lap lai y
      - Do dai muc tieu: 2000-4000 chars (du cho phan tich sau)

    Fallback: neu Gemini loi -> extractive compress heuristic (nhu v5)
    """
    compress_prompt = (
        "You are a financial news editor. Compress the following article into a dense, "
        "high-quality summary for XAU/USD gold trading analysis.\n\n"
        "RULES:\n"
        "- KEEP: all numbers, prices, percentages, economic indicators, organization names, "
        "direct quotes, forecasts, key events, cause-effect relationships\n"
        "- REMOVE: ads, navigation links, repeated sentences, social media prompts, "
        "author bios, cookie notices, unrelated sidebar content\n"
        "- TARGET LENGTH: 2000-4000 characters\n"
        "- OUTPUT: plain text only, no markdown, no headers\n\n"
        f"ARTICLE TITLE: {title}\n\n"
        f"ARTICLE CONTENT:\n{content}\n\n"
        "OUTPUT the compressed article now:"
    )

    try:
        print(f"[COMPRESS] Noi dung qua dai ({len(content)} chars) — goi Gemini SDK tom tat...")
        _client = _build_genai_client(active_key)
        response = _client.models.generate_content(
            model=GEMINI_MODEL,
            contents=compress_prompt,
            config=_genai_types.GenerateContentConfig(
                temperature=0.3,
                top_p=0.85,
                max_output_tokens=2048,
            )
        )
        compressed = (response.text or "").strip()
        if len(compressed) > 200:
            print(f"[COMPRESS] OK: {len(content)} -> {len(compressed)} chars")
            return compressed
        print(f"[COMPRESS] Gemini SDK tra ve qua ngan ({len(compressed)} chars) — fallback extractive")

    except Exception as e:
        print(f"[COMPRESS] Loi SDK: {e} — fallback extractive")

    # Fallback: extractive compress heuristic (nhu v5)
    return _extractive_compress(content, MAX_CONTENT_CHARS)


# ============================================================
# [FIX 429-RPD] Phan loai chi tiet loi 429 — RPD (het ngay) vs RPM/TPM (tam thoi)
# ============================================================
# VAN DE: SDK error message mac dinh CHI la 1 cau chung, vd:
#     "429 RESOURCE_EXHAUSTED. {...}"
#   hoac don gian:
#     "Resource has been exhausted (e.g. check quota)."
#   -> KHONG the biet chinh xac la het RPM, TPM hay RPD (ngay) chi bang
#   string-matching tren cau nay. Vd: cum "resource has been exhausted" KHONG
#   khop voi keyword "resource exhausted" vi co chu "has been" chen giua —
#   day la ly do bot cu hay phan loai SAI va danh dau oan key la het RPD (20/20).
#
# GIAI PHAP: Google API (qua google-genai SDK) thuc te tra ve THEM structured
# error data trong APIError.details (toan bo response JSON), dang:
#   {
#     "error": {
#       "code": 429, "status": "RESOURCE_EXHAUSTED", "message": "...",
#       "details": [
#         {"@type": ".../google.rpc.QuotaFailure",
#          "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", ...}]},
#         {"@type": ".../google.rpc.RetryInfo", "retryDelay": "34s"}
#       ]
#     }
#   }
# quotaId thuong gap (xem https://ai.google.dev/gemini-api/docs/rate-limits):
#   *PerDay*               -> RPD  (het luot GOI/NGAY)      — nghiem trong, khong refund
#   *PerMinute*/*PerSecond* (khong co "token") -> RPM        — tam thoi, doi vai chuc giay
#   *Token*...*PerMinute*  -> TPM  (het TOKEN/PHUT)          — tam thoi
# RetryInfo.retryDelay la tin hieu phu: delay ngan (vai chuc s) = chac chan
# tam thoi; Google thuong KHONG kem RetryInfo khi het RPD (vi phai doi den
# 00:00 Pacific Time, khong co 1 so giay cu the de tra ve).
#
# Mot so truong hop Google KHONG tra "details" (chi co message chung, xem
# Google AI Developer Forum threads ve loi 429 "mo ho") -> khong co structured
# data de doc. Khi do ham nay tra ve kind="unknown"; logic goi (call_gemini_priority)
# se KHONG danh dau RPD exhausted ngay, ma escalate dan qua unknown_429_count
# (xem RateLimiter.unknown_429_count) de tranh khoa oan key 24h chi vi 1 cau
# loi khong ro nghia, nhung van phat hien duoc neu loi lap lai nhieu lan.
UNKNOWN_429_ESCALATE_THRESHOLD = 6  # so lan 429 mo ho lien tiep tren 1 key truoc khi penalty dai
                                     # Truoc: 3 lan -> khoa 24h (qua hang -> false RPD)
                                     # Sau:   6 lan -> penalty 300s (key tu hoi phuc sau 5 phut)


def _get_apierror_body(err) -> dict | None:
    """
    [FIX 429-RPD v2] Lay JSON body goc cua loi tu APIError cua google-genai SDK.
    Tra ve dict {"code":..,"status":..,"message":..,"details":[...]} (da unwrap
    khoi key "error" neu co), hoac None neu khong doc duoc / khong phai APIError.

    [COMPAT] google-genai SDK co the tra err.details theo nhieu dang:
      - dict  : {"error": {"code": 429, ..., "details": [...]}}  (cu / REST wrapper)
      - list  : [{"@type": ".../QuotaFailure", ...}, ...]         (SDK moi — list trc tiep)
      - str   : JSON string chua mot trong hai dang tren
      - None  : khong co structured data

    Ngoai ra probe them:
      - err.response (requests.Response): co the chua JSON body
      - err.args[0]  : SDK doi khi embed JSON string trong args[0]
      - str(err)     : last resort — try parse JSON tu string bieu dien loi
    """
    def _try_normalize(raw):
        """Chuan hoa raw -> dict {"details": [...]} hoac None."""
        if isinstance(raw, list):
            # SDK moi: details IS the list of detail objects
            return {"details": raw}
        if isinstance(raw, dict):
            # Unwrap neu co wrapper {"error": {...}}
            inner = raw.get("error", raw)
            if isinstance(inner, dict):
                return inner
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                return _try_normalize(parsed)
            except Exception:
                pass
        return None

    # 1. err.details — nguon chinh
    try:
        raw = getattr(err, "details", None)
        if raw is not None:
            result = _try_normalize(raw)
            if result is not None:
                return result
    except Exception:
        pass

    # 2. err.response — requests.Response object (mot so SDK version)
    try:
        resp = getattr(err, "response", None)
        if resp is not None and hasattr(resp, "json"):
            result = _try_normalize(resp.json())
            if result is not None:
                return result
    except Exception:
        pass

    # 3. err.args[0] — SDK doi khi embed JSON string o day
    try:
        if err.args:
            result = _try_normalize(err.args[0])
            if result is not None:
                return result
    except Exception:
        pass

    # 4. str(err) — last resort: tim JSON block trong string
    try:
        err_str = str(err)
        # Tim block JSON { } dau tien trong chuoi loi
        m = re.search(r'(\{[\s\S]+\})', err_str)
        if m:
            result = _try_normalize(m.group(1))
            if result is not None:
                return result
    except Exception:
        pass

    return None


def _get_sdk_error_code(err) -> int:
    """
    [FIX 429 v3] Lay HTTP status code chinh xac tu SDK error object.
    Uu tien: err.code (int, chinh xac 100%) > parse str(err) > fallback 0.
    Google genai SDK APIError luon co .code = HTTP status int (429, 400, 503...).
    """
    # 1. err.code: truong chinh thuc cua google.genai.errors.APIError
    try:
        code = getattr(err, 'code', None)
        if isinstance(code, int) and code > 0:
            return code
    except Exception:
        pass
    # 2. err.status_code: mot so wrapper co the dung ten nay
    try:
        code = getattr(err, 'status_code', None)
        if isinstance(code, int) and code > 0:
            return code
    except Exception:
        pass
    # 3. Parse so dau tien trong str(err) — "429 RESOURCE_EXHAUSTED. {...}"
    try:
        m = re.match(r'^(\d{3})\b', str(err).strip())
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 0


def _get_sdk_error_status(err) -> str:
    """
    Lay gRPC status string tu SDK error (vi du: 'RESOURCE_EXHAUSTED', 'UNAVAILABLE').
    APIError.status la string nhu 'RESOURCE_EXHAUSTED', 'UNAVAILABLE', 'INVALID_ARGUMENT'.
    Tra ve chuoi UPPER_SNAKE_CASE hoac '' neu khong doc duoc.
    """
    try:
        s = getattr(err, 'status', None)
        if isinstance(s, str) and s:
            return s.upper().strip()
    except Exception:
        pass
    return ''


def _extract_quota_violations(err) -> list:
    """
    [FIX 429-RPD v2] Tra ve list cac quotaId (string) tu QuotaFailure.violations.
    Nguon uu tien:
      1. body["details"] -> QuotaFailure.violations[].quotaId  (chinh xac nhat)
      2. body["details"] -> QuotaFailure.violations[].quotaMetric (fallback field)
      3. Scan toan bo body JSON de bat quotaId an sau truong bat ky
    Tra ve [] neu khong tim duoc gi.
    """
    quota_ids = []
    try:
        body = _get_apierror_body(err)
        if body:
            for d in (body.get("details", []) or []):
                if not isinstance(d, dict):
                    continue
                dtype = str(d.get("@type", ""))
                if "QuotaFailure" not in dtype:
                    continue
                for v in (d.get("violations", []) or []):
                    if not isinstance(v, dict):
                        continue
                    qid = v.get("quotaId") or v.get("quotaMetric") or v.get("metric") or ""
                    if qid:
                        quota_ids.append(str(qid))
    except Exception:
        pass

    if quota_ids:
        return quota_ids

    # Fallback: scan JSON dump cua toan bo body de bat quotaId bat ki noi nao
    try:
        body = _get_apierror_body(err)
        if body:
            body_str = json.dumps(body)
            # Tim tat ca gia tri sau key "quotaId", "quotaMetric", "metric"
            for _key_pat in (r'"quotaId"\s*:\s*"([^"]+)"',
                             r'"quotaMetric"\s*:\s*"([^"]+)"',
                             r'"metric"\s*:\s*"([^"]+)"'):
                for _m in re.finditer(_key_pat, body_str):
                    _val = _m.group(1)
                    if _val and _val not in quota_ids:
                        quota_ids.append(_val)
    except Exception:
        pass

    return quota_ids


def _extract_retry_delay_seconds(err):
    """[FIX 429-RPD] Tra ve so giay tu RetryInfo.retryDelay (vd '34s' -> 34.0), None neu khong co."""
    try:
        body = _get_apierror_body(err)
        if not body:
            return None
        for d in (body.get("details", []) or []):
            if not isinstance(d, dict) or "RetryInfo" not in str(d.get("@type", "")):
                continue
            m = re.match(r"([\d.]+)\s*s", str(d.get("retryDelay", "")))
            if m:
                return float(m.group(1))
    except Exception:
        pass
    return None


def classify_429_error(err, err_str_lower: str) -> dict:
    """
    [FIX 429-RPD v3] Phan loai loi 429: "rpd" / "rpm" / "tpm" / "unknown".

    Thu tu uu tien (cao -> thap):
      1. Structured QuotaFailure.violations[].quotaId  (chinh xac nhat)
      2. RetryInfo.retryDelay  (co delay <=300s = RPM/TPM tam thoi)
      3. String-match fallback tren err_str_lower  (day du, tranh false-positive)

    Tra ve dict: {"kind": str, "retry_delay": float|None, "quota_ids": list}

    quotaId mapping (Google API thuc te):
      *PerDay* (khong co "token")    -> RPD (het GOI/NGAY, nghiem trong)
      *TokensPerDay* / *TokenPerDay* -> RPD (token/ngay = het RPD thuc te)
      *TokensPerMinute* / *TPM*      -> TPM (het TOKEN/PHUT, tam thoi ~60s)
      *PerMinute* (khong co "token") -> RPM (het GOI/PHUT, tam thoi ~30s)
      *PerSecond*                    -> RPM (tuong tu RPM)

    RetryInfo.retryDelay:
      - Co retryDelay <=300s: chac chan RPM/TPM (tam thoi)
      - Khong co retryDelay:  Google omit cho RPD (phai doi 00:00 Pacific)
    """
    quota_ids   = _extract_quota_violations(err)
    retry_delay = _extract_retry_delay_seconds(err)

    # Lay SDK code+status de log (da tinh tren _is_429, dung lai cho log ro hon)
    _sdk_code   = _get_sdk_error_code(err)
    _sdk_status = _get_sdk_error_status(err)

    # Log ro de debug
    if quota_ids or retry_delay is not None:
        _qlog = quota_ids[:3] if quota_ids else []
        print(f"[429-CLASSIFY] code={_sdk_code} status={_sdk_status} "
              f"quota_ids={_qlog} retry_delay={retry_delay}s")
    else:
        print(f"[429-CLASSIFY] code={_sdk_code} status={_sdk_status} "
              f"— khong co structured QuotaFailure, fallback string-match")

    # ── Tier 1: Structured QuotaFailure (chinh xac nhat de biet RPD/RPM/TPM) ─
    if quota_ids:
        ql = [q.lower() for q in quota_ids]
        # RPD: bao gom ca "perday" va "tokenperday"/"tokensperday"
        has_day       = any("perday" in q for q in ql)
        # TPM: co "token" + "perminute" (hoac "tokensperminute", "tpm")
        has_token_tpm = any(
            ("token" in q and ("perminute" in q or "tpm" in q))
            for q in ql
        )
        # RPM thuan: "perminute" hoac "persecond" nhung KHONG phai token
        has_rpm = any(
            ("perminute" in q or "persecond" in q) and "token" not in q
            for q in ql
        )

        if has_day:
            print(f"[429-CLASSIFY] -> RPD (perday violation trong quota_ids)")
            return {"kind": "rpd", "retry_delay": retry_delay, "quota_ids": quota_ids}
        if has_token_tpm:
            print(f"[429-CLASSIFY] -> TPM (token+perminute violation)")
            return {"kind": "tpm", "retry_delay": retry_delay, "quota_ids": quota_ids}
        if has_rpm:
            print(f"[429-CLASSIFY] -> RPM (perminute/persecond violation, no token)")
            return {"kind": "rpm", "retry_delay": retry_delay, "quota_ids": quota_ids}
        # Co quota_ids nhung khong match pattern ro rang -> dung RetryInfo
        if retry_delay is not None and retry_delay <= 300:
            print(f"[429-CLASSIFY] -> RPM (quota_ids khong ro, retryDelay={retry_delay}s<=300)")
            return {"kind": "rpm", "retry_delay": retry_delay, "quota_ids": quota_ids}
        print(f"[429-CLASSIFY] -> unknown (quota_ids co nhung pattern la: {ql[:3]})")
        return {"kind": "unknown", "retry_delay": retry_delay, "quota_ids": quota_ids}

    # ── Tier 2: RetryInfo.retryDelay (khong co QuotaFailure) ─────────────────
    # Google hau nhu KHONG tra RetryInfo cho RPD (phai doi 00:00 Pacific).
    # Co retryDelay <=300s = gan chac chan RPM/TPM tam thoi.
    if retry_delay is not None and retry_delay <= 300:
        print(f"[429-CLASSIFY] -> RPM (khong co quota_ids, retryDelay={retry_delay}s<=300)")
        return {"kind": "rpm", "retry_delay": retry_delay, "quota_ids": []}

    # ── Tier 3: String-match fallback (day du cac dang Google tra ve) ─────────
    # [FIX v3] Bo sung: "resource has been exhausted" (co "has been" chen giua),
    # "resource exhausted" (khong underscore), "quota exceeded", v.v.
    # Chia 2 nhom: (A) ro rang RPD, (B) "exhausted" nhung chua chac -> kiem tra them

    # Nhom A: cac keyword dac trung cho RPD 100%
    _rpd_definitive = (
        "requests per day", "per day per", "perday",
        "daily limit", "daily quota",
        "generatecontentrequestrpd",   # quotaId lowercase trong str(err)
        "generatecontenttoken",        # TokensPerDay quotaId lowercase
        "quota_per_day", "per_day",
        "generativelanguage.googleapis.com/generate_requests_per_day",
    )
    if any(kw in err_str_lower for kw in _rpd_definitive):
        print(f"[429-CLASSIFY] -> RPD (string-match: per-day keyword dac trung)")
        return {"kind": "rpd", "retry_delay": None, "quota_ids": []}

    # Nhom B: "resource exhausted" dang / bien the nhung KHONG co retryDelay
    # (Google omit retryDelay cho RPD; neu co retry delay -> la RPM/TPM tam thoi)
    # "resource has been exhausted": pho bien nhat trong thuc te (co "has been" giua)
    _exhausted_variants = (
        "resource has been exhausted",
        "resource exhausted",
        "resource_exhausted",
        "quota has been exceeded",
        "quota exceeded",
        "daily limit exceeded",
    )
    if any(kw in err_str_lower for kw in _exhausted_variants):
        # Kiem tra them: neu co hint la RPM/TPM thi xu ly nhu tam thoi
        _rpm_tpm_hint = any(kw in err_str_lower for kw in (
            "per minute", "per second", "rpm", "requests per minute",
            "tokens per minute", "tpm",
        ))
        if _rpm_tpm_hint:
            print(f"[429-CLASSIFY] -> RPM (exhausted + rpm/tpm hint trong message)")
            return {"kind": "rpm", "retry_delay": None, "quota_ids": []}
        # Khong co rpm hint + khong co retryDelay = nghi la RPD
        print(f"[429-CLASSIFY] -> RPD (resource exhausted + no retryDelay + no rpm hint)")
        return {"kind": "rpd", "retry_delay": None, "quota_ids": []}

    print(f"[429-CLASSIFY] -> unknown (khong co structured data, khong match RPD/RPM pattern)")
    return {"kind": "unknown", "retry_delay": None, "quota_ids": []}


def _parse_retry_after(resp) -> float | None:
    """
    [AUTO] Doc va parse header Retry-After THAT tu response HTTP theo dung
    chuan RFC 9110 §10.2.3 — header nay co the co 2 dang:
      1) So nguyen giay:      "Retry-After: 60"
      2) HTTP-date (GMT):     "Retry-After: Wed, 21 Oct 2026 07:28:00 GMT"
    Tavily va Groq deu tra dang (1), nhung ham nay xu ly ca 2 de an toan
    voi moi API tuong thich chuan HTTP.

    Tra ve so giay (float, >= 0) can cho, hoac None neu khong co header /
    khong parse duoc (caller se fallback ve penalty mac dinh).
    """
    try:
        raw = resp.headers.get("retry-after")
    except Exception:
        raw = None
    if not raw:
        return None
    raw = raw.strip()

    # Dang 1: so giay thuan (co the la int hoac float tuy server)
    try:
        val = float(raw)
        return max(val, 0.0)
    except ValueError:
        pass

    # Dang 2: HTTP-date — quy doi ve so giay con lai tinh tu hien tai (UTC)
    try:
        from email.utils import parsedate_to_datetime
        import datetime as _dt
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        now = _dt.datetime.now(_dt.timezone.utc)
        delta = (dt - now).total_seconds()
        return max(delta, 0.0)
    except Exception:
        print(f"[RETRY-AFTER] Khong parse duoc header la: {raw!r}")
        return None


def _parse_duration_str(raw) -> float | None:
    """
    [AUTO 429] Parse chuoi thoi luong kieu Groq tra ve trong header
    x-ratelimit-reset-requests / x-ratelimit-reset-tokens, vd:
      "7.66s"  -> 7.66
      "1s"     -> 1.0
      "2m59.56s" -> 179.56
      "1h2m3s" -> 3723.0
    Tra ve None neu khong parse duoc (chuoi rong/dinh dang la).
    """
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        return float(raw)  # da la so thuan (vd Tavily/Retry-After chuan)
    except ValueError:
        pass
    import re as _re
    m = _re.match(r"^(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?$", raw)
    if not m or not any(m.groups()):
        return None
    h, mnt, s = m.groups()
    total = (float(h) if h else 0.0) * 3600 + (float(mnt) if mnt else 0.0) * 60 + (float(s) if s else 0.0)
    return total


def _read_response_body_snippet(resp, max_chars: int = 400) -> str:
    """
    [AUTO 429] Doc noi dung body loi (JSON hoac text) mot cach AN TOAN de log,
    khong bao gio raise. Uu tien lay error.message tu JSON (Groq/Tavily/OpenAI-
    compatible deu tra dang {"error": {"message": ..., "type": ..., "code": ...}}),
    fallback ve raw text neu khong phai JSON hop le.
    """
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            msg  = err.get("message", "")
            typ  = err.get("type", "")
            code = err.get("code", "")
            return f"type={typ!r} code={code!r} message={msg[:max_chars]!r}"
        return json.dumps(data, ensure_ascii=False)[:max_chars]
    except Exception:
        try:
            return (resp.text or "")[:max_chars]
        except Exception:
            return "<khong doc duoc body>"


def _parse_groq_ratelimit_headers(resp) -> dict:
    """
    [AUTO 429] Groq (OpenAI-compatible) tra ve cac header chuan hoa trang thai
    rate-limit tren MOI response (ca 200 va 429):
      x-ratelimit-limit-requests / x-ratelimit-remaining-requests / x-ratelimit-reset-requests
      x-ratelimit-limit-tokens   / x-ratelimit-remaining-tokens   / x-ratelimit-reset-tokens
    Doc va tra ve dict de log chi tiet + phan loai chinh xac RPM/TPM/RPD thay vi
    doan mo. Cac gia tri thieu -> None (header co the vang mat tuy phien ban API).
    """
    h = getattr(resp, "headers", {}) or {}
    def _f(name):
        return h.get(name)
    return {
        "limit_requests":     _f("x-ratelimit-limit-requests"),
        "remaining_requests": _f("x-ratelimit-remaining-requests"),
        "reset_requests_s":   _parse_duration_str(_f("x-ratelimit-reset-requests")),
        "limit_tokens":       _f("x-ratelimit-limit-tokens"),
        "remaining_tokens":   _f("x-ratelimit-remaining-tokens"),
        "reset_tokens_s":     _parse_duration_str(_f("x-ratelimit-reset-tokens")),
    }


def _parse_error_json(resp) -> dict:
    """
    [AUTO 429 v2] Doc va tra ve NGUYEN VEN dict error {"type":..., "code":...,
    "message":...} tu body JSON (Groq/OpenAI-compatible: {"error": {...}}).
    Tra ve dict rong {} neu khong parse duoc — KHONG raise, an toan cho caller.

    Tach rieng khoi _read_response_body_snippet (chi dung de LOG) vi
    classify_and_log_429 can du lieu CO CAU TRUC (type/message) de phan loai
    chinh xac, khong the doan tu chuoi rut gon.
    """
    try:
        data = resp.json()
        err  = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return {
                "type":    str(err.get("type", "") or ""),
                "code":    str(err.get("code", "") or ""),
                "message": str(err.get("message", "") or ""),
            }
    except Exception:
        pass
    return {"type": "", "code": "", "message": ""}


def _parse_wait_from_message(message: str):
    """
    [AUTO 429 v2] Trich xuat CHINH XAC so giay tu cau kieu Groq:
      "... Please try again in 16.47s."   -> 16.47
      "... Please try again in 2m59.56s." -> 179.56
      "... Please try again in 1h2m3s."   -> 3723.0
    Tra ve None neu khong tim thay pattern nay trong message (caller se
    fallback ve header/ retry-after / default).
    """
    if not message:
        return None
    m = re.search(
        r"try again in\s+(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?",
        message, flags=re.IGNORECASE,
    )
    if not m or not any(m.groups()):
        return None
    h, mnt, s = m.groups()
    total = (float(h) if h else 0.0) * 3600 + (float(mnt) if mnt else 0.0) * 60 + (float(s) if s else 0.0)
    return total if total > 0 else None


def classify_and_log_429(resp, provider_label: str, key_label: str) -> dict:
    """
    [AUTO 429 v2 — FIX BUG PHAN LOAI SAI TPM -> RPD]
    Phan tich chi tiet 1 loi 429 tu Groq/Tavily (OpenAI-compatible style):
    doc body loi (dict CO CAU TRUC, khong doan tu chuoi rut gon nua) + header
    rate-limit, IN RA LOG DAY DU, roi PHAN LOAI ra 1 trong 4 loai:

      - "tpm" : het TOKEN trong 1 PHUT. Nhan dien qua error.type == "tokens"
                (Groq tra dung field nay cho loi TPM) HOAC remaining_tokens
                header == 0. Cho theo _parse_wait_from_message (chinh xac
                nhat, doc truc tiep tu "try again in Xs" trong message) ->
                header reset_tokens_s -> retry_after -> 30s mac dinh.
      - "rpd" : het REQUEST/TOKEN ca NGAY. CHI nhan dien khi message chua
                cum tu RO RANG "per day" / "requests per day" / "tokens per
                day" / "(RPD)" / "(TPD)" (regex word-boundary, KHONG con
                khop nham voi chu "today" trong dong quang cao "Upgrade to
                Dev Tier today" — day chinh la bug goc khien bot bi khoa
                het key Groq chi sau vai giay vi 1 loi TPM tam thoi 16s bi
                hieu nham thanh het quota ca ngay).
      - "rpm" : het REQUEST trong 1 PHUT (remaining_requests header == 0 va
                reset_requests_s <= 3600s).
      - "unknown" : khong doc duoc header/body ro rang -> fallback penalty
                mac dinh nhu truoc day.

    Tra ve dict {"kind": str, "wait": float, "detail": str} de caller
    (call_groq / call_tavily_search) quyet dinh: rotate key ngay, hay
    mark key exhausted ca ngay, hay cho dung so giay server yeu cau.
    """
    body_detail = _read_response_body_snippet(resp)
    err         = _parse_error_json(resp)
    rl          = _parse_groq_ratelimit_headers(resp)
    retry_after = _parse_retry_after(resp)
    msg_wait    = _parse_wait_from_message(err.get("message", ""))

    print(f"[{provider_label}-429-DETAIL] {key_label} | body: {body_detail}")
    print(f"[{provider_label}-429-DETAIL] {key_label} | "
          f"requests: {rl['remaining_requests']}/{rl['limit_requests']} "
          f"(reset={rl['reset_requests_s']}s) | "
          f"tokens: {rl['remaining_tokens']}/{rl['limit_tokens']} "
          f"(reset={rl['reset_tokens_s']}s) | retry-after={retry_after} | "
          f"msg-wait={msg_wait}")

    try:
        rem_tok = int(rl["remaining_tokens"]) if rl["remaining_tokens"] is not None else None
    except (TypeError, ValueError):
        rem_tok = None
    try:
        rem_req = int(rl["remaining_requests"]) if rl["remaining_requests"] is not None else None
    except (TypeError, ValueError):
        rem_req = None

    _msg_low  = (err.get("message") or "").lower()
    _err_type = (err.get("type") or "").lower()

    # [FIX] Regex CHINH XAC (word-boundary) cho "het quota CA NGAY" — chi
    # khop khi co cum tu ro rang, KHONG BAO GIO khop voi "today" (vi \bday\b
    # doi hoi ranh gioi tu ca 2 phia, "to|day" khong co ranh gioi giua o/d).
    _is_daily_msg = bool(re.search(
        r"\bper day\b|\brequests per day\b|\btokens per day\b|\(rpd\)|\(tpd\)|\bdaily limit\b",
        _msg_low,
    ))
    _is_minute_msg = bool(re.search(r"\bper minute\b|\(rpm\)|\(tpm\)", _msg_low))

    # --- Uu tien 1: error.type == "tokens" tu chinh Groq -> chac chan la
    # loi TOKEN (TPM tru khi message noi ro la "per day"/TPD). Day la fix
    # chinh: truoc day code chi tin remaining_tokens==0 tren HEADER, nhung
    # thuc te Groq co the tra 429 "tokens" ngay ca khi remaining_tokens > 0
    # (vi REQUEST nay can nhieu token hon phan con lai trong cua so hien tai,
    # vd remaining=1990 nhung request can 4186 token).
    if _err_type == "tokens":
        if _is_daily_msg:
            wait = msg_wait or retry_after or 3600.0
            print(f"[{provider_label}-429-DETAIL] {key_label} -> RPD (tokens/day, TPD) - cho {wait:.0f}s")
            return {"kind": "rpd", "wait": wait, "detail": body_detail}
        wait = msg_wait or rl["reset_tokens_s"] or retry_after or 30.0
        print(f"[{provider_label}-429-DETAIL] {key_label} -> TPM (het token/phut) - cho {wait:.1f}s")
        return {"kind": "tpm", "wait": wait, "detail": body_detail}

    # --- Uu tien 2: error.type == "requests" tu chinh Groq.
    if _err_type == "requests":
        if _is_daily_msg:
            wait = msg_wait or retry_after or 3600.0
            print(f"[{provider_label}-429-DETAIL] {key_label} -> RPD (requests/day) - cho {wait:.0f}s")
            return {"kind": "rpd", "wait": wait, "detail": body_detail}
        wait = msg_wait or rl["reset_requests_s"] or retry_after or 30.0
        print(f"[{provider_label}-429-DETAIL] {key_label} -> RPM (het request/phut) - cho {wait:.1f}s")
        return {"kind": "rpm", "wait": wait, "detail": body_detail}

    # --- Uu tien 3: khong co error.type ro rang -> doc header (nhu logic cu,
    # nhung van uu tien msg_wait neu co vi do la thoi gian CHINH XAC nhat).
    if rem_tok == 0:
        wait = msg_wait or rl["reset_tokens_s"] or retry_after or 30.0
        print(f"[{provider_label}-429-DETAIL] {key_label} -> TPM (het token/phut, tu header) - cho {wait:.1f}s")
        return {"kind": "tpm", "wait": wait, "detail": body_detail}

    if rem_req == 0:
        reset_req = rl["reset_requests_s"]
        if (reset_req is not None and reset_req > 3600) or _is_daily_msg:
            wait = reset_req or msg_wait or retry_after or 3600.0
            print(f"[{provider_label}-429-DETAIL] {key_label} -> RPD (het quota ngay, "
                  f"reset sau {wait:.0f}s) - danh dau exhausted, bo qua den mai")
            return {"kind": "rpd", "wait": wait, "detail": body_detail}
        wait = reset_req or msg_wait or retry_after or 30.0
        print(f"[{provider_label}-429-DETAIL] {key_label} -> RPM (het request/phut) - cho {wait:.1f}s")
        return {"kind": "rpm", "wait": wait, "detail": body_detail}

    # --- Uu tien 4: fallback cuoi — chi con dung regex \bday\b/daily voi
    # word-boundary (an toan voi "today"), KHONG con dung "day" substring tho.
    if _is_daily_msg:
        wait = msg_wait or retry_after or 3600.0
        print(f"[{provider_label}-429-DETAIL] {key_label} -> RPD (doan tu message, word-boundary) - cho {wait:.0f}s")
        return {"kind": "rpd", "wait": wait, "detail": body_detail}
    if _is_minute_msg:
        wait = msg_wait or retry_after or 30.0
        print(f"[{provider_label}-429-DETAIL] {key_label} -> RPM/TPM (doan tu message) - cho {wait:.1f}s")
        return {"kind": "rpm", "wait": wait, "detail": body_detail}

    wait = msg_wait or retry_after or 30.0
    print(f"[{provider_label}-429-DETAIL] {key_label} -> unknown (khong ro loai) - dung default {wait:.0f}s")
    return {"kind": "unknown", "wait": wait, "detail": body_detail}


def call_tavily_search(
    query: str,
    max_results: int = 3,
    *,
    search_depth: str = "basic",
    include_raw_content: bool = False,
    content_chars: "int | None" = 800,
) -> list:
    """
    [GROQ TOOL / GEMINI GATHER] Goi Tavily Search API (https://api.tavily.com/search)
    de tim noi dung bai bao thay cho Google Search Grounding (Groq khong co san
    tool nay; Gemini dung o buoc gom du lieu truoc khi vao sandbox).

    Xoay key qua tavily_key_manager (round-robin, co RPM/RPD rieng — file rpd_tavily_*.json).
    Tra ve list dict {"title":..., "url":..., "content":...} (rong neu loi/het key).
    Khong raise — moi loi deu duoc nuot va tra ve [] de caller tu quyet dinh tiep.

    [AUTO FULL-CONTENT] content_chars=None -> KHONG cat, tra ve TOAN BO noi dung
    (raw_content neu include_raw_content=True, hoac content/snippet neu khong).
    Dung khi caller muon "uu tien full" va tu xu ly giam dan (progressive
    reduction) o tang tren neu gap 429 TPM, thay vi cat cung mot muc co dinh
    ngay tai day.

    [THAM SO CHE DO NOI DUNG] Mac dinh (search_depth="basic", include_raw_content=False,
    content_chars=800) giu nguyen hanh vi cu — danh cho Groq (TPM free tier thap,
    can cat gat de tranh 429, khong can raw_content). Gemini (TPM 250k/phut, du
    suc "ganh" noi dung dai hon) truyen include_raw_content=True + content_chars
    lon hon de lay noi dung FULL trang thay vi chi snippet ngan — nhung van dung
    search_depth="basic" (khong phai "advanced") vi "advanced" ton nhieu Tavily
    credit hon va cham hon do Tavily phai rerank/semantic search them; do chinh
    xac cho Gemini van duoc giu vi raw_content la noi dung day du cua trang goc,
    khong phu thuoc vao search_depth.
    Khi include_raw_content=True nhung Tavily khong tra ve raw_content cho 1 ket
    qua nao do (vd trang chan bot/robots), tu dong fallback ve "content" (snippet)
    de khong mat trang do.

    [AUTO 429] Khi 1 key bi 429:
      - Doc retry-after THAT tu response (so giay hoac HTTP-date, qua
        _parse_retry_after) va penalty chinh xac key do — khong doan mo +30s
        neu server co cho biet ro thoi gian can cho.
      - TU DONG xoay sang key Tavily khac (qua tavily_key_manager.acquire_next())
        va thu lai ngay trong cung 1 lan goi, thay vi bo cuoc ngay lap tuc —
        chi that su tra [] khi da het sach key kha dung (RPD/penalty ca loat).
        Gioi han so lan thu = so key hien co (khong lap vo han).
    """
    if tavily_key_manager is None:
        return []

    _n_keys = len(tavily_key_manager.keys)
    _max_attempts = max(_n_keys, 1)

    for _attempt in range(_max_attempts):
        if _shutdown_requested:
            return []
        try:
            api_key, key_idx = tavily_key_manager.acquire_next()
        except RuntimeError:
            print("[TAVILY] Het tat ca key Tavily (RPD exhausted / penalty dai) — bo qua search nay.")
            return []

        try:
            resp = requests.post(
                f"{TAVILY_API_BASE}/search",
                json={
                    "api_key": api_key,
                    "query": query,
                    "search_depth": search_depth,
                    "include_answer": False,
                    "max_results": max_results,
                    # [FIX NGAO/HALLUCINATION] Truoc day khong co topic/days nen
                    # Tavily tra ve ket qua theo do khop tu khoa THUAN TUY, khong
                    # uu tien tin MOI — dan toi tron bai thang truoc/thang sau vao
                    # tin hom nay (vd tin "Gold Rebounds..." ngay 02/07 nhung nguon
                    # tra ve la bai thang 1). topic="news" + days=3 ep Tavily uu
                    # tien nguon tin tuc gan day, giam han nguy co lech ngu canh.
                    "topic": "news",
                    "days": 3,
                    "include_raw_content": include_raw_content,
                },
                timeout=20,
            )
            if resp.status_code == 429:
                _info = classify_and_log_429(resp, "TAVILY", f"K{key_idx+1}")
                tavily_key_manager.mark_key_error(
                    key_idx, 429, retry_after=_info["wait"], kind=_info["kind"]
                )
                continue  # thu key khac ngay, khong bo cuoc som

            resp.raise_for_status()
            data = resp.json()
            try:
                rpd_save_current("tavily")
            except Exception:
                pass
            results = []
            for r in data.get("results", []):
                # [FIX TPM v3 - GROQ] Mac dinh (include_raw_content=False) van giu
                # nguyen 800 ky tu/ket qua x max_results=3 (~2400 ky tu raw) de
                # tranh 429 TPM cua Groq free tier (12000 tokens/phut).
                # [GEMINI] Khi include_raw_content=True, uu tien raw_content (full
                # trang, da duoc Tavily lam sach HTML) thay vi content (snippet
                # tom tat ngan) — fallback ve content neu Tavily khong tra raw_content
                # cho nguon do (vd bi chan crawl). content_chars do caller quyet dinh.
                _text = ""
                if include_raw_content:
                    _text = (r.get("raw_content") or "").strip()
                if not _text:
                    _text = (r.get("content", "") or "").strip()
                results.append({
                    "title":   r.get("title", ""),
                    "url":     r.get("url", ""),
                    "content": _text if content_chars is None else _text[:content_chars],
                })
            print(f"[TAVILY] K{key_idx+1} search OK | query='{query[:50]}' | {len(results)} ket qua "
                  f"| depth={search_depth} raw={include_raw_content}")
            return results
        except requests.exceptions.RequestException as e:
            # Loi mang/timeout — khong phai loi cua key nay cu the, thu key khac
            # (hoac cung key o vong sau) thay vi bo cuoc ngay.
            print(f"[TAVILY] Loi mang: {type(e).__name__}: {e} — thu lai...")
            continue
        except Exception as e:
            print(f"[TAVILY] Loi search: {type(e).__name__}: {e}")
            return []

    print(f"[TAVILY] Da thu het {_max_attempts} key, van khong search duoc — tra ve rong.")
    return []


def _gather_news_data_for_gemini(title: str, current_timestamp=None) -> dict:
    """
    [GEMINI SANDBOX — BUOC 1: GOM DATA] Dung Tavily search de gom TRUOC toan bo
    tieu de + noi dung cac bai lien quan toi 1 tin, TRUOC KHI dua Gemini vao
    sandbox Code Execution (sandbox khong co Internet nen AI khong the tu search
    luc do — phai gom san du lieu roi "nhet" thang vao prompt).

    Chien luoc query:
      1. Thu voi title goc (cat 200 ky tu, dung dinh dang Tavily quen).
      2. Neu khong ra ket qua nao: thu lai voi ban rut gon (chi giu chu/so,
         bo dau cau/ky hieu) — tang co hoi khop tu khoa khi title co dau cau la.

    Tra ve dict:
      {
        "prelim_mode":   "grounded" | "title_only"   — co gom duoc du lieu hay khong
        "gathered_text": str   — noi dung da gom, dua thang vao prompt Gemini
        "sources":       [url, ...]
        "queries":       [query_da_thu, ...]
      }

    Khong bao gio raise — moi loi deu duoc nuot, tra ve prelim_mode="title_only"
    de call_gemini_priority() tu fallback cham diem chi bang title.
    """
    queries_tried = []
    try:
        q1 = (title or "").strip()[:200]
        if not q1:
            return {"prelim_mode": "title_only", "gathered_text": "", "sources": [], "queries": []}

        queries_tried.append(q1)
        # [GEMINI - AUTO FULL CONTENT, NHUNG DEPTH BASIC] Khac voi tool cua Groq
        # (TPM hep nen phai dat tran an toan), o day van bat include_raw_content=True
        # de Tavily tra ve noi dung FULL trang (da lam sach HTML) thay vi chi
        # snippet tom tat — giu do chinh xac cho Gemini cham diem. Nhung dung
        # search_depth="basic" (thay vi "advanced") vi "advanced" ton nhieu
        # Tavily credit hon va cham hon (Tavily phai lam them buoc rerank/
        # semantic) — "basic" nhe hon, tra ve nhanh hon, van du noi dung chinh
        # xac vi raw_content da la full trang goc roi, khong phu thuoc vao depth.
        # [AUTO] content_chars = GEMINI_GATHER_CONTENT_CHARS_CAP (mac dinh None
        # = KHONG cat, lay FULL noi dung tung nguon). Gemini TPM rat rong
        # (250k token/phut/key) nen uu tien full truoc; neu prompt qua lon dan
        # toi 429 TPM, call_gemini_priority() se tu dong giam dan noi dung
        # (10%/20%/30%...) qua _reduce_content_by_pct() thay vi cat cung tai day.
        results = call_tavily_search(
            q1, max_results=3,
            search_depth="basic", include_raw_content=True,
            content_chars=GEMINI_GATHER_CONTENT_CHARS_CAP,
        )

        if not results:
            # [FALLBACK QUERY] Rut gon: chi giu chu/so (bo dau cau/ky hieu la),
            # tang co hoi Tavily khop tu khoa neu title goc qua dai/nhieu dau cau.
            _simple_q = " ".join(re.findall(r"[A-Za-z0-9\u00C0-\u1EF9]+", title or ""))[:150]
            if _simple_q and _simple_q != q1:
                queries_tried.append(_simple_q)
                results = call_tavily_search(
                    _simple_q, max_results=3,
                    search_depth="basic", include_raw_content=True,
                    content_chars=GEMINI_GATHER_CONTENT_CHARS_CAP,
                )

        if not results:
            print(f"[GATHER] Tavily khong tim thay nguon nao cho: {title[:60]}...")
            return {"prelim_mode": "title_only", "gathered_text": "", "sources": [], "queries": queries_tried}

        parts   = []
        sources = []
        for i, r in enumerate(results, 1):
            _t = (r.get("title") or "").strip()
            _u = (r.get("url") or "").strip()
            _c = (r.get("content") or "").strip()
            if _u:
                sources.append(_u)
            parts.append(f"[SOURCE {i}] {_t}\nURL: {_u}\nCONTENT: {_c}")

        gathered_text = "\n\n".join(parts)
        print(f"[GATHER] Tavily gom duoc {len(results)} nguon ({len(gathered_text)} chars) "
              f"cho: {title[:60]}...")
        return {
            "prelim_mode":   "grounded",
            "gathered_text": gathered_text,
            "sources":       sources,
            "queries":       queries_tried,
        }
    except Exception as e:
        print(f"[GATHER] Loi gom du lieu qua Tavily: {type(e).__name__}: {e} — fallback title_only.")
        return {"prelim_mode": "title_only", "gathered_text": "", "sources": [], "queries": queries_tried}


# ═══════════════════════════════════════════════════════════════════════════
# [NANG CAP - GEMINI TU DO DUNG TOOL SEARCH, DONG BO VOI GROQ] Truoc day buoc
# gom du lieu (BUOC 1) cho Gemini hoan toan do PYTHON code quyet dinh: query
# co dinh (title goc, roi fallback rut gon), toi da 2 lan goi Tavily, khong co
# "tri tue" nao lua chon — Gemini chi nhan ket qua co san, khong tu tim.
#
# Gio chuyen sang giong HET co che cua Groq: cho chinh GEMINI (dung MODEL DU
# PHONG — "lite" — de KHONG ton quota RPD/RPM/TPM cua model CHINH vao viec tim
# kiem, danh rieng model chinh cho buoc cham diem quan trong hon) mot tool
# function-calling ten "search_news", va DE GEMINI TU QUYET DINH:
#   - Can search may lan (1 den MAX_GEMINI_SEARCH_HOPS, giong Groq co
#     MAX_TOOL_HOPS).
#   - Query nen viet the nao (co the tu dieu chinh/rut gon/doi huong neu lan
#     dau khong ra ket qua ung y).
#   - Khi nao thi dung (tra ve "DONE" thay vi tiep tuc goi tool).
#
# Ham nay TRA VE CUNG 1 SHAPE voi _gather_news_data_for_gemini() cu (dict co
# prelim_mode/gathered_text/sources/queries) nen noi goi (call_gemini_priority)
# KHONG can sua gi them — chi can doi ten ham goi o dong "_gather = ...".
# ═══════════════════════════════════════════════════════════════════════════

MAX_GEMINI_SEARCH_HOPS = int(os.environ.get("GEMINI_SEARCH_MAX_HOPS", "3"))

# [SDK] FunctionDeclaration cho tool search_news cua Gemini — cung muc dich
# voi _GROQ_SEARCH_TOOL o tren nhung viet theo dinh dang google-genai SDK
# (_genai_types.FunctionDeclaration + JSON schema kieu OpenAPI subset).
def _build_gemini_search_tool():
    return _genai_types.Tool(function_declarations=[
        _genai_types.FunctionDeclaration(
            name="search_news",
            description=(
                "Search the web for a news article. Returns up to 3 results, "
                "each with title, url, and (near) full article content. Call "
                "this 1-3 times with different queries if the first attempt "
                "does not surface a clearly matching source."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {
                        "type": "STRING",
                        "description": "Search query — usually the article title, "
                                        "or a refined/shortened version of it.",
                    },
                },
                "required": ["query"],
            },
        )
    ])


_GEMINI_SEARCH_SYSTEM_INSTRUCTION = (
    "You are a news research scout. You are given a news TITLE that needs to be "
    "matched to its full source article for later analysis.\n"
    "Use the search_news tool (1 to 3 times) to find the source article that "
    "matches this exact title as closely as possible. If your first query "
    "does not return a clearly matching result, try a refined or shortened "
    "query. Prioritize the most recent, most closely matching result.\n"
    "Once you believe you have found the right source (or you are confident "
    "no matching source exists after trying), reply with the single word "
    "DONE and nothing else — do not call any more tools, do not explain, do "
    "not output JSON."
)


def _gemini_gather_via_search_tool(title: str, current_timestamp=None) -> dict:
    """
    [AUTO - Gemini tu do dung tool Tavily, giong Groq] Thay the cho co che
    query co dinh cua _gather_news_data_for_gemini(): dung MODEL DU PHONG
    (key_manager_fallback / GEMINI_MODEL_FALLBACK) qua function-calling de
    chinh Gemini tu quyet dinh can search bao nhieu lan, query gi, va khi nao
    dung — dong bo hoan toan voi trai nghiem "tool tu do" cua Groq.

    [AUTO KEY-ROTATION on AUTH ERROR] Neu key dang dung bi loi auth/permission
    (403 PERMISSION_DENIED, 401 unauthenticated, api key invalid...) o BAT KY
    hop nao trong vong lap tool-calling, KHONG bo cuoc fallback title_only
    ngay — thay vao do loai key do khoi vong xoay hom nay (blacklist 24h) va
    TU DONG xoay sang key du phong khac de tiep tuc search, giu nguyen cac
    nguon/queries da gom duoc tu key truoc do (khong mat cong). Chi that su
    fallback title_only khi da thu HET tat ca key du phong ma van loi, hoac
    loi khac KHONG PHAI auth (network, SDK glitch...) — cac loi do retry key
    khac cung khong giup ich nen giu nguyen hanh vi dung ngay nhu truoc.

    An toan: bat ky loi/exception nao (het key du phong, SDK loi, khong tim
    thay nguon...) deu duoc nuot va tra ve {"prelim_mode": "title_only", ...}
    — GIONG HET fallback cua ham cu — de call_gemini_priority() luon nhan
    duoc 1 dict hop le, khong bao gio raise len tren.
    """
    queries_tried: list   = []
    sources_collected: list = []   # list[{"title","url","content"}] — gom don qua NHIEU key neu can
    seen_urls = set()

    if not _GENAI_SDK_AVAILABLE or key_manager_fallback is None or not GEMINI_API_KEYS:
        return {"prelim_mode": "title_only", "gathered_text": "", "sources": [], "queries": []}

    # [AUTO KEY-ROTATION] So lan thu toi da = so key du phong hien co (khong lap vo han).
    _max_key_attempts = max(key_manager_fallback.n, 1)

    for _key_attempt in range(_max_key_attempts):
        try:
            api_key, key_idx = key_manager_fallback.acquire_next()
        except RuntimeError:
            print("[GEMINI-SEARCH] Het key model du phong (RPD) — bo qua tim kiem, dung title_only.")
            break
        except Exception as e:
            print(f"[GEMINI-SEARCH] Loi acquire key du phong: {e} — dung title_only.")
            break

        try:
            _tool = _build_gemini_search_tool()
            contents = [
                _genai_types.Content(role="user", parts=[_genai_types.Part(text=(
                    f"{_GEMINI_SEARCH_SYSTEM_INSTRUCTION}\n\nTITLE: {title}"
                ))])
            ]
            _client = _build_genai_client(api_key)

            for hop in range(MAX_GEMINI_SEARCH_HOPS + 1):
                _force_final = (hop >= MAX_GEMINI_SEARCH_HOPS)
                if _force_final:
                    # [FORCE STOP] Het luot search cho phep — tat tool, ep tra text
                    # (se la "DONE" hoac bi bo qua, khong quan trong vi minh chi can
                    # cac ket qua tool DA thu thap duoc qua cac hop truoc do).
                    _cfg = _genai_types.GenerateContentConfig(
                        temperature=0.3,
                        max_output_tokens=256,
                        tool_config=_genai_types.ToolConfig(
                            function_calling_config=_genai_types.FunctionCallingConfig(mode="NONE")
                        ),
                    )
                else:
                    _cfg = _genai_types.GenerateContentConfig(
                        temperature=0.3,
                        max_output_tokens=512,
                        tools=[_tool],
                        tool_config=_genai_types.ToolConfig(
                            function_calling_config=_genai_types.FunctionCallingConfig(mode="AUTO")
                        ),
                    )

                _resp = _client.models.generate_content(
                    model=GEMINI_MODEL_FALLBACK, contents=contents, config=_cfg,
                )
                _cand = _resp.candidates[0] if getattr(_resp, "candidates", None) else None
                if not _cand or not _cand.content or not _cand.content.parts:
                    break

                _fn_calls = [p.function_call for p in _cand.content.parts
                             if getattr(p, "function_call", None) is not None]

                if not _fn_calls:
                    # Gemini da tra loi text (thuong la "DONE") -> dung vong lap.
                    break

                contents.append(_cand.content)   # luot "model" (chua function_call)
                _response_parts = []
                for fc in _fn_calls:
                    _query = str((fc.args or {}).get("query", title))[:200]
                    queries_tried.append(_query)
                    # [AUTO FULL-CONTENT] Giong tinh than da ap dung cho Gemini/Groq:
                    # content_chars=None -> lay FULL noi dung, khong cat truoc.
                    _results = call_tavily_search(
                        _query, max_results=3,
                        search_depth="basic", include_raw_content=True,
                        content_chars=None,
                    )
                    for r in _results:
                        _u = (r.get("url") or "").strip()
                        if _u and _u not in seen_urls:
                            seen_urls.add(_u)
                            sources_collected.append(r)
                    _response_parts.append(_genai_types.Part.from_function_response(
                        name=fc.name,
                        response={"results": _results if _results else "No results found."},
                    ))
                contents.append(_genai_types.Content(role="user", parts=_response_parts))

                if _force_final:
                    break

            # Het vong hop KHONG loi -> hoan tat voi key nay, khong can xoay key nua.
            break

        except Exception as e:
            _err_str  = str(e).lower()
            _err_name = type(e).__name__.lower()
            # [PHAN LOAI AUTH ERROR] Nhan dien key bi tu choi quyen truy cap/sai key
            # (403 PERMISSION_DENIED, 401 unauthenticated, api key invalid...) —
            # day la loi CUA KEY, xoay key khac se giai quyet duoc, khac voi loi
            # mang/SDK glitch chung chung (retry key khac khong giup ich).
            _is_auth_err = (
                any(kw in _err_str for kw in (
                    "403", "permission_denied", "permission denied",
                    "401", "unauthenticated", "unauthorized",
                    "api_key_invalid", "invalid api key", "api key not valid",
                ))
                or any(kw in _err_name for kw in (
                    "permissiondenied", "unauthenticated", "authenticationerror",
                ))
            )

            # [PROXY-AWARE] FAILED_PRECONDITION (400) "User location is not supported"
            # qua CF Worker proxy: loi TAM THOI cua PROXY (IP CF thay doi / CF gap su co),
            # KHONG phai loi vinh vien cua key — xoay key khac de thu lai (moi key
            # dung connection moi qua CF co the ra IP khac). Nhat quan voi call_gemini_sdk.
            _is_location_precondition = (
                "failed_precondition" in _err_str
                or "user location is not supported" in _err_str
                or "location is not supported for the api" in _err_str
            )
            _has_proxy = bool(GEMINI_PROXY_URL) and IS_CLOUD

            if _is_location_precondition and _has_proxy and _key_attempt < _max_key_attempts - 1:
                # Qua proxy: xoay key de thu lai (khong set global block)
                print(f"[GEMINI-SEARCH] K{key_idx+1} LOCATION BLOCK qua proxy "
                      f"— co the CF gap su co tam thoi, xoay sang key tiep theo "
                      f"({_key_attempt+1}/{_max_key_attempts})...")
                _interruptible_sleep(3)
                continue

            if _is_auth_err and _key_attempt < _max_key_attempts - 1:
                # Loai key nay khoi vong xoay hom nay (giong _auth_blacklist o
                # call_gemini_priority) roi xoay sang key du phong khac —
                # KHONG mat cac nguon/queries da gom duoc tu key truoc do.
                try:
                    key_manager_fallback.limiters[key_idx].last_call_time = time.time() + 86400
                except Exception:
                    pass
                print(f"[GEMINI-SEARCH] K{key_idx+1} loi AUTH/PERMISSION ({type(e).__name__}: "
                      f"{str(e)[:150]}) — loai key nay, xoay sang key du phong khac "
                      f"({_key_attempt+1}/{_max_key_attempts})...")
                continue   # thu voi key tiep theo (giu nguyen sources_collected/queries_tried)

            # Loi khac (khong phai auth/location), hoac da het key de xoay —
            # dung lai voi nhung gi da gom duoc, giu nguyen hanh vi cu.
            print(f"[GEMINI-SEARCH] Loi trong vong lap tool-calling: {type(e).__name__}: {e} "
                  f"— dung voi {len(sources_collected)} nguon da gom duoc (neu co).")
            break

    if not sources_collected:
        print(f"[GEMINI-SEARCH] Gemini (du phong) khong tim thay nguon nao "
              f"(qua {len(queries_tried)} lan search) cho: {title[:60]}...")
        return {"prelim_mode": "title_only", "gathered_text": "", "sources": [], "queries": queries_tried}

    parts, sources = [], []
    for i, r in enumerate(sources_collected[:5], 1):
        _t = (r.get("title") or "").strip()
        _u = (r.get("url") or "").strip()
        _c = (r.get("content") or "").strip()
        if _u:
            sources.append(_u)
        parts.append(f"[SOURCE {i}] {_t}\nURL: {_u}\nCONTENT: {_c}")

    gathered_text = "\n\n".join(parts)
    print(f"[GEMINI-SEARCH] Gemini (du phong) tu tim duoc {len(sources_collected)} nguon "
          f"({len(gathered_text)} chars) qua {len(queries_tried)} lan search cho: {title[:60]}...")
    return {
        "prelim_mode":   "grounded",
        "gathered_text": gathered_text,
        "sources":       sources,
        "queries":       queries_tried,
    }


# --- [GROQ] JSON schema tool cho model tu goi search khi can noi dung bai bao ---
_GROQ_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search_news",
        "description": (
            "Search the web for the full content of a news article, given its title. "
            "Use this to find the original article, quotes, exact numbers (CPI/NFP/Fed "
            "statements), and context needed to score XAU/USD gold impact. Can be called "
            "multiple times with refined queries if the first search doesn't find the article."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query, e.g. the news title or a refined version of it.",
                }
            },
            "required": ["query"],
        },
    },
}

_GROQ_SYSTEM_INSTRUCTION = (
    "You are an Elite XAU/USD Gold Trading Intelligence System. You do NOT have built-in "
    "web search — you MUST call the `search_news` tool to research a news title before "
    "scoring it. Your role: (1) classify whether news impacts XAU/USD gold, (2) score its "
    "directional impact precisely, (3) weight recency.\n\n"
    "=== RESEARCH PROTOCOL (MANDATORY) ===\n"
    "Step 1: Call search_news with the exact title (or a shortened key-phrase version) to "
    "find the original article.\n"
    "Step 2: If results don't clearly match, call search_news again with a refined query "
    "(different keywords, add context like ticker/date).\n"
    "Step 3: If after 2-3 searches nothing relevant is found, proceed with title-only "
    "analysis and flag [TITLE_ONLY_ANALYSIS] in your reasoning.\n"
    "Step 4: Once you have enough information (or exhausted search attempts), respond with "
    "ONLY the final JSON — do not call any more tools.\n\n"
    "=== SCORING FRAMEWORK (0.0 to 10.0) ===\n"
    "10.0 = Extreme bullish emergency (war outbreak, Fed emergency rate cut, systemic crisis)\n"
    "8.5-9.9 = Strong Buy: surprise dovish Fed pivot, massive risk-off surge, geopolitical shock\n"
    "7.0-8.4 = Mild-Strong Buy: softer-than-expected CPI/jobs, falling US yields, USD weakness\n"
    "5.6-6.9 = Mild Buy: slightly dovish tone, modest USD dip, mixed but leaning bullish\n"
    "5.0 = EXACT NEUTRAL — use for news with NO impact on XAU/USD (sports, entertainment, "
    "crypto-only, local politics with zero macro relevance, company earnings unrelated to "
    "gold/USD, data perfectly in-line and already priced in). Score 5.5 means slight bullish "
    "lean — do NOT use 5.5 for zero-impact news.\n"
    "4.5-5.4 = Neutral/Noise: vague or unclear impact, data broadly in-line — DEFAULT 5.0 if unclear\n"
    "3.1-4.4 = Mild Sell: slightly hawkish Fed tone, modest USD strength\n"
    "1.5-3.0 = Strong Sell: hot CPI/NFP surprise, aggressive hawkish Fed, DXY spike\n"
    "0.0-1.4 = Extreme Sell: emergency rate hike, historic USD rally, risk-on shift\n\n"
    "CRITICAL OUTPUT FORMAT — when you are done researching, output ONLY one raw JSON "
    "object, NO markdown fences, NO explanation text:\n"
    'Exact format: {"diem": float, "summary": "str", "content": "str"}\n'
    "(1) diem: precise float 0.0-10.0, one decimal.\n"
    "(2) summary: Vietnamese NO ACCENT, max 10 words, actionable trading signal.\n"
    "(3) content: READ AND ANALYZE THE FULL search result content (do not skip parts) "
    "to determine your score, but the content field you OUTPUT here must be a SHORT, "
    "CONCISE summary of the key numbers/quotes/reasoning that justify your score — "
    "target 300-600 characters, hard max 800 characters. Do not paste large chunks of "
    "the raw article; extract only the few numbers/facts that matter "
    "(empty string only if truly nothing was found).\n\n"
    "=== RECENCY VERIFICATION (MANDATORY — prevents mixing up old/unrelated events) ===\n"
    "The user message tells you TODAY'S DATE. search_news (Tavily) is a plain keyword "
    "search WITHOUT native recency grounding — it can return an old or unrelated article "
    "that merely shares similar words (e.g. a title about this month's NFP can match a "
    "result actually discussing a DIFFERENT month's release, or a stale article about a "
    "price level from an earlier date). Before using ANY number, quote, or price level "
    "from a search result:\n"
    "  a) Check whether the result's own content plausibly refers to the SAME event/date "
    "as the title (same data release, same week, same price regime). If a result's date, "
    "figures, or narrative clearly belong to a different month/quarter than today's date, "
    "or contradict each other, that result is STALE/MISMATCHED — do NOT use its specific "
    "numbers, and do NOT blend it with genuinely matching results.\n"
    "  b) If two results disagree by more than plausible normal drift (e.g. very different "
    "price levels for the same instrument, or data figures that don't match the current "
    "cycle), prefer neither for the disputed number — describe the DIRECTION/impact "
    "qualitatively instead of inventing a merged figure.\n"
    "  c) If ALL results look stale/mismatched after your search attempts, treat this as "
    "if search failed: fall back to title-only analysis and flag [TITLE_ONLY_ANALYSIS] — "
    "safer than a confident-sounding but wrong number.\n"
    "  d) Never silently combine facts from two unrelated articles into one narrative just "
    "because both mention gold/Fed — verify they describe the same event first."
)


_groq_item_lock     = _threading.Lock()
_groq_last_item_ts  = 0.0

# [AN TOAN TPM v3] Sliding window (60s) ghi token THUC TE (usage.total_tokens
# tu response Groq) da tieu, tinh tren TOAN HE THONG (khong phan biet key).
# Bo sung cho _groq_item_throttle (chi dem SO TIN) vi 1 tin co the ton token
# rat khac nhau tuy so hop tool-call thuc te xay ra — dem tin khong phan anh
# dung tai nguyen da dung, dem token moi la thuoc do chinh xac nhat.
_groq_tpm_window     = deque()   # list[(timestamp, tokens)]
_groq_tpm_lock       = _threading.Lock()

# [SMART THROTTLE v4] Trang thai "auto cham thong minh" — tu dong noi/siet
# toc do goi Groq dua tren lich su thanh cong/429 GAN NHAT, KHONG can can
# thiep tay. Trực giac: chay muot lien tuc -> tin la an toan, tang toc dan
# (toi da GROQ_ADAPTIVE_MAX x cham so voi baseline); vua dinh 429 -> giam toc
# NGAY LAP TUC (nhan doi khoang cach), roi phai co GROQ_ADAPTIVE_RECOVER_STREAK
# lan lien tiep thanh cong moi duoc noi long tro lai 1 nac.
_groq_adaptive_lock       = _threading.Lock()
_groq_adaptive_multiplier = 1.0     # 1.0 = toc do baseline (nhanh nhat cho phep)
_groq_success_streak      = 0       # so tin thanh cong lien tiep tu lan 429 gan nhat


def _groq_record_tokens(tokens_used: int):
    """Ghi nhan so token thuc te (usage.total_tokens) cua 1 lan goi Groq API."""
    if not tokens_used or tokens_used <= 0:
        return
    with _groq_tpm_lock:
        _groq_tpm_window.append((time.time(), tokens_used))


def _groq_current_tpm() -> int:
    """Tong token da tieu trong 60s gan nhat (sliding window)."""
    now = time.time()
    with _groq_tpm_lock:
        while _groq_tpm_window and (now - _groq_tpm_window[0][0]) >= 60:
            _groq_tpm_window.popleft()
        return sum(t for _, t in _groq_tpm_window)


def _groq_note_429(kind: str = "tpm"):
    """
    [SMART THROTTLE v4] Goi ngay khi Groq tra ve 429 (bat ke tpm/rpm/rpd).
    Nhan doi multiplier hien tai (cap tai GROQ_ADAPTIVE_MAX) va reset chuoi
    thanh cong ve 0 — nghia la tu tin sau se phai "tra gia" du
    GROQ_ADAPTIVE_RECOVER_STREAK lan OK lien tiep moi duoc tang toc tro lai.
    """
    global _groq_adaptive_multiplier, _groq_success_streak
    with _groq_adaptive_lock:
        old = _groq_adaptive_multiplier
        _groq_adaptive_multiplier = min(
            GROQ_ADAPTIVE_MAX, max(1.0, old) * GROQ_ADAPTIVE_BACKOFF_MULT
        )
        _groq_success_streak = 0
        print(f"[GROQ-SMART] 429 [{kind}] phat hien — giam toc tu dong: "
              f"x{old:.2f} -> x{_groq_adaptive_multiplier:.2f} "
              f"(can {GROQ_ADAPTIVE_RECOVER_STREAK} tin OK lien tiep de noi long).")


def _groq_note_success():
    """
    [SMART THROTTLE v4] Goi ngay sau khi 1 tin duoc Groq cham THANH CONG
    (khong 429). Sau du GROQ_ADAPTIVE_RECOVER_STREAK lan OK lien tiep, giam
    dan multiplier 1 nac (chia can bac 2 cua backoff-mult, khong tra ve 1.0
    ngay lap tuc de tranh dao pha lien tuc gan bien 429).
    """
    global _groq_adaptive_multiplier, _groq_success_streak
    with _groq_adaptive_lock:
        if _groq_adaptive_multiplier <= 1.0:
            _groq_success_streak = 0
            return
        _groq_success_streak += 1
        if _groq_success_streak >= GROQ_ADAPTIVE_RECOVER_STREAK:
            old = _groq_adaptive_multiplier
            # Giam nhanh hon: chia doi moi RECOVER_STREAK tin OK (truoc: chia can bac 2)
            # voi RECOVER_STREAK=1 va BACKOFF_MULT=2.0: x2.0->x1.0 chi can 1 tin OK
            step = max(GROQ_ADAPTIVE_BACKOFF_MULT, 1.5)
            _groq_adaptive_multiplier = max(1.0, old / step)
            _groq_success_streak = 0
            print(f"[GROQ-SMART] {GROQ_ADAPTIVE_RECOVER_STREAK} tin OK — "
                  f"tang toc tro lai: x{old:.2f} -> x{_groq_adaptive_multiplier:.2f}")


def _groq_item_throttle():
    """
    [AN TOAN TPM v4 — SMART THROTTLE] Cong thu ngoai cung, ap dung TRUOC KHI
    xu ly 1 tin bang Groq. Gom 2 lop bao ve doc lap, ca hai deu phai "xanh"
    moi duoc chay tiep:

      1. Gioi han SO TIN/phut (GROQ_ITEMS_PER_MINUTE lam baseline) NHAN VOI
         he so _groq_adaptive_multiplier (xem _groq_note_429/_groq_note_success)
         — day la phan "auto cham thong minh": khoang cach thuc te tu co dan
         theo tinh hinh 429 gan nhat thay vi co dinh cung nhac.
      2. Gioi han TOKEN THUC TE/phut (GROQ_TPM_SOFT_BUDGET, duoi tran that su
         cua model) — dua tren _groq_tpm_window duoc _groq_record_tokens()
         cap nhat sau MOI lan goi Groq API (xem call_groq). Day la lop chinh
         xac hon vi 1 tin co the ton 1 hop (~2k token) hoac 4 hop (~14k token)
         tuy do dai bai bao/so lan search — dem theo TOKEN THUC nhay cam voi
         tai nguyen thuc te hon la dem theo SO TIN co dinh.

    Single-thread trong vong quet chinh nen lock chi de phong ngua, khong
    can thiet cho hieu nang.
    """
    global _groq_last_item_ts
    with _groq_adaptive_lock:
        _mult = _groq_adaptive_multiplier
    _effective_interval = GROQ_ITEM_INTERVAL * _mult

    with _groq_item_lock:
        now  = time.time()
        wait = (_groq_last_item_ts + _effective_interval) - now
        if wait > 0:
            _tag = f" [SMART x{_mult:.2f}]" if _mult > 1.01 else ""
            print(f"[GROQ-THROTTLE]{_tag} Cho {wait:.1f}s de giu toi da "
                  f"{GROQ_ITEMS_PER_MINUTE / max(_mult, 1.0):.2f} tin/phut (an toan TPM)...")
            _interruptible_sleep(wait)
        _groq_last_item_ts = time.time()

    # Lop 2: cho neu token da tieu trong 60s gan nhat vuot soft budget.
    while True:
        used = _groq_current_tpm()
        if used < GROQ_TPM_SOFT_BUDGET:
            break
        with _groq_tpm_lock:
            oldest_ts = _groq_tpm_window[0][0] if _groq_tpm_window else time.time()
        wait = max(1.0, 60.0 - (time.time() - oldest_ts) + 1.0)
        print(f"[GROQ-THROTTLE] TPM soft-budget day ({used:.0f}/{GROQ_TPM_SOFT_BUDGET:.0f} "
              f"trong 60s) — cho {wait:.0f}s de token cu het han...")
        _interruptible_sleep(wait)


def call_groq(title, content, fetch_mode, db=None, current_timestamp=None, cached_gather=None):
    """
    [GROQ] Goi model llama-3.3-70b-versatile tren Groq voi tool-calling thu cong
    (Groq/OpenAI-compatible API khong co grounding san, phai tu lam vong lap
    tool_calls -> chay Tavily -> feed ket qua lai cho model).

    Cung return contract voi call_gemini_priority(): json string
    {"diem":..., "summary":..., "fetch_mode_actual":..., "grounded_content":...,
     "grounded_sources":..., "grounded_queries":...} hoac None neu that bai/het key.

    KHONG raise ra ngoai — moi loi deu duoc nuot, tra None de router (call_ai_priority)
    tu dong fallback sang Gemini.

    [AN TOAN TPM v2] Goi _groq_item_throttle() dau tien — gioi han toi da
    GROQ_ITEMS_PER_MINUTE tin/phut cho ca he thong, tranh dam lien tuc nhieu
    tin lien tiep lam tran TPM=12000/key/phut cua Groq (xem chi tiet trong
    docstring cua _groq_item_throttle()).
    """
    if not GROQ_ENABLED or groq_key_manager is None:
        return None
    if not title or len(title) < 10:
        return None

    # [2-PHASE ARCHITECTURE]
    # SEARCHER = groq_key_manager_fallback (GROQ_FALLBACK_MODEL) -> Tavily search, FULL content
    # SCORER   = groq_key_manager          (gpt-oss-120b, 8k TPM)   -> JSON scoring only (khong tool)
    # Neu SEARCHER het RPD -> SCORER tu search+score (unified, tool-calling nhu cu)
    # Neu SCORER het RPD   -> SEARCHER tu score sau khi search
    # Neu ca 2 het RPD     -> return None -> Gemini
    _searcher_mgr   = groq_key_manager_fallback
    _scorer_mgr     = groq_key_manager
    _searcher_model = GROQ_FALLBACK_MODEL   # mac dinh: llama-3.1-8b-instant
    _scorer_model   = GROQ_MODEL            # gpt-oss-120b

    _searcher_ok = (_searcher_mgr is not None and not _searcher_mgr.all_rpd_exhausted())
    _scorer_ok   = not _scorer_mgr.all_rpd_exhausted()

    if not _searcher_ok and not _scorer_ok:
        print(f"[GROQ] Ca SEARCHER ({_searcher_model}) va SCORER ({_scorer_model}) het RPD — tra None.")
        return None

    # [UNIFIED FALLBACK] khi SEARCHER het RPD hoac 2-phase that bai:
    # 1 model tu search+score (tool-calling, nhu behavior cu)
    _active_model       = _scorer_model if _scorer_ok else _searcher_model
    _active_key_mgr     = _scorer_mgr   if _scorer_ok else _searcher_mgr
    _active_content_cap = None  # FULL
    _active_tpm_budget  = GROQ_TPM_SOFT_BUDGET if _scorer_ok else GROQ_FALLBACK_TPM_SOFT_BUDGET

    _groq_item_throttle()

    context_block = ""
    if db is not None and current_timestamp is not None:
        context_block = build_context_from_db(db, current_timestamp, news_title=title)

    # [FIX NGAO/HALLUCINATION] Truoc day user_msg KHONG co ngay thang gi ca,
    # nen model khong co moc de biet Tavily tra ve nguon THUC SU khop voi tin
    # hom nay hay la mot bai cu/khac thang bi keyword-match nham. Them ngay
    # gio hien tai (VN) ro rang de model tu doi chieu (xem RECENCY VERIFICATION
    # trong _GROQ_SYSTEM_INSTRUCTION).
    _now_vn = datetime.fromtimestamp(
        current_timestamp if current_timestamp else time.time(), tz=_VN_TZ
    )
    _today_str = _now_vn.strftime("%Y-%m-%d (%A) %H:%M VN")

    user_msg = (
        f"[NEWS TO RESEARCH, CLASSIFY AND SCORE — XAU/USD GOLD IMPACT]\n"
        f"TODAY'S DATE: {_today_str}\n"
        f"Title: {title}\n"
        f"{context_block}\n\n"
        f"Call search_news to research this title, then output ONLY the final JSON "
        f'{{\"diem\": float, \"summary\": \"str\", \"content\": \"str\"}}\n'
        f"Remember: verify each search result's date/content actually matches this "
        f"title's event before using its numbers (see RECENCY VERIFICATION rule)."
    )

    # [FIX 413] base_messages CHI gom system + user va KHONG BAO GIO bi doi.
    # Truoc day "messages" duoc tao 1 LAN duy nhat ben ngoai vong lap retry, nen
    # moi lan doi key (429) hoac moi vong tool-hop, tool_call/tool_result cu
    # cong don mai vao "messages" xuyen suot CA 15 lan retry. Payload phinh to
    # dan toi vuot gioi han Groq -> 413 Payload Too Large, va vi "messages"
    # khong duoc don nen cac lan thu sau van 413 lien tuc, dot sach key ma
    # khong xu ly duoc tin nao (dung xay ra trong log thuc te).
    base_messages = [
        {"role": "system", "content": _GROQ_SYSTEM_INSTRUCTION},
        {"role": "user", "content": user_msg},
    ]

    _n_keys      = len(_active_key_mgr.keys)
    MAX_RETRIES  = min(max(_n_keys * 3, 6), 20)
    MAX_TOOL_HOPS = 2   # hop1=search_news (required), hop2=force_final JSON ngay (chi 1 lan search)
    # [FIX 413 + FIX TPM] Nguong kich thuoc payload (uoc luong theo so ky tu JSON).
    # Giam tu 45000 -> 24000 ky tu (~6k token) de 1 request KHONG chiem gan het
    # ca budget 12000 TPM/key/phut chi trong 1 lan goi (thuc te da thay request
    # xin toi 7700-9300 token/lan, gan sat tran TPM, khien 3 key deu 429 lien
    # tiep trong vong vai giay). Nguong thap hon giup nhieu request lot qua hon
    # trong cung 1 cua so phut, giam tan suat dinh 429.
    # [FIX TPM v2] Giam tiep 24000 -> 14000 ky tu (~3.5k token). Ket hop voi
    # max_tokens completion giam xuong 1024 (xem duoi), tong request+response
    # uoc con ~4.5k token/lan thay vi 9-10k nhu log thuc te — de lot qua nhieu
    # request hon trong cung 12000 TPM/key/phut, giam han tan suat dinh 429 TPM.
    _MAX_PAYLOAD_CHARS = 14000
    _MAX_413_RETRY_PER_KEY = 2   # so lan thu cat-va-gui-lai voi CUNG 1 key khi gap 413

    def _trim_messages_if_too_big(msgs):
        """
        [FIX 413/TPM] Cat bot noi dung tool cu nhat neu tong payload uoc luong
        vuot _MAX_PAYLOAD_CHARS. Luon giu nguyen 2 message dau (system + user),
        chi giu lai TOI DA 1 cap tool_call/tool_result GAN NHAT (truoc la 2 cap),
        va cat ngan noi dung tool message neu van con qua dai.
        """
        try:
            _size = len(json.dumps(msgs, ensure_ascii=False))
        except Exception:
            return msgs
        if _size <= _MAX_PAYLOAD_CHARS:
            return msgs
        _trimmed = msgs[:2]                       # system + user luon giu
        _rest    = msgs[2:][-2:]                   # toi da 1 cap gan nhat (tool_call + tool_result)
        for m in _rest:
            if m.get("role") == "tool" and len(m.get("content", "")) > 1000:
                m = dict(m)
                m["content"] = m["content"][:1000] + "...[cat bot do payload qua dai]"
            _trimmed.append(m)
        return _trimmed

    searched_queries = []
    searched_sources  = []

    # [AUTO FULL-CONTENT + GIAM DAN KHI TPM - GROQ] Mac dinh FULL tuyet doi
    # (_groq_content_chars=None, GIONG Gemini — Groq nay da co TPM 30k/phut du
    # rong), CHI giam dan (10%/20%/30%...) khi THAT SU gap 429 tpm/rpm hoac 413
    # Payload Too Large — thay vi cat truoc mot muc co dinh tu dau.
    # [PHAM VI: 1 TIN = 1 VONG DOC LAP] Cac bien giam dan ben duoi (_groq_
    # content_chars/_groq_reduction_pct/_groq_last_content_len) la BIEN LOCAL
    # cua ham call_groq() — moi lan ham nay duoc goi (= moi 1 tin moi can cham)
    # deu duoc KHOI TAO LAI TU DAU ve FULL, khong ke thua muc da giam cua tin
    # truoc do. Trong 1 vong (1 tin), viec giam la XUYEN SUOT qua cac attempt/
    # key khac nhau CUA CHINH TIN DO (vi day la trieu chung noi dung/payload
    # cua rieng tin nay dang qua tai, khong phai loi cua 1 key) — nhung khi
    # ham return va tin KE TIEP goi lai call_groq(), moi thu tu dong ve lai
    # FULL vi day la 1 lan goi ham hoan toan moi (khong co bien global/class
    # nao luu lai % giam giua cac tin voi nhau).
    # _groq_last_content_len: do dai THUC TE cua noi dung search gan nhat (cap
    # nhat sau moi lan goi search_news) — dung lam moc "100%" de tinh % giam
    # ngay ca khi dang o che do full (content_chars=None, khong co con so co
    # dinh de nhan %).
    _groq_content_chars    = None  # FULL mac dinh (ca searcher lan unified deu dung full)
    _groq_content_min      = 400
    _groq_reduction_pct    = 0
    _groq_last_content_len = 20000

    def _groq_shrink_content(reason: str):
        nonlocal _groq_content_chars, _groq_reduction_pct
        if _groq_reduction_pct < TPM_AUTO_REDUCE_MAX_PCT:
            _groq_reduction_pct = min(_groq_reduction_pct + TPM_AUTO_REDUCE_STEP_PCT, TPM_AUTO_REDUCE_MAX_PCT)
            _base = _groq_last_content_len
            _new_val = max(_groq_content_min, int(_base * (1 - _groq_reduction_pct / 100.0)))
            print(f"[GROQ][AUTO-REDUCE] {reason} — giam noi dung search: "
                  f"{_groq_content_chars if _groq_content_chars else 'FULL'} -> "
                  f"{_new_val} chars/nguon (-{_groq_reduction_pct}%)")
            _groq_content_chars = _new_val

    searched_sources: list = []
    searched_queries: list = []

    # ========================================================================
    # PHASE 1: SEARCH — GROQ_FALLBACK_MODEL goi Tavily tool, lay FULL content
    # [FIX 503-HANDOFF] Neu co cached_gather (cloud da gather o Buoc 1 truoc khi
    # bi 503) -> skip Phase 1, dung thang data da co san vao _phase1_content_text.
    # Phase 2 scorer (gpt-oss-120b) nhan text nay nhu binh thuong — khong biet
    # sự khác biệt, scorer chi can plain text la chay tot.
    # ========================================================================
    _phase1_messages      = None   # messages sau khi search xong (tool_call + tool_result)
    _phase1_content_text  = ""     # plain text content cho scorer (cross-model safe)

    if cached_gather and cached_gather.get("gathered_text"):
        # [CACHE PATH] Bo qua Phase 1 search
        _gt = cached_gather["gathered_text"]
        # Cap tai 12000c (~3k tok) de an toan TPM scorer (gpt-oss-120b)
        _phase1_content_text = _gt[:12000]
        _phase1_messages = True   # sentinel: non-None -> Phase 2 se chay
        searched_sources.extend(cached_gather.get("grounded_sources") or [])
        searched_queries.extend(cached_gather.get("grounded_queries") or [title[:50]])
        print(f"[GROQ] Dung cached_gather ({len(_gt)}c tu 503-handoff) "
              f"| skip Phase 1, chi chay Phase 2 scorer")
    elif _searcher_ok:
        for _s_attempt in range(min(len(_searcher_mgr.keys) * 2, 12)):
            if _shutdown_requested:
                return None
            try:
                _s_key, _s_idx = _searcher_mgr.acquire_next()
            except RuntimeError:
                print(f"[GROQ-SEARCH] {_searcher_model} het tat ca key — bo qua Phase 1.")
                break
            _s_msgs = list(base_messages)
            _s_msgs = _trim_messages_if_too_big(_s_msgs)
            _s_payload = {
                "model"      : _searcher_model,
                "messages"   : _s_msgs,
                "temperature": 0.3,
                "max_tokens" : 512,
                "tools"      : [_GROQ_SEARCH_TOOL],
                "tool_choice": "auto",
            }
            try:
                _s_resp = requests.post(
                    f"{GROQ_API_BASE}/chat/completions",
                    headers={"Authorization": f"Bearer {_s_key}",
                             "Content-Type": "application/json"},
                    json=_s_payload, timeout=60,
                )
                if _s_resp.status_code == 429:
                    _si = classify_and_log_429(_s_resp, "GROQ-SEARCH", f"K{_s_idx+1}")
                    _searcher_mgr.mark_key_error(_s_idx, 429,
                                                 retry_after=_si["wait"], kind=_si["kind"])
                    try: _groq_note_429(_si.get("kind", "unknown"))
                    except Exception: pass
                    _groq_shrink_content(f"429 {_si['kind']}")
                    continue
                if _s_resp.status_code >= 400:
                    print(f"[GROQ-SEARCH] K{_s_idx+1} loi {_s_resp.status_code} — thu key khac.")
                    continue
                _s_resp.raise_for_status()
                _s_data = _s_resp.json()
                try:
                    _groq_record_tokens(int(_s_data.get("usage", {}).get("total_tokens", 0) or 0))
                except Exception:
                    pass
                _s_msg       = _s_data["choices"][0]["message"]
                _s_toolcalls = _s_msg.get("tool_calls") or []
                if _s_toolcalls:
                    # Execute Tavily, append tool_call + tool_result
                    _s_msgs.append(_s_msg)
                    # [FIX - CHONG MODEL YEU GOI TOOL LAP LAI] Mot so model nho/yeu
                    # (vd llama-3.1-8b-instant) thinh thoang tra ve NHIEU tool_calls
                    # search_news trong CUNG 1 response (hallucination/lap cu phap),
                    # thay vi 1 lan duy nhat. Neu xu ly het tat ca — nhu truoc day —
                    # se dot rat nhieu Tavily key/thoi gian cho 1 tin duy nhat va
                    # nguoi dung thay nhu "cu search hoai khong chuyen sang cham
                    # diem". Chi THUC SU goi Tavily cho tool_call DAU TIEN; cac
                    # tool_call thua sau do van phai co tool response (API bat
                    # buoc moi tool_call_id deu can 1 tool message) nhung tra ve
                    # ngay khong goi Tavily, tranh lang phi quota/thoi gian.
                    _s_search_done_this_msg = False
                    for _tc in _s_toolcalls:
                        _fn = _tc["function"]["name"]
                        try: _fn_args = json.loads(_tc["function"]["arguments"])
                        except Exception: _fn_args = {}
                        if _fn == "search_news" and not _s_search_done_this_msg:
                            _s_search_done_this_msg = True
                            _q = _fn_args.get("query", title)[:200]
                            searched_queries.append(_q)
                            _tv_results = call_tavily_search(
                                _q, max_results=3,
                                include_raw_content=True,
                                content_chars=_groq_content_chars,
                            )
                            for _r in _tv_results:
                                if _r["url"]: searched_sources.append(_r["url"])
                            _tv_json = json.dumps(_tv_results, ensure_ascii=False) if _tv_results else ""
                            _tool_txt = _tv_json if _tv_results else "No results found."
                            if _tool_txt and _tool_txt != "No results found.":
                                _groq_last_content_len = len(_tool_txt)
                        elif _fn == "search_news":
                            # [FIX] Tool_call search_news THUA trong cung response —
                            # bo qua, khong goi Tavily them lan nao nua.
                            _tool_txt = "Skipped: only one search_news call is processed per turn."
                        else:
                            _tool_txt = f"Unknown tool: {_fn}"
                        _s_msgs.append({"role": "tool",
                                        "tool_call_id": _tc["id"],
                                        "content": _tool_txt})
                    _phase1_messages = _s_msgs
                    # [CROSS-MODEL FIX + 413 FIX] Plain text cho gpt-oss-120b scorer.
                    # Cap moi nguon o 4000 chars (tong ~12000) de khong vuot 8k TPM
                    # cua scorer. Model search (GROQ_FALLBACK_MODEL) van nhan FULL.
                    _SCORER_CHARS_PER_SRC = 4000
                    _phase1_content_text = "\n\n".join(
                        f"[Source {_i+1}] {_r.get('url','')}: {_r.get('title','')}\n"
                        f"{((_r.get('content','') or _r.get('raw_content','')) or '')[:_SCORER_CHARS_PER_SRC]}"
                        for _i, _r in enumerate(_tv_results)
                    ) if _tv_results else ""
                    _s_pt = int(_s_data.get("usage", {}).get("prompt_tokens", 0) or 0)
                    print(f"[GROQ-SEARCH] {_searcher_model} K{_s_idx+1} search OK "
                          f"| {len(searched_sources)} nguon | prompt={_s_pt:,} tok")
                    break   # Phase 1 done
                else:
                    print(f"[GROQ-SEARCH] K{_s_idx+1} khong goi search tool — thu lai.")
                    continue
            except Exception as _se:
                print(f"[GROQ-SEARCH] K{_s_idx+1} loi: {type(_se).__name__}: {_se}")
            _interruptible_sleep(2)
    # ========================================================================
    # PHASE 2: SCORE — gpt-oss-120b nhan content tu Phase 1, cham diem JSON
    # (Neu SCORER het RPD -> GROQ_FALLBACK_MODEL tu score luon)
    # ========================================================================
    if _phase1_messages is not None:
        _sc_mgr   = _scorer_mgr if _scorer_ok else _searcher_mgr
        _sc_model = _scorer_model if _scorer_ok else _searcher_model
        _sc_label = _scorer_model if _scorer_ok else _searcher_model

        # [400 FIX + TOKEN FIX] Dung system prompt ngan hon (khong phai _GROQ_SYSTEM_INSTRUCTION
        # ~2500 tok) va bo context_block de tiet kiem TPM. gpt-oss chi can system prompt
        # ngan + scoring instructions la du cham diem chinh xac.
        _SC_SYSTEM = (
            "You are a professional gold/XAU/USD news analyst. "
            "Score the impact of the given news on XAU/USD (gold price) based on "
            "the search results provided. "
            "Scale: 0=extreme bearish, 5=neutral, 10=extreme bullish for gold. "
            "LANGUAGE RULE: Write 'summary' and 'content' fields in Vietnamese WITHOUT "
            "diacritical marks (tieng Viet khong dau) — e.g. 'gia vang tang manh' NOT 'gia vàng tăng mạnh'. "
            "Output ONLY valid JSON: {\"diem\": float, \"summary\": \"one sentence VN no accent\", \"content\": \"key facts 300-600 chars VN no accent\"}"
        )
        _sc_scoring_user = (
            f"[NEWS TO SCORE — XAU/USD GOLD IMPACT]\n"
            f"Date: {_today_str}\n"
            f"Title: {title}\n\n"
            f"[SEARCH RESULTS]\n{_phase1_content_text}\n\n"
            f'Output ONLY JSON: {{"diem": float, "summary": "str", "content": "str"}}. '
            f"No markdown, no extra text."
        )
        _sc_msgs_full = _trim_messages_if_too_big([
            {"role": "system", "content": _SC_SYSTEM},
            {"role": "user",   "content": _sc_scoring_user},
        ])

        for _sc_attempt in range(min(len(_sc_mgr.keys) * 2, 12)):
            if _shutdown_requested:
                return None
            try:
                _sc_key, _sc_idx = _sc_mgr.acquire_next()
            except RuntimeError:
                print(f"[GROQ-SCORE] {_sc_label} het tat ca key — that bai Phase 2.")
                break
            _sc_payload = {
                "model"      : _sc_model,
                "messages"   : _sc_msgs_full,
                "temperature": 0.3,
                "max_tokens" : 2048,  # tang len tranh JSON bi cat (completion thuc te ~600-800 tok)
                # tool_choice va response_format KHONG dung: gpt-oss-120b reject
                # tool_choice=none khi khong co tools -> 400
            }
            try:
                _sc_resp = requests.post(
                    f"{GROQ_API_BASE}/chat/completions",
                    headers={"Authorization": f"Bearer {_sc_key}",
                             "Content-Type": "application/json"},
                    json=_sc_payload, timeout=60,
                )
                if _sc_resp.status_code == 429:
                    _sci = classify_and_log_429(_sc_resp, f"GROQ-SCORE({_sc_label})", f"K{_sc_idx+1}")
                    _sc_mgr.mark_key_error(_sc_idx, 429,
                                           retry_after=_sci["wait"], kind=_sci["kind"])
                    try: _groq_note_429(_sci.get("kind", "unknown"))
                    except Exception: pass
                    continue
                if _sc_resp.status_code >= 400:
                    print(f"[GROQ-SCORE] {_sc_label} K{_sc_idx+1} loi {_sc_resp.status_code} — thu key khac.")
                    continue
                _sc_resp.raise_for_status()
                _sc_data  = _sc_resp.json()
                try:
                    _groq_record_tokens(int(_sc_data.get("usage", {}).get("total_tokens", 0) or 0))
                except Exception:
                    pass
                _sc_msg   = _sc_data["choices"][0]["message"]
                _raw_txt  = _sc_msg.get("content", "") or ""
                _clean    = extract_json(_raw_txt)
                if not _clean:
                    print(f"[GROQ-SCORE] extract_json that bai | raw={repr(_raw_txt[:150])}")
                    continue
                _parsed   = json.loads(_clean)
                _score    = _parsed.get("diem")
                if _score is None:
                    print(f"[GROQ-SCORE] Thieu key 'diem': {_clean[:80]}")
                    continue
                # SUCCESS
                try: rpd_save_current("groq"); rpd_save_current("groq_fallback")
                except Exception: pass
                try: _groq_note_success()
                except Exception: pass
                # [FIX 503-HANDOFF] Neu dung cached_gather (grounded/grounded_sim tu cloud)
                # ma searched_sources rong (cache chua co grounded_sources — chi co sau
                # khi Phase 2 xong), uu tien prelim_mode tu cache de giu mode chinh xac.
                if searched_sources:
                    _actual_mode = "grounded"
                elif cached_gather and cached_gather.get("prelim_mode") in ("grounded", "grounded_sim"):
                    _actual_mode = cached_gather["prelim_mode"]
                else:
                    _actual_mode = "title_only"
                _art_content = _parsed.pop("content", "") or ""
                if len(_art_content) > 1000: _art_content = _art_content[:1000]
                _parsed["fetch_mode_actual"] = _actual_mode
                _parsed["grounded_content"]  = _art_content
                _parsed["grounded_sources"]  = searched_sources[:5]
                _parsed["grounded_queries"]  = searched_queries[:3]
                print(f"[GROQ] OK! search={_searcher_model} score={_sc_label} K{_sc_idx+1} "
                      f"diem={_score} mode={_actual_mode} | {str(_parsed.get('summary',''))[:40]}")
                try:
                    _su = _sc_data.get("usage") or {}
                    print(f"[GROQ][TOKEN] score={_sc_label} K{_sc_idx+1} "
                          f"prompt={int(_su.get('prompt_tokens',0)):,} "
                          f"completion={int(_su.get('completion_tokens',0)):,} "
                          f"total={int(_su.get('total_tokens',0)):,}")
                except Exception:
                    pass
                return json.dumps(_parsed, ensure_ascii=False)
            except Exception as _sce:
                print(f"[GROQ-SCORE] K{_sc_idx+1} loi: {type(_sce).__name__}: {_sce}")
            _interruptible_sleep(2)

        # Phase 2 that bai het retry — tiep tuc unified fallback de khong mat tin
        print("[GROQ] Phase 2 (score) that bai — chuyen sang unified mode.")

    # ========================================================================
    # UNIFIED FALLBACK: 1 model tu search+score (SEARCHER het RPD, hoac 2-phase that bai)
    # Re-check THUC TE trang thai RPD (co the gpt-oss het RPD trong Phase 2 roi)
    # ========================================================================
    _scorer_ok_now   = not _scorer_mgr.all_rpd_exhausted()
    _searcher_ok_now = (_searcher_mgr is not None and not _searcher_mgr.all_rpd_exhausted())

    if not _scorer_ok_now and not _searcher_ok_now:
        print(f"[GROQ] Ca {_scorer_model} va {_searcher_model} het RPD — tra None -> Gemini.")
        return None

    # Neu SCORER het RPD (trong Phase 2 vua roi) -> dung SEARCHER thay the
    _active_key_mgr = _scorer_mgr   if _scorer_ok_now else _searcher_mgr
    _active_model   = _scorer_model if _scorer_ok_now else _searcher_model
    _unified_label  = _scorer_model if _scorer_ok_now else _searcher_model
    print(f"[GROQ] Unified mode: {_unified_label} tu search+score (tool-calling).")

    for attempt in range(MAX_RETRIES):
        if _shutdown_requested:
            return None
        try:
            api_key, key_idx = _active_key_mgr.acquire_next()
        except RuntimeError:
            print(f"[GROQ] Het tat ca key Groq [{_active_model}] (RPD exhausted) — tra None.")
            return None

        # [FIX 413] Moi attempt (key moi) LUON bat dau lai tu base_messages sach,
        # KHONG ke thua tool_call/tool_result tu cac attempt truoc do. Day la
        # fix chinh cho loi 413 Payload Too Large lap lai lien tuc.
        messages = list(base_messages)
        _413_retry_count = 0

        try:
            _hops = 0
            while _hops < MAX_TOOL_HOPS:
                _hops += 1
                # [FIX MAT-LOG-CHAM-DIEM] O hop CUOI CUNG (_hops == MAX_TOOL_HOPS),
                # ep model TRA LOI NGAY (tat tool) thay vi cho phep goi search
                # them 1 lan nua. Truoc day "tools" + "tool_choice":"auto" duoc
                # gui O CA hop cuoi -> neu model van chon goi tool o dung hop nay,
                # vong while thoat ma KHONG BAO GIO goi lai Groq de lay JSON cuoi
                # cung -> toan bo ket qua search bi vut bo, chuyen sang key khac,
                # lam lai tu dau -> lap vo han K1/K2/K3 search ma KHONG BAO GIO
                # thay log "[GROQ] OK! ... diem=..." (dung hien tuong nguoi dung
                # bao cao: chi thay log Tavily search lap lai, khong thay cham diem).
                # Ep tool_choice="none" + bo "tools" o hop cuoi dam bao LUON co
                # 1 luot "chot diem" sau khi da gom du du lieu search.
                _force_final = (_hops >= MAX_TOOL_HOPS)
                # [FIX 413] Cat bot lich su neu payload uoc luong da qua lon
                # TRUOC khi gui, chu dong tranh bi server tu choi.
                messages = _trim_messages_if_too_big(messages)
                # [FIX JSON COMPLIANCE] O hop chot (_force_final), them 1 message
                # "user" nhac lai TUONG MINH ngay truoc khi goi — KHONG luu vao
                # `messages` dung chung (chi dung 1 lan cho request nay) de tranh
                # phinh to lich su neu request nay that bai va phai retry voi key
                # khac. Ly do can them: mot so model fallback nho hon tung bi ghi nhan
                # lap lai nguyen van cu phap goi tool (vd {"name":"search_news",
                # "parameters":{...}}) hoac echo lai JSON ket qua search tho lam
                # noi dung tra loi — cang de xay ra khi tool result gio la FULL
                # content (lon hon nhieu so voi snippet ngan truoc day) khien
                # model de "lac" huong o cuoi ngu canh dai. Nhac lai ngay sat hop
                # chot giup model "nho" dung dinh dang ngay truoc khi sinh output.
                _payload_messages = messages
                if _force_final:
                    _payload_messages = messages + [{
                        "role": "user",
                        "content": (
                            "Do NOT call any tool now. Based ONLY on the search "
                            "results already gathered above (you may have read the "
                            "FULL article content there), respond with EXACTLY "
                            "one raw JSON object in this schema and nothing else "
                            '(no tool name, no "parameters" field, no markdown): '
                            '{"diem": float, "summary": "str", "content": "str"}. '
                            'IMPORTANT: keep "content" SHORT — a concise 300-600 '
                            "character summary of only the key numbers/facts that "
                            "justify your score, NOT a copy of the full article."
                        ),
                    }]
                _payload = {
                    "model": _active_model,
                    "messages": _payload_messages,
                    "temperature": 0.3,
                    # [FIX TPM v2] 4096 -> 1024. Output ky vong chi la 1 JSON
                    # nho {"diem":..,"summary":..,"content":..}, hiem khi vuot
                    # vai tram token. Tran cu 4096 lam Groq "reserve" TPM ao
                    # cho completion ngay ca khi khong dung het, cong don vao
                    # tong token tinh vao TPM/phut cua key.
                    "max_tokens": 1024,
                }
                if _force_final:
                    # Khong gui "tools" + tool_choice="none": buoc model phai
                    # tra ve text JSON cuoi cung dua tren du lieu search da co,
                    # khong duoc goi them tool_call nao nua.
                    _payload["tool_choice"] = "none"
                    # [FIX JSON COMPLIANCE] Mot so model fallback nho de bi "lac"
                    # va echo lai nguyen van tool-call syntax hoac ket qua search
                    # tho (thay vi JSON diem so) khi context qua lon — cang de xay
                    # ra hon tu khi noi dung search chuyen sang FULL (khong con la
                    # snippet ngan gon nhu truoc). "response_format":"json_object"
                    # la co che CUNG cua chinh Groq API (khong phai chi dua vao
                    # prompt) ep model CHI duoc phep sinh 1 object JSON hop le —
                    # giam manh ty le "Thieu key 'diem'"/"extract_json that bai".
                    # CHI bat o hop cuoi (khong con tools) vi mot so backend
                    # khong cho phep dung dong thoi response_format=json_object
                    # voi function-calling (tools) dang bat.
                    _payload["response_format"] = {"type": "json_object"}
                else:
                    _payload["tools"] = [_GROQ_SEARCH_TOOL]
                    _payload["tool_choice"] = "auto"
                resp = requests.post(
                    f"{GROQ_API_BASE}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=_payload,
                    timeout=60,
                )

                if resp.status_code == 429:
                    _info = classify_and_log_429(resp, "GROQ", f"K{key_idx+1}")
                    _active_key_mgr.mark_key_error(
                        key_idx, 429, retry_after=_info["wait"], kind=_info["kind"]
                    )
                    # [SMART THROTTLE v4] Bat ke 429 loai gi (tpm/rpm/rpd) deu la
                    # tin hieu he thong dang goi nhanh hon kha nang chiu tai hien
                    # tai -> giam toc tu dong ngay, khong cho tin ke tiep dam tiep.
                    try:
                        _groq_note_429(_info.get("kind", "unknown"))
                    except Exception:
                        pass
                    if _info["kind"] == "rpd":
                        print(f"[GROQ] K{key_idx+1} het RPD hom nay - chuyen key khac ngay (khong cho).")
                    else:
                        print(f"[GROQ] K{key_idx+1} bi 429 [{_info['kind']}] - chuyen key khac.")
                    # [AUTO GIAM DAN] 429 tpm/rpm/unknown (khong phai rpd) rat co the
                    # do payload/noi dung search qua lon so voi TPM hep cua Groq —
                    # giam dan noi dung tim kiem cho lan search_news tiep theo.
                    if _info["kind"] != "rpd":
                        _groq_shrink_content(f"429 {_info['kind']}")
                    break  # thoat vong tool-hop, retry voi key khac o ngoai

                if resp.status_code == 413:
                    # [FIX 413] Day KHONG phai loi cua key (khong mark_key_error,
                    # khong penalty key) — chi la payload qua lon. Cat sach lich
                    # su tool ve system+user va thu lai NGAY voi CUNG key nay,
                    # toi da _MAX_413_RETRY_PER_KEY lan truoc khi doi sang key khac.
                    _413_retry_count += 1
                    _size_est = len(json.dumps(messages, ensure_ascii=False))
                    print(f"[GROQ] K{key_idx+1} bi 413 Payload Too Large "
                          f"(hop={_hops}, size~{_size_est} ky tu) - cat lich su, thu lai "
                          f"({_413_retry_count}/{_MAX_413_RETRY_PER_KEY}).")
                    # [AUTO GIAM DAN] 413 xac nhan payload/noi dung qua lon — giam
                    # dan content_chars cho lan search_news tiep theo (khong chi
                    # cat lich su message nhu truoc).
                    _groq_shrink_content("413 payload qua lon")
                    if _413_retry_count > _MAX_413_RETRY_PER_KEY:
                        print(f"[GROQ] K{key_idx+1} van 413 sau khi cat - chuyen key khac.")
                        break
                    messages = list(base_messages)   # ve sach, bo het tool history
                    _hops = 0                        # reset dem hop vi da lam sach
                    continue

                # [5XX KEY-ROTATE] 503 / 502 / 5xx la loi phia server Groq,
                # KHONG phai loi cua key — KHONG mark_key_error, chi
                # cho 10s roi chuyen key khac (rotate) de thu server khac.
                # Neu tat ca keys deu 5xx -> call_groq tra None -> router
                # fallback Gemini (chi tren PC).
                if resp.status_code >= 500:
                    _srv_code = resp.status_code
                    print(f"[GROQ] K{key_idx+1} loi server {_srv_code} "
                          f"(server-side, khong phai loi key) "
                          f"— cho 10s roi chuyen key khac...")
                    _interruptible_sleep(10)
                    break  # thoat vong tool-hop, vong for-attempt se lay key moi

                resp.raise_for_status()
                data = resp.json()
                # [AN TOAN TPM v3] Ghi nhan token THUC TE cua request nay (usage
                # tra ve tu Groq) vao sliding window dung chung, de _groq_item_throttle()
                # co the throttle tin KE TIEP dua tren tai nguyen thuc te da dung,
                # khong chi dua tren so tin co dinh.
                try:
                    _groq_record_tokens(int(data.get("usage", {}).get("total_tokens", 0) or 0))
                except Exception:
                    pass
                choice  = data["choices"][0]
                msg     = choice["message"]
                tool_calls = msg.get("tool_calls") or []

                if not tool_calls:
                    # Model da tra loi cuoi cung (khong goi tool nua)
                    raw_text = msg.get("content", "") or ""
                    clean_text = extract_json(raw_text)
                    if not clean_text:
                        print(f"[GROQ] extract_json that bai | raw={repr(raw_text[:150])}")
                        break
                    parsed = json.loads(clean_text)
                    score  = parsed.get("diem")
                    if score is None:
                        print(f"[GROQ] Thieu key 'diem': {clean_text[:80]}")
                        break

                    try:
                        rpd_save_current("groq")
                    except Exception:
                        pass

                    # [SMART THROTTLE v4] Tin duoc Groq cham THANH CONG (khong 429)
                    # -> ghi nhan streak OK. Sau du GROQ_ADAPTIVE_RECOVER_STREAK lan
                    # OK lien tiep, _groq_note_success() se tu dong noi long toc do
                    # goi (giam _groq_adaptive_multiplier), giup bot tang toc tro lai
                    # sau khi da giam toc vi 429 truoc do — day la manh ghep con
                    # thieu de co che "auto cham thong minh" hoat dong day du ca 2
                    # chieu (giam toc khi 429 + tang toc khi on dinh).
                    try:
                        _groq_note_success()
                    except Exception:
                        pass

                    actual_mode = "grounded" if searched_sources else "title_only"
                    _article_content = parsed.pop("content", "") or ""
                    # [SAFETY NET] Du da nhac model giu content NGAN (300-600 ky
                    # tu) trong prompt, van cat cung o day phong truong hop model
                    # khong tuan thu — day chi la GIOI HAN OUTPUT cuoi cung, KHONG
                    # anh huong gi den viec model da doc/phan tich FULL noi dung
                    # search o cac hop truoc do de ra diem so.
                    if len(_article_content) > 1000:
                        _article_content = _article_content[:1000]
                    parsed["fetch_mode_actual"] = actual_mode
                    parsed["grounded_content"]  = _article_content
                    parsed["grounded_sources"]  = searched_sources[:5]
                    parsed["grounded_queries"]  = searched_queries[:3]
                    print(f"[GROQ] OK! K{key_idx+1} diem={score} mode={actual_mode} "
                          f"| hops={_hops} | {str(parsed.get('summary',''))[:40]}")
                    # [TOKEN LOG] Log so token Groq da dung (giong format Gemini)
                    try:
                        _groq_usage = data.get("usage") or {}
                        _pt = int(_groq_usage.get("prompt_tokens", 0) or 0)
                        _ct = int(_groq_usage.get("completion_tokens", 0) or 0)
                        _tt = int(_groq_usage.get("total_tokens", 0) or (_pt + _ct))
                        print(f"[GROQ][TOKEN] K{key_idx+1} prompt={_pt:,} "
                              f"completion={_ct:,} total={_tt:,}")
                    except Exception:
                        pass
                    return json.dumps(parsed, ensure_ascii=False)

                # [FIX MAT-LOG-CHAM-DIEM] Truong hop hiem: model van tra ve
                # tool_calls dau da bi ep tool_choice="none" o hop cuoi. Vong
                # while sap thoat (dieu kien _hops < MAX_TOOL_HOPS se False)
                # ma khong con co hoi goi lai -> bao dong ro rang thay vi im
                # lang mat log nhu bug cu, de de debug neu Groq doi hanh vi API.
                if _force_final:
                    print(f"[GROQ] CANH BAO: model van tra tool_calls du da ep "
                          f"tool_choice=none o hop cuoi ({_hops}/{MAX_TOOL_HOPS}) "
                          f"— bo qua tool_calls, coi nhu that bai, chuyen key khac.")
                    break

                # Model muon goi tool: chay tung tool_call, feed ket qua lai
                messages.append(msg)
                # [FIX - CHONG MODEL YEU GOI TOOL LAP LAI] Cung ly do nhu Phase 1
                # SEARCHER o tren: mot so model nho/yeu tra ve nhieu tool_calls
                # search_news trong CUNG 1 response. Chi thuc su goi Tavily cho
                # tool_call DAU TIEN; cac tool_call thua van duoc tra loi (API
                # bat buoc) nhung khong ton them Tavily quota/thoi gian.
                _unified_search_done_this_msg = False
                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    try:
                        fn_args = json.loads(tc["function"]["arguments"])
                    except Exception:
                        fn_args = {}
                    if fn_name == "search_news" and not _unified_search_done_this_msg:
                        _unified_search_done_this_msg = True
                        query = fn_args.get("query", title)[:200]
                        searched_queries.append(query)
                        # [AUTO FULL-CONTENT] include_raw_content=True + content_chars
                        # adaptive (_groq_content_chars, mac dinh None=FULL, giam dan
                        # khi gap 429 tpm/rpm hoac 413 — xem _groq_shrink_content) thay
                        # vi snippet co dinh 800 ky tu nhu truoc, uu tien lay noi dung
                        # day du nhat cho Groq cham diem chinh xac hon (TPM Groq gio
                        # da 30k/phut, du rong de thu full truoc).
                        results = call_tavily_search(
                            query, max_results=3,
                            include_raw_content=True, content_chars=_groq_content_chars,
                        )
                        for r in results:
                            if r["url"]:
                                searched_sources.append(r["url"])
                        # [AUTO] Tong payload van duoc chan boi _MAX_PAYLOAD_CHARS /
                        # _trim_messages_if_too_big o duoi (an toan chong 413). O day:
                        # neu _groq_content_chars=None (dang o che do full) -> KHONG cat
                        # them tai day (giu full, de tang gap 413/429 thi shrink se tu
                        # dong kich hoat cho lan search tiep theo); neu da bi giam
                        # (khong con None) -> gioi han theo dung muc da giam.
                        _raw_json = json.dumps(results, ensure_ascii=False) if results else ""
                        if not results:
                            tool_result_text = "No results found."
                        elif _groq_content_chars is None:
                            tool_result_text = _raw_json
                        else:
                            _tool_cap = max(_groq_content_min, _groq_content_chars * 3)
                            tool_result_text = _raw_json[:_tool_cap]
                        # Cap nhat moc tham chieu "100%" bang do dai THUC TE vua gui,
                        # de lan shrink KE TIEP (neu can) tinh % tren so lieu that thay
                        # vi con so mac dinh 20000 uoc luong.
                        if tool_result_text and tool_result_text != "No results found.":
                            _groq_last_content_len = len(tool_result_text)
                    elif fn_name == "search_news":
                        # [FIX] Tool_call search_news THUA trong cung response —
                        # bo qua, khong goi Tavily them lan nao nua.
                        tool_result_text = "Skipped: only one search_news call is processed per turn."
                    else:
                        tool_result_text = f"Unknown tool: {fn_name}"

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": tool_result_text,
                    })
                # tiep tuc vong while -> goi lai Groq voi tool result moi them

        except json.JSONDecodeError as e:
            print(f"[GROQ] JSON parse loi: {e}")
        except requests.exceptions.RequestException as e:
            print(f"[GROQ] Loi request: {type(e).__name__}: {e}")
        except Exception as e:
            print(f"[GROQ] Loi khong xac dinh: {type(e).__name__}: {e}")

        _interruptible_sleep(3)

    print(f"[GROQ] Het {MAX_RETRIES} lan thu — tra None (se fallback sang Gemini).")
    return None


def call_ai_priority(title, content, fetch_mode, db=None, current_timestamp=None,
                      cached_gather=None, _gather_out=None):
    """
    [ROUTER] Quyet dinh goi Groq hay Gemini truoc, tuy theo BOT_ENV.

    PC   : uu tien Groq (openai/gpt-oss-120b + Tavily search) truoc — mien phi,
           nhanh, khong dung chung quota Gemini. Khi TAT CA key Groq het RPD
           hom nay (all_rpd_exhausted) -> chuyen sang Gemini nhu binh thuong.
           Neu 1 lan goi Groq loi/tra None (nhung con quota) -> KHONG lap lai
           vo han, fallback ngay sang Gemini cho tin nay (tranh treo batch).
           [503 KEY-ROTATE] Groq gap 503/5xx server error -> tu dong rotate sang
           key Groq khac (khong phai loi key, khong phat penalty). Neu tat ca
           key Groq deu 5xx -> fallback Gemini cho tin nay.
    CLOUD  : uu tien Gemini (model chinh + du phong) nhu cu. CHI dung Groq khi
           CA HAI KeyRotationManager cua Gemini (key_manager va key_manager_fallback)
           deu da het RPD hom nay VA GROQ_ENABLED — luc do Groq dong vai tro
           phao dai cuoi cung thay vi de bot dung xu ly hoan toan.

    Luon tra ve cung 1 dinh dang json string (hoac None) nhu call_gemini_priority().

    cached_gather / _gather_out: [AUTO PHASE2 HARD TIMEOUT] Chi lien quan toi
    nhanh Gemini (xem call_gemini_priority) — Groq co co che gom du lieu rieng,
    khong dung 2 tham so nay. Neu batch (main loop) truyen cached_gather (noi
    dung Buoc 1 da cache tu lan treo truoc), CHUYEN THANG xuong Gemini khi
    router quyet dinh dung Gemini; con neu router chon Groq truoc (PC), Groq
    van chay binh thuong (tu gom du lieu rieng, khong dinh gi den cache nay).
    """
    # Kiem tra quota: primary truoc, fallback sau
    _groq_primary_ok  = GROQ_ENABLED and groq_key_manager is not None and not groq_key_manager.all_rpd_exhausted()
    _groq_fallback_ok = GROQ_ENABLED and groq_key_manager_fallback is not None and not groq_key_manager_fallback.all_rpd_exhausted()
    _groq_has_quota   = _groq_primary_ok or _groq_fallback_ok

    if BOT_ENV == "PC":
        # [FIX 503-HANDOFF] Groq gio da nhan cached_gather -> tu xu ly cache o noi.
        # Neu co cache: Groq skip Phase 1 search, chi chay scorer voi data cu.
        # Neu Groq that bai / khong co quota: fallback Gemini (cung dung cache).
        if _groq_has_quota:
            result = call_groq(title, content, fetch_mode, db=db,
                               current_timestamp=current_timestamp,
                               cached_gather=cached_gather)
            if result is not None:
                return result
            print("[ROUTER] Groq (primary+fallback) that bai cho tin nay — fallback Gemini.")
        return call_gemini_priority(title, content, fetch_mode, db=db, current_timestamp=current_timestamp,
                                     cached_gather=cached_gather, _gather_out=_gather_out)

    # IS_CLOUD (ALWAYSDATA) — uu tien Gemini, Groq chi la phao cuoi
    _gemini_exhausted = key_manager.all_rpd_exhausted() and key_manager_fallback.all_rpd_exhausted()
    if _gemini_exhausted and _groq_has_quota:
        print(f"[ROUTER] {BOT_ENV}: ca 2 model Gemini da het RPD hom nay — dung Groq lam phao cuoi.")
        result = call_groq(title, content, fetch_mode, db=db, current_timestamp=current_timestamp)
        if result is not None:
            return result
        print("[ROUTER] Groq cung that bai — thu lai Gemini (co the vua reset quota).")
    return call_gemini_priority(title, content, fetch_mode, db=db, current_timestamp=current_timestamp,
                                 cached_gather=cached_gather, _gather_out=_gather_out)


def call_gemini_priority(title, content, fetch_mode, db=None, current_timestamp=None,
                          cached_gather=None, _gather_out=None):
    """
    [V9] Goi Gemini cham diem 1 tin theo quy trinh 2 BUOC (sandbox Code Execution).

    Quy trinh moi:
      1. [BUOC 1 — GOM DATA, ben ngoai Gemini] Dung Tavily search
         (_gather_news_data_for_gemini) de tim va gom TOAN BO tieu de + noi
         dung day du cua cac bai lien quan, TRUOC khi goi Gemini. Bat buoc lam
         truoc vi Buoc 2 chay trong sandbox KHONG co Internet.
      2. [BUOC 2 — CHAM TIN TRONG SANDBOX] Du lieu Buoc 1 duoc nhet thang vao
         prompt. Goi Gemini voi tool Code Execution (sandbox Python noi bo,
         cach ly hoan toan) — AI duoc toan quyen tu viet & chay code trong do
         (doi chieu so lieu, tinh % lech du bao/thuc te, kiem tra logic...)
         truoc khi chot diem.
      3. Neu Buoc 1 khong gom duoc du lieu nao: Gemini chi phan tich tu title
         (flag [TITLE_ONLY_ANALYSIS]).
      4. Neu du lieu gom duoc la tin TUONG TU (khong khop chinh xac bai goc):
         AI tu flag [SIMILAR_NEWS_USED] trong ket qua.
      5. Neu tool Code Execution gap loi quota/permission: tam khoa tool,
         fallback cham diem khong tool (van co du lieu Buoc 1 trong prompt).

    fetch_mode dau vao (tu scan):
      'title_only' — scan chi lay tieu de (quy trinh moi, tat ca tin bat dau day)

    fetch_mode dau ra (sau khi xu ly xong ca 2 buoc):
      'grounded'     — Buoc 1 gom duoc du lieu, AI xac nhan khop dung bai goc
      'grounded_sim' — Buoc 1 gom duoc du lieu nhung la tin tuong tu (~70-80%)
      'title_only'   — Buoc 1 khong gom duoc gi, chi phan tich tu tieu de

    Key rotation round-robin, xu ly 429/503 voi exponential backoff.
    """
    global api_calls, _gemini_location_block_until

    if not title or len(title) < 10:
        return None

    headers = {"Content-Type": "application/json"}

    # [FIX NGAO/HALLUCINATION - dong bo voi call_groq] Truoc day chi co gio
    # "%H:%M", khong co ngay/thang/nam -> Gemini (du co du lieu Buoc 1) van
    # thieu moc ro rang de tu doi chieu voi "hom nay". Dung gio VN + ngay day du.
    current_time_str = datetime.fromtimestamp(
        current_timestamp if current_timestamp else time.time(), tz=_VN_TZ
    ).strftime("%Y-%m-%d %H:%M VN")

    context_block = ""
    if db is not None and current_timestamp is not None:
        context_block = build_context_from_db(db, current_timestamp, news_title=title)

    # ── [BUOC 1 — GOM DATA, GIO DE CHINH GEMINI TU DO DUNG TOOL TAVILY] ──────
    # Phai gom TRUOC vi Buoc 2 (Code Execution) chay trong sandbox khong Internet.
    # [NANG CAP] Truoc day query/so lan goi Tavily do PYTHON code quyet dinh
    # cung (_gather_news_data_for_gemini, toi da 2 lan, khong "tri tue"). Gio
    # dung _gemini_gather_via_search_tool(): chinh GEMINI (qua model du phong,
    # function-calling) TU QUYET DINH can search may lan/query gi/khi nao dung
    # — dong bo hoan toan voi cach Groq dang lam (search_news tool, model tu
    # vong lap). Dung model DU PHONG cho buoc nay de khong ton quota model
    # CHINH vao viec tim kiem, danh rieng cho buoc cham diem quan trong hon.
    # [AUTO PHASE2 HARD TIMEOUT - CACHE] Neu batch (main loop) da truyen san
    # cached_gather (noi dung Buoc 1 gom duoc tu 1 lan cham TRUOC do, nhung
    # Buoc 2 lan do bi treo qua PHASE2_HARD_TIMEOUT_S), DUNG THANG lai, KHONG
    # goi search lai — tiet kiem quota Tavily/Gemini-search va thoi gian, chi
    # can chay lai Buoc 2 (cham diem) cho noi dung da co san.
    if cached_gather and cached_gather.get("gathered_text"):
        _gather = cached_gather
        print(f"[GEMINI] Dung noi dung Buoc 1 DA CACHE tu lan truoc "
              f"({len(_gather.get('gathered_text', ''))} chars, "
              f"mode={_gather.get('prelim_mode')}) — bo qua search lai.")
    else:
        _gather = _gemini_gather_via_search_tool(title, current_timestamp)
    _gathered_text = _gather["gathered_text"]
    _prelim_mode   = _gather["prelim_mode"]

    # [AUTO PHASE2 HARD TIMEOUT] Bao cho caller (main loop) biet ngay ket qua
    # Buoc 1 qua _gather_out (dict mutable, truyen theo tham chieu) — NGAY SAU
    # DAY, truoc khi buoc vao Buoc 2 (co the treo lau). Nho co GIL, caller o
    # thread khac doc duoc _gather_out ngay ca khi thread nay dang bi ket o
    # Buoc 2 ben duoi — nho vay neu Buoc 2 bi bo cuoc cho (timeout), Buoc 1
    # van duoc cache lai, khong mat cong search.
    if _gather_out is not None:
        try:
            _gather_out.update(_gather)
        except Exception:
            pass

    # ── [SYSTEM INSTRUCTION — NANG CAP v8] ──────────────────────────────────
    # Muc tieu: AI phan loai CHINH XAC muc do anh huong tin den XAU/USD.
    # Uu tien: tin MOI NHAT, gan PHIEN HIEN TAI nhat. Giao AI toan quyen phan loai.
    system_instruction = (
        "You are an Elite XAU/USD Gold Trading Intelligence System. You run inside an "
        "isolated Python code execution sandbox with NO internet access — all web "
        "research has ALREADY been done for you and is provided below as PRE-GATHERED "
        "SOURCE DATA. Your role: (1) classify whether news impacts XAU/USD gold, "
        "(2) score its directional impact precisely, (3) weight recency — the more recent "
        "and session-relevant the news, the more decisive your score.\n"
        "MANDATORY: You MUST use the Python code execution tool as your FIRST step "
        "before producing any score. Run at least one Python block to organize key data "
        "points, compute deviations (actual vs forecast %), and verify your reasoning "
        "before committing to a final score. Do NOT skip code execution — this is required "
        "even for seemingly simple news. The sandbox CANNOT reach the internet, so never "
        "attempt to fetch a URL from it.\n\n"

        "=== CLASSIFICATION STEP (do FIRST) ===\n"
        "Determine the impact level of this news on XAU/USD gold price.\n"
        "HEAVY IMPACT topics: Fed policy / rate decisions, US CPI/PPI/NFP/GDP/PCE data, "
        "DXY / US Treasury yields, geopolitical crises (war/sanctions/invasion/conflict), "
        "central bank gold buying/selling announcements, risk-off/risk-on sentiment shifts, "
        "global recession fears, US fiscal/debt ceiling events, major equity market crashes, "
        "currency crises, systemic banking risk, safe-haven demand triggers.\n"
        "MODERATE IMPACT: trade policy/tariffs on major economies, US election outcomes, "
        "ECB/BOE/BOJ decisions, global growth forecasts, commodity supply disruptions.\n"
        "LOW/NO IMPACT: crypto-only news, unrelated company earnings, sports/entertainment, "
        "local politics with zero macro relevance, data perfectly in-line with consensus "
        "and already fully priced in.\n\n"

        "=== RESEARCH PROTOCOL (MANDATORY before scoring) ===\n"
        "Step 1: Review the PRE-GATHERED SOURCE DATA block below (already collected "
        "via web search for you — you cannot search yourself). Identify which source, "
        "if any, matches this exact title/topic. Prioritize the most recent sources — "
        "recency is critical for trading relevance.\n"
        "Step 2: Read the matched source content thoroughly. Extract ALL quantitative "
        "data, exact quotes, forecasts, cause-effect relationships. MANDATORY: use the Python "
        "code execution sandbox to compute deviations, verify numbers, and organize your "
        "analysis before scoring — do NOT skip this step.\n"
        "Step 3: If NO source is an exact match for this title (deleted/paywalled/too "
        "vague on the origin site), but the SOURCE DATA still contains SIMILAR news on "
        "the SAME topic from the SAME timeframe, use it as a substitute. "
        "Judge relevance yourself — the topic and timing must genuinely match. "
        "Flag with [SIMILAR_NEWS_USED] in your reasoning.\n"
        "Step 4: If the SOURCE DATA block is empty or nothing relevant is in it, "
        "analyze based on title only. Flag with [TITLE_ONLY_ANALYSIS].\n\n"

        "=== SCORING FRAMEWORK (0.0 to 10.0) ===\n"
        "10.0 = Extreme bullish emergency (war outbreak, Fed emergency rate cut, "
        "systemic financial crisis)\n"
        "8.5-9.9 = Strong Buy: surprise dovish Fed pivot, massive risk-off safe-haven "
        "surge, geopolitical shock escalation, major central bank gold reserve buying\n"
        "7.0-8.4 = Mild-Strong Buy: softer-than-expected CPI/jobs, falling US yields, "
        "USD weakness trend, ongoing geopolitical tensions, dovish Fed signals\n"
        "5.6-6.9 = Mild Buy: slightly dovish data tone, modest USD dip, minor safe-haven "
        "bid, mixed but leaning bullish signals\n"
        "4.5-5.5 = Neutral/Noise: data exactly in-line with consensus, vague outlook, "
        "already fully priced-in, low-volatility background noise — DEFAULT if unclear\n"
        "3.1-4.4 = Mild Sell: slightly hawkish Fed tone, modest USD strength, "
        "slightly hot data\n"
        "1.5-3.0 = Strong Sell: hot CPI/NFP surprise, aggressive hawkish Fed, "
        "strong DXY spike, US yield surge, risk-on equity rally hurting gold\n"
        "0.0-1.4 = Extreme Sell: emergency rate hike, historic USD rally, massive "
        "risk-on shift, geopolitical de-escalation surprise\n\n"

        "=== ADAPTIVE CALIBRATION (use your judgment — no hardcoded numbers) ===\n"

        "SESSION WEIGHT — assess the current session context provided above:\n"
        "Score more decisively when: high-liquidity sessions are active (NY, London, overlap), "
        "market participants are fully engaged, macro data releases are scheduled or just dropped. "
        "Score more conservatively when: thin liquidity, off-hours, weekend or pre-market gaps "
        "where price reaction will be delayed or muted. "
        "The provided [SESSION:...] context tells you which session is active — use it.\n\n"

        "RECENCY WEIGHT — assess how fresh this news is relative to current market time:\n"
        "Very fresh news (just published, market has not yet fully reacted): "
        "score decisively — the full impact potential is still ahead. "
        "Moderately recent news (market has partially digested): "
        "score reflecting remaining unpriced impact. "
        "Stale news (published hours ago, market has had ample time to price in): "
        "score conservatively toward neutral unless it contains NEW information "
        "not yet widely discussed. "
        "Judge freshness by comparing the published time to the current time "
        "provided — trust your own assessment of how much time has passed.\n\n"

        "SURPRISE / DEVIATION WEIGHT — assess the gap between actual and expected:\n"
        "When actual data significantly beats or misses consensus forecasts: "
        "score strongly in the direction of the surprise — the bigger the deviation, "
        "the more explosive the gold reaction. "
        "When data is exactly in-line with consensus: "
        "treat as near-neutral unless the absolute level has structural implications. "
        "Always extract the actual vs forecast numbers from the article if available.\n\n"

        "MARKET REGIME AWARENESS — read the DAILY DIGEST and CONTEXT provided:\n"
        "If the digest shows today's dominant narrative is clearly bullish/bearish, "
        "let borderline news align with that direction rather than forcing neutrality. "
        "If the market is in conflict (BUY and SELL signals both strong), "
        "be conservative — gold is indecisive and small news won't resolve it. "
        "If pinned heavy-impact news is still in its live impact window, "
        "new news on the same theme has diminishing marginal impact. "
        "If momentum is strongly directional, news confirming that direction "
        "gets a lighter boost; news contradicting it deserves a larger reaction score "
        "(mean reversion potential).\n\n"

        "SYNTHESIS RULE — always ask yourself before committing a score:\n"
        "'Given what I know about the current session, how fresh this news is, "
        "how much it deviates from expectations, and what the market narrative is today — "
        "what would a veteran gold trader realistically expect this news to do to XAU/USD "
        "in the next 1-4 hours?' That answer IS your score. "
        "Never anchor to a number just because a formula says so.\n\n"

        "CRITICAL OUTPUT FORMAT — NO EXCEPTIONS:\n"
        "Output ONLY one raw JSON object. NO markdown fences. NO backticks. "
        "NO explanation text. NO preamble.\n"
        'Exact format: {"diem": float, "summary": "str", "content": "str"}\n'
        "FIELD SPECIFICATIONS:\n"
        "(1) diem: precise float 0.0-10.0. ONE decimal (e.g. 7.5, 3.2, 5.0).\n"
        "(2) summary: Vietnamese NO ACCENT, max 10 words, actionable trading signal. "
        "Good examples: 'FED cat lai suat manh, giam gia vang', "
        "'CPI tang bat ngo, bear signal', 'Xung dot leo thang, vang tang manh', "
        "'Du lieu du kien, khong co dong luc'\n"
        "(3) content: Comprehensive extraction — MUST include ALL available data:\n"
        "    * Exact price levels and % moves (XAU spot price, DXY index, yield levels)\n"
        "    * Specific numbers (CPI 3.2% vs 3.0% expected, NFP +250K vs +180K forecast)\n"
        "    * Direct quotes from Fed officials/analysts (exact name + exact wording)\n"
        "    * Cause-effect reasoning chain (WHY and HOW this moves gold specifically)\n"
        "    * Forward guidance, rate path projections, analyst price targets\n"
        "    * Conflicting signals or market caveats\n"
        "    * Your impact classification: HEAVY/MODERATE/LOW with brief reasoning\n"
        "    Write as much as the article warrants — be thorough for heavy-impact news, "
        "concise for low-impact. Empty string ONLY if absolutely zero article content was found.\n"
        "OUTPUT the JSON now."
    )

    # ── [PROMPT — NANG CAP v9: 2 BUOC, DU LIEU BUOC 1 NHET THANG VAO PROMPT] ──
    # [AUTO TPM] Tach viec build prompt ra 1 ham rieng de co the GOI LAI voi
    # gathered_text da duoc giam bot (_reduce_content_by_pct) khi gap 429 TPM,
    # thay vi phai lap lai toan bo logic build source_block/news_input tai
    # nhieu noi. system_instruction/context_block/title/current_time_str deu
    # co dinh trong suot vong retry nen dung closure la an toan.
    def _build_full_prompt(gathered_text: str) -> str:
        if gathered_text:
            _src_block = (
                f"\n[PRE-GATHERED SOURCE DATA — collected via web search BEFORE you "
                f"entered the sandbox, since you have no internet access now]\n"
                f"{gathered_text}\n"
            )
        else:
            _src_block = (
                f"\n[PRE-GATHERED SOURCE DATA]\n"
                f"(empty — the web search step found no matching or related source for "
                f"this title. Analyze from the title alone and flag [TITLE_ONLY_ANALYSIS].)\n"
            )

        _news_input = (
            f"[NEWS TO CLASSIFY AND SCORE — XAU/USD GOLD IMPACT]\n"
            f"Title: {title}\n"
            f"TODAY'S DATE / news arrival time: {current_time_str}\n"
            f"{_src_block}"
            f"Verify each source's own date actually matches this event before trusting "
            f"its numbers — discard any clearly stale or mismatched source rather than "
            f"blending its figures in.\n\n"
            f"TASK:\n"
            f"1. From the PRE-GATHERED SOURCE DATA above, identify the source (if any) that "
            f"matches this exact title. Prioritize the most recent one.\n"
            f"2. Read its content thoroughly. MANDATORY: use the Python code execution sandbox "
            f"as your FIRST step — run at least one Python block to compute deviations, "
            f"organize key data, or verify numbers (no internet access there).\n"
            f"3. Classify its impact on XAU/USD gold: HEAVY / MODERATE / LOW / NONE.\n"
            f"4. Score its directional impact: 0.0 = extreme gold bearish, 10.0 = extreme gold bullish.\n"
            f"5. Adaptively weight your score by: (a) how fresh this news is relative to now, "
            f"(b) which session is currently active, (c) how much the data deviates from expectations, "
            f"(d) what the day market narrative and momentum look like from the context above. "
            f"Do NOT apply any fixed multipliers — reason from the actual market situation.\n"
            f"Output ONLY the JSON: "
            f'{{\"diem\": float, \"summary\": \"str\", \"content\": \"str\"}}'
        )

        return (
            f"{system_instruction}"
            f"{context_block}"
            f"\n{_news_input}"
        )

    # [AUTO TPM] Giu ban goc (FULL, chua giam) de moi lan tang % giam deu tinh
    # tu ban goc (khong giam luy tien chong len ban da giam truoc do — de dang
    # kiem soat/du doan ket qua qua tung nac 10/20/30%...).
    # [PHAM VI: 1 TIN = 1 VONG DOC LAP] _gathered_text_orig/_tpm_reduction_pct
    # la BIEN LOCAL cua ham call_gemini_priority() — moi tin moi goi ham nay se
    # duoc KHOI TAO LAI VE FULL (_tpm_reduction_pct=0), khong ke thua muc da
    # giam cua tin truoc. Giam chi XUYEN SUOT trong PHAM VI 1 lan goi ham (cac
    # attempt/key khac nhau CUA CUNG 1 TIN dang bi TPM), tin ke tiep se la 1
    # lan goi ham hoan toan moi -> tu dong ve lai FULL vi khong co bien global
    # nao luu % giam giua cac tin.
    _gathered_text_orig = _gathered_text
    _tpm_reduction_pct   = 0
    full_prompt = _build_full_prompt(_gathered_text)

    # [AUTO SANDBOX] Phan loai tin 1 LAN duy nhat (dua tren title + gathered_text
    # da gom o Buoc 1, khong doi trong suot vong retry) de quyet dinh co dua
    # Gemini vao sandbox Code Execution hay khong: tin "heavy" (macro/Fed/CPI/
    # NFP/dia chinh tri, co so lieu can doi chieu) -> BAT sandbox; tin "light"
    # (tin thuong/title_only) -> TAT sandbox va luon dung THINKING de bu lai
    # (xem bien _use_sandbox_this_call trong vong retry ben duoi).
    _news_weight = _classify_news_weight(title, _gathered_text)
    _weight_desc = {
        "heavy":  ("(SANDBOX disabled, dung THINKING thay the)"
                   if not ENABLE_SANDBOX
                   else "co so lieu/keyword macro -> SANDBOX Code Execution"),
        "medium": "co text nhung khong so lieu -> THINKING (tiet kiem)",
        "light":  "title_only -> THINKING",
    }.get(_news_weight, _news_weight)
    print(f"[NEWS-WEIGHT] Phan loai: {_news_weight.upper()} "
          f"(gathered_len={len(_gathered_text)}c) — {_weight_desc}")

    # Scale MAX_RETRIES theo so key thuc te.
    # [FIX] Tang them buffer = n_keys // 2 de bu cho cac attempt bi "an" boi
    # Timeout hoac 503 khong lien quan den key rotation (moi loai loi tieu thu
    # 1 attempt nhung key van sach). Cap toi da 20 de khong loop vo tan.
    # Vi du 10 key: MAX_RETRIES = 10 + 5 = 15, du cho: 2x429 + 1xTimeout + 7x503 + resume
    # ── [MODEL DU PHONG] Chon manager + model dang hoat dong cho lan cham tin nay ──
    # Mac dinh dung model chinh (GEMINI_MODEL + key_manager). Chi nhay sang model
    # du phong (GEMINI_MODEL_FALLBACK + key_manager_fallback) khi TAT CA key cua
    # model chinh da het RPD hom nay (all_rpd_exhausted() == True). Trong luc retry,
    # neu model chinh moi bi het RPD ngay giua chung (acquire_next() raise RuntimeError),
    # ham se tu dong nhay sang model du phong ngay tai cho (xem block RuntimeError ben duoi).
    if key_manager.all_rpd_exhausted():
        active_mgr, active_model, active_tag = key_manager_fallback, GEMINI_MODEL_FALLBACK, "lite"
        print(f"[MODEL] {GEMINI_MODEL} - tat ca {len(key_manager.keys)} key da het RPD hom nay "
              f"-> DUNG MODEL DU PHONG: {GEMINI_MODEL_FALLBACK}")
    else:
        active_mgr, active_model, active_tag = key_manager, GEMINI_MODEL, ""
    print(f"[MODEL] Cham tin bang: {active_model}{' (du phong)' if active_tag else ' (chinh)'}")

    _n_keys             = len(active_mgr.keys)
    MAX_RETRIES         = min(_n_keys + _n_keys // 2, 20)
    # [MODEL DU PHONG] Neu co the nhay model giua chung (dang dung model chinh va
    # model du phong van con quota), cho them 1 vong key du phong de khong bi cat
    # ngang retry ngay khi vua nhay model.
    if active_tag == "" and not key_manager_fallback.all_rpd_exhausted():
        MAX_RETRIES = min(MAX_RETRIES + _n_keys + _n_keys // 2, 30)
    base_wait           = 15
    _503_streak         = 0   # dem so lan 503 lien tiep de quyet dinh co sleep khong
    _sandbox_blk_other  = 0   # dem so lan blockReason=OTHER lien tiep trong sandbox mode
    _sandbox_disabled   = False  # True = da phat hien sandbox khong hop le -> doi sang thinking
    # [FIX AUTH-TRANSIENT v2] Auth blacklist chi danh cho key CHAC CHAN hong (api_key_invalid).
    # Auth transient (gRPC reset / SSL expire / SDK glitch) -> exponential backoff + rebuild + retry.
    # Key KHONG bao gio bi lock 24h chi vi dem du N lan auth loi — chi het RPD moi dung.
    _auth_blacklist: set = set()        # chi chua key_idx bi xac nhan la invalid that su
    _auth_transient_count: dict = {}   # key_idx -> so lan auth transient (cho backoff)
    # [V8 AUTO THINKING + TPM-AWARE]
    # max_tokens & thinking_budget AUTO tinh theo content_len va TPM headroom.
    # [HIEU CHINH v2 - 2026-07] Truoc day chi co 3 tier voi nguong "> 3000 chars"
    # la tier cao nhat (thinking=8192, tokens=32768) — nhung sau khi Buoc 1 (Tavily
    # gather cho Gemini) da bi CAP CUNG content_chars=3500/nguon x max_results=3,
    # gathered_text thuc te hau nhu LUON nam trong khoang ~3000-11000 chars (3
    # nguon day du), tuc la HAU HET moi tin deu roi dung vao tier cao nhat du du
    # lieu that su ngan hay dai hon trong khoang do — cat content khong con tac
    # dung giam thinking_budget nua. Them 1 tier trung gian (3000-8000) va HA
    # TRAN tier cao nhat (8192->6144 thinking, 32768->24576 tokens, van du cho
    # TARGET LENGTH 3000-6000 chars output + du lieu doi chieu) de giam thoi
    # gian goi Gemini ma khong can tat sandbox Code Execution:
    #   - Rat ngan (<800 chars, thuong la title_only)  : thinking=2048, tokens=10240
    #   - Ngan (800-3000 chars, 1 nguon nhe/fallback)   : thinking=4096, tokens=16384
    #   - Trung binh (3000-8000 chars, 2 nguon)         : thinking=6144, tokens=20480
    #   - Day du (>8000 chars, 3 nguon day du)          : thinking=6144, tokens=24576
    #   - Khi bi MAX_TOKENS          : tu dong tang gap doi den TOKENS_HARD_CAP
    #   - Khi bi 429 TPM             : ghi nhan ceiling, cap xuong theo headroom
    # Co the override bang env var: GEMINI_THINKING_BUDGET, GEMINI_MAX_TOKENS
    # [NANG CAP] Sizing theo do dai du lieu THAT SU nam trong prompt — truoc day
    # dung `content` (tham so dau vao, thuong rong trong quy trinh title_only),
    # gio dung _gathered_text (du lieu Buoc 1 qua Tavily, cai thuc su quyet dinh
    # prompt dai hay ngan) de auto-tinh thinking_budget/max_tokens cho chuan.
    #
    # [LUU Y VE TOC DO SO VOI GROQ] Groq nhanh hon Gemini rat nhieu vi khac biet
    # KIEN TRUC, khong phai do tuning: Groq chay tren phan cung LPU chuyen dung
    # cho suy luan toc do cao (khong phai GPU), khong dung "thinking mode" (suy
    # luan noi bo truoc khi tra loi), va khong dung Sandbox Code Execution (Groq
    # chi goi tool search_news 1-2 lan roi tra JSON ngay). Ha thinking_budget/
    # max_tokens giup Gemini nhanh hon dang ke, nhung se KHONG bao gio nhanh
    # bang Groq neu van giu thinking + sandbox — muon nhanh ngang Groq thi phai
    # tat ca 2 thu do (doi lai: mat kha nang AI tu chay code doi chieu so lieu
    # va suy luan sau truoc khi chot diem).
    _content_len = len(_gathered_text) if _gathered_text else (len(content) if content else 0)
    _env_tb = int(os.environ.get('GEMINI_THINKING_BUDGET', '0'))
    _env_mt = int(os.environ.get('GEMINI_MAX_TOKENS', '0'))
    if _env_tb > 0 and _env_mt > 0:
        # Override bang env var — giu nguyen hanh vi cu (budget CO DINH, khong
        # dynamic) neu nguoi dung chu dong dat gia tri cu the qua env.
        thinking_budget = _env_tb
        max_tokens      = _env_mt
    elif _content_len < 800:
        thinking_budget = -1
        max_tokens      = 50_000
    elif _content_len < 3000:
        thinking_budget = -1
        max_tokens      = 100_000
    elif _content_len < 8000:
        thinking_budget = -1
        max_tokens      = 150_000
    elif _content_len < 20_000:
        thinking_budget = -1
        max_tokens      = 200_000
    else:
        thinking_budget = -1
        max_tokens      = 230_000
    # [NANG CAP - DYNAMIC THINKING + MAX_TOKENS THOAI MAI] Truoc day ca
    # thinking_budget LAN max_tokens deu la SO CO DINH KHA CHAT (2048-6144 /
    # 10240-24576) dua theo do dai noi dung — vua ep Gemini suy nghi dung 1
    # muc cung, vua de output de bi cham/cat cut o nhung tin can giai thich
    # dai. TPM cua Gemini rat rong (250k token/phut/key — xem TPM_LIMIT), nen
    # gio noi long CA 2:
    #   - thinking_budget = -1 (DYNAMIC): Gemini TU QUYET DINH can suy nghi
    #     nong/vua/sau bao nhieu cho tung tin, khong bi ep cung theo 1 con so.
    #   - max_tokens: tier van scale theo do dai noi dung (dung lam TRAN CHI
    #     PHI/TOC DO du kien, khong phai bat Gemini phai dung het), nhung nang
    #     len rat thoai mai (50k/100k/150k/200k/230k) thay vi 10k-24k truoc
    #     day — du cho Gemini tu do "noi" ca thinking LAN content ma khong so
    #     bi cat cut giua chung du tin can giai thich dai hay suy luan sau.
    # [TIER MOI 200k/230k] Tu khi Gemini tu do dung tool search (thay vi query
    # co dinh cua Python), so nguon/do dai gathered_text co the LON HON NHIEU
    # so voi truoc (thuc te da ghi nhan 83,796 chars tu 4 nguon full trong 1
    # lan chay) — 2 tier cao nay danh rieng cho cac tin "sieu nang" nhu vay,
    # tranh bi ket qua bi cham/cat cut do tran max_tokens qua thap so voi
    # luong noi dung dau vao thuc te. 230k van con cach TOKENS_HARD_CAP=250k
    # mot khoang ~20k du de lam buffer cho token DAU VAO (input) cua chinh
    # request, vi TPM tinh CA input LAN output cong lai trong cung 1 phut.
    # [AN TOAN] Day CHI la tran KHOI TAO — van con 2 lop bao ve BEN DUOI truoc
    # khi thuc su goi API:
    #   1. _effective_mt (ngay duoi day): cat theo TPM HEADROOM THUC TE cua
    #      chinh key dang dung (do luong tu ceiling da probe duoc), khong bao
    #      gio de 1 request vuot qua phan TPM con lai that su cua key -> tranh
    #      429 TPM do chinh output qua lon gay ra.
    #   2. TOKENS_HARD_CAP = TPM_LIMIT cua model dang active (250k cho model
    #      chinh) — tran TUYET DOI, co che tu dong tang gap doi khi bi cat do
    #      MAX_TOKENS (xem "truncation_count") cung khong bao gio vuot qua no.
    thinking_budget = int(thinking_budget)
    print(f'[THINKING-AUTO] content={_content_len}c -> budget='
          f'{"DYNAMIC(-1)" if thinking_budget == -1 else thinking_budget} '
          f'max_tokens={max_tokens:,}')
    # [FIX] TOKENS_HARD_CAP phai theo TPM cua model DANG active (chinh hay du phong),
    # khong hardcode TPM_LIMIT (model chinh) — neu khong khi dang chay model du phong
    # (vd TPM_LIMIT_FALLBACK khac TPM_LIMIT) thi max_tokens se tang sai gioi han.
    TOKENS_HARD_CAP         = TPM_LIMIT_FALLBACK if active_tag == "lite" else TPM_LIMIT
    truncation_count        = 0                  # Dem so lan MAX_TOKENS lien tiep
    TRUNCATION_HARD_LIMIT   = 2                  # Sau N lan truncate: cap content prompt
    content_cap_chars       = None               # None = prompt goc; int = gioi han chars content
    use_url_ctx        = True   # Thu cả 2 tools lan dau, fallback bo url_context neu loi
    grounding_ok       = _is_grounding_available()

    for attempt in range(MAX_RETRIES):
        # [LOCATION BLOCK] Gemini bi chan vi vi tri dia ly → thoat ngay.
        # Khong waste them key/quota, de router dung Groq hoac fallback khac.
        if time.time() < _gemini_location_block_until:
            _remaining = int(_gemini_location_block_until - time.time())
            if attempt == 0:
                print(f"[SDK] Gemini dang bi LOCATION BLOCK (con {_remaining}s) "
                      f"— bo qua Gemini, router se fallback Groq.")
            return None
        try:
            try:
                active_key, key_idx = active_mgr.acquire_next()
            except RuntimeError as _acq_err:
                # [MODEL DU PHONG] Model dang dung (chinh) vua het key (RPD/penalty dai)
                # NGAY GIUA luc retry -> thu nhay sang model du phong ngay tai cho,
                # neu model du phong van con it nhat 1 key chua het RPD hom nay.
                if active_tag == "" and not key_manager_fallback.all_rpd_exhausted():
                    print(f"[KEY] {_acq_err}")
                    print(f"[MODEL] {GEMINI_MODEL} het key giua chung -> "
                          f"DUNG MODEL DU PHONG: {GEMINI_MODEL_FALLBACK}")
                    active_mgr, active_model, active_tag = (
                        key_manager_fallback, GEMINI_MODEL_FALLBACK, "lite"
                    )
                    continue
                # [FIX HANG] Tat ca key het RPD / bi penalty dai (ca 2 model, neu da
                # dang dung model du phong) — thoat ngay, khong hang.
                print(f"[KEY] {_acq_err}")
                print(f"[KEY] Bo qua tin nay — khong con key kha dung ({active_model})")
                return None

            # ── Tinh max_tokens hieu qua dua tren TPM headroom cua key ────
            _limiter      = active_mgr.limiters[key_idx]
            _tpm_ceil     = _limiter.tpm_ceiling
            _effective_mt = max_tokens
            if _tpm_ceil is not None:
                _headroom = _limiter.tpm_headroom(_tpm_ceil)
                if _headroom < max_tokens:
                    _effective_mt = max(4096, _headroom - 2048)
                    print(f"[TPM] K{key_idx+1} ceiling={_tpm_ceil} headroom={_headroom} "
                          f"-> cap max_tokens: {max_tokens} -> {_effective_mt}")

            # ── Build SDK config ───────────────────────────────────────────
            # [SDK] Dung google-genai SDK chinh thuc — KHONG dung v1beta REST URL.
            # [UU TIEN SANDBOX v2 - 2026-07] LUON LUON dung sandbox Code Execution
            # tru khi tin la "light" (title_only ngan, khong so lieu can tinh toan).
            # Truoc day: chi bat sandbox khi _news_weight=="heavy" -> hay bo qua sandbox.
            # Gio: bat sandbox cho ca heavy VA medium; chi dung thinking khi light.
            #   - grounding_ok=True  VA _news_weight != "light" -> BAT sandbox
            #     (AI tu viet Python doi chieu so lieu, tinh impact, chot diem)
            #   - Con lai (tool khong kha dung O HE THONG, HOAC tin ro rang la "light")
            #     -> TAT sandbox, LUON LUON bat thinking de bu lai.
            # [v3] Chi "heavy" (co so lieu/keyword macro) moi dung sandbox.
            # "medium" (co text nhung khong so lieu) dung thinking — tiet kiem va du nhanh.
            # [SANDBOX TOGGLE] ENABLE_SANDBOX=False -> tat sandbox hoan toan (thinking cho moi tin)
            _use_sandbox_this_call = (ENABLE_SANDBOX
                                       and grounding_ok
                                       and (_news_weight == "heavy")
                                       and not _sandbox_disabled)
            # [FIX DYNAMIC THINKING] thinking_budget != 0 nghia la thinking DANG
            # BAT — bao gom ca budget co dinh (> 0, tu env override) LAN dynamic
            # (-1, de Gemini tu quyet). Chi = 0 (bi tat do loi API — xem
            # nhanh "thinking" trong _err_str phia duoi) moi coi la TAT.
            _use_thinking = (thinking_budget != 0) and not _use_sandbox_this_call

            # ── Build prompt (co the da bi cap content neu truncation lien tuc) ──
            if content_cap_chars is not None:
                _cap = content_cap_chars
                _cur_prompt = full_prompt.replace(
                    "TARGET LENGTH: 3000-6000 chars if article found. Min 2000 chars.",
                    f"TARGET LENGTH: 1500-2500 chars. HARD LIMIT: {_cap} chars MAX for content field."
                )
            else:
                _cur_prompt = full_prompt

            if _use_thinking:
                _gen_config = _genai_types.GenerateContentConfig(
                    temperature=1.0,       # Thinking mode yeu cau temperature=1.0
                    max_output_tokens=_effective_mt,
                    thinking_config=_genai_types.ThinkingConfig(
                        thinking_budget=thinking_budget
                    ),
                    # [STRUCTURED OUTPUTS] Ep JSON dung schema bang co che CUNG
                    # cua Gemini API — xem giai thich chi tiet o dinh nghia
                    # _GEMINI_SCORE_RESPONSE_SCHEMA (khong dung tools nen an
                    # toan de bat o nhanh nay).
                    response_mime_type="application/json",
                    response_schema=_GEMINI_SCORE_RESPONSE_SCHEMA,
                )
            else:
                _gen_config = _genai_types.GenerateContentConfig(
                    temperature=0.7,
                    top_p=0.9,
                    max_output_tokens=_effective_mt,
                    # [STRUCTURED OUTPUTS] Giong nhanh tren — nhanh nay cung
                    # khong dung tools nen an toan de bat.
                    response_mime_type="application/json",
                    response_schema=_GEMINI_SCORE_RESPONSE_SCHEMA,
                )

            # Them tool Code Execution CHI KHI tin "heavy" VA he thong cho phep
            if _use_sandbox_this_call:
                _tools = _build_grounding_tools(use_url_context=use_url_ctx)
                _gen_config = _genai_types.GenerateContentConfig(
                    temperature=_gen_config.temperature,
                    top_p=getattr(_gen_config, "top_p", None),
                    max_output_tokens=_effective_mt,
                    thinking_config=None,   # luon TAT thinking khi da vao sandbox
                    tools=_tools,
                    # [STRUCTURED OUTPUTS - KHONG BAT O DAY] response_schema
                    # KHONG the dung dong thoi voi tools (gioi han cua chinh
                    # Gemini API) — nhanh sandbox van dua vao prompt-instruction
                    # + JSON extraction/repair nhu truoc, KHONG duoc set
                    # response_mime_type/response_schema o day.
                )
                mode_tag = f"sandbox_code_exec+weight={_news_weight}+data={_prelim_mode}"
            else:
                _tool_off_reason = "system" if not grounding_ok else "light_news"
                mode_tag = f"no_tool({_tool_off_reason})+weight={_news_weight}+thinking=on+data={_prelim_mode}+json_schema=on"

            set_task(f"AI CALLING: K{key_idx+1}/{len(GEMINI_API_KEYS)} "
                     f"(Atp:{attempt+1}/{MAX_RETRIES}, {mode_tag}, model={active_model})")
            print(f"[MODEL] Dang dung: {active_model}{' (du phong)' if active_tag else ' (chinh)'} | K{key_idx+1}")
            print(f"[KEY] K{key_idx+1} | {active_mgr.status_all()}")
            _cap_tag = f" content_cap={content_cap_chars}c" if content_cap_chars else ""
            _tpm_tag = f" tpm_ceil={_tpm_ceil}" if _tpm_ceil else ""
            _tb_log  = thinking_budget if _use_thinking else 0
            print(f"[THINKING] budget={_tb_log}{'(off-in-sandbox)' if (thinking_budget != 0 and not _use_thinking) else ''} max_tokens={_effective_mt}{_tpm_tag}{_cap_tag}")
            print(f"[DEBUG] Goi Gemini SDK atp={attempt+1} mode={mode_tag} tokens={_effective_mt} | {title[:60]}...")

            # ── [SDK] Goi Gemini qua google-genai SDK chinh thuc ──────────
            _client = _build_genai_client(active_key)
            _sdk_response = _client.models.generate_content(
                model=active_model,
                contents=_cur_prompt,
                config=_gen_config,
            )
            print(f"[DEBUG] SDK call thanh cong")
            # [FIX 429-RPD] Key vua goi thanh cong -> reset dem 429 mo ho cua key nay
            _limiter.unknown_429_count = 0

            # ── Phan tich SDK response ─────────────────────────────────────
            if _sdk_response is not None:
                _503_streak = 0
                api_calls += 1
                # [FIX] Ghi nhan vao self_heal.throttle de /health reflect dung so call thuc te
                try:
                    self_heal.throttle.record("gemini")
                except Exception:
                    pass

                # Ghi nhan TPM da su dung
                try:
                    _um = getattr(_sdk_response, "usage_metadata", None)
                    if _um:
                        _tokens_used = getattr(_um, "total_token_count", 0) or 0
                        _limiter.record_tokens(_tokens_used)
                        _cur_tpm = _limiter.current_tpm()
                        if _tpm_ceil:
                            print(f"[TPM] K{key_idx+1} used={_tokens_used:,} | "
                                  f"tpm_1min={_cur_tpm:,} | ceiling={_tpm_ceil:,}")
                        else:
                            print(f"[TPM] K{key_idx+1} used={_tokens_used:,} | "
                                  f"tpm_1min={_cur_tpm:,} | ceiling=probing")
                except Exception:
                    pass

                # Parse SDK response
                raw_text, actual_mode, g_meta = _parse_grounded_response_sdk(
                    _sdk_response,
                    prelim_mode=_prelim_mode,
                    prelim_sources=_gather["sources"],
                    prelim_queries=_gather["queries"],
                    tool_available=_use_sandbox_this_call,
                )

                if not raw_text or raw_text == "__RECITATION__":
                    # parse tra ve rong (safety block hoac empty) -> xu ly theo loai
                    # [FIX] Lay finish_reason tu SDK response (bo 'data' la bien REST cu, khong ton tai)
                    _fr_sdk = "UNKNOWN"
                    try:
                        _cands_sdk = getattr(_sdk_response, "candidates", []) or []
                        if _cands_sdk:
                            _fro = getattr(_cands_sdk[0], "finish_reason", None)
                            _fr_sdk = _fro.name if hasattr(_fro, "name") else str(_fro) if _fro else "UNKNOWN"
                    except Exception:
                        pass
                    if _fr_sdk == "SAFETY":
                        # Safety block: content vi pham chinh sach -> bo qua hoan toan
                        print(f"[DEBUG] SAFETY block — khong retry, tra None")
                        return None
                    if _fr_sdk == "RECITATION" or raw_text == "__RECITATION__":
                        # RECITATION: Gemini tu kiem duyet do copyright (noi dung bai bao co ban quyen).
                        # Retry voi grounding se bi RECITATION lai -> vo ich.
                        # Fallback: tat grounding, goi lai chi dung title de scoring.
                        print(f"[DEBUG] RECITATION — grounding bi kiem duyet, fallback title_only (tat grounding)")
                        grounding_ok = False  # tat grounding cho cac attempt con lai
                        _disable_grounding_temporarily("RECITATION_copyright", seconds=60)
                        _interruptible_sleep(2)
                        continue   # retry ngay voi grounding=False (title_only mode)
                    print(f"[DEBUG] Response rong | finishReason={_fr_sdk} — retry")
                    # [SANDBOX-AUTO-FALLBACK] Neu blockReason=OTHER lien tiep nhieu lan
                    # trong che do sandbox: model nay co the khong ho tro Code Execution
                    # (vd: gemini-3.5-flash-lite). Tat sandbox, chuyen sang thinking.
                    if _use_sandbox_this_call and _fr_sdk in ("UNKNOWN", "OTHER", ""):
                        _sandbox_blk_other += 1
                        if _sandbox_blk_other >= 3:
                            print(f"[DEBUG] blockReason=OTHER x{_sandbox_blk_other} lien tiep "
                                  f"trong sandbox — TAT sandbox, bat thinking mode cho tin nay.")
                            _sandbox_disabled = True
                            _sandbox_blk_other = 0
                    else:
                        _sandbox_blk_other = 0  # reset streak neu khong phai sandbox/OTHER
                    _interruptible_sleep(3)
                    continue

                # Log stats du lieu Buoc 1 (Tavily) + fetch_mode cuoi cung
                if g_meta["searched"]:
                    print(f"[GATHER] OK! mode={actual_mode} chunks={g_meta['chunks']} "
                          f"| queries={g_meta['queries'][:2]} "
                          f"| sources={g_meta['sources'][:2]}")
                else:
                    # Buoc 1 (Tavily) khong gom duoc du lieu nao -> title_only
                    actual_mode = "title_only"
                    print(f"[GATHER] Khong co du lieu tu Buoc 1 (Tavily) — fallback title_only")

                # [SDK] Check MAX_TOKENS tu finish_reason cua SDK response
                _sdk_finish_reason = "STOP"
                try:
                    _cands = getattr(_sdk_response, "candidates", [])
                    if _cands:
                        _fr = getattr(_cands[0], "finish_reason", None)
                        _sdk_finish_reason = _fr.name if hasattr(_fr, "name") else str(_fr) if _fr else "STOP"
                except Exception:
                    pass
                if _sdk_finish_reason == "MAX_TOKENS":
                    truncation_count += 1
                    old_tokens = max_tokens
                    if max_tokens < TOKENS_HARD_CAP:
                        max_tokens = min(max_tokens * 2, TOKENS_HARD_CAP)
                        print(f"[THINKING] MAX_TOKENS! Auto tang: {old_tokens} -> {max_tokens} "
                              f"(truncation #{truncation_count}, hard_cap={TOKENS_HARD_CAP:,})")
                    else:
                        print(f"[THINKING] MAX_TOKENS! Da dat HARD_CAP={TOKENS_HARD_CAP:,}. "
                              f"Khong the tang them.")
                    # Sau TRUNCATION_HARD_LIMIT lan: kich hoat Huong 2 cap content prompt
                    if truncation_count >= TRUNCATION_HARD_LIMIT and content_cap_chars is None:
                        content_cap_chars = 2500
                        print(f"[THINKING] Truncation lien tuc {truncation_count}x — "
                              f"KICH HOAT cap content prompt xuong {content_cap_chars} chars (Huong 2)")
                    _interruptible_sleep(3)
                    continue

                # Trich xuat JSON tu response
                clean_text = extract_json(raw_text)
                if not clean_text:
                    print(f"[DEBUG] extract_json that bai | raw={repr(raw_text[:150])}")
                    _interruptible_sleep(3)
                    continue

                parsed = json.loads(clean_text)
                score  = parsed.get("diem")
                summ   = parsed.get("summary", "")[:40]

                if score is not None:
                    print(f"[DEBUG] OK! diem={score} actual_mode={actual_mode} | {summ}")
                    # [RPD-SAVE] Snapshot RPD sau moi call thanh cong
                    # [MODEL DU PHONG] Luu dung file RPD theo model dang dung (active_tag)
                    try:
                        rpd_save_current(active_tag)
                    except Exception:
                        pass
                    # Inject metadata de main() luu vao DB
                    parsed["fetch_mode_actual"]  = actual_mode
                    # [V6 FIX] Lay noi dung bai bao tu field "content" ma AI tra ve trong JSON,
                    # KHONG dung raw_text (raw_text chi la JSON string {"diem":..., "summary":...})
                    _article_content = parsed.pop("content", "") or ""
                    parsed["grounded_content"]   = _article_content
                    parsed["grounded_sources"]   = g_meta.get("sources", [])[:5]
                    parsed["grounded_queries"]   = g_meta.get("queries", [])[:3]
                    _content_len = len(_article_content)
                    print(f"[CONTENT] grounded_content: {_content_len} chars | mode={actual_mode}")
                    return json.dumps(parsed, ensure_ascii=False)
                else:
                    print(f"[DEBUG] Thieu key 'diem': {clean_text[:80]}")
                    return None

        except json.JSONDecodeError as e:
            print(f"[DEBUG] JSON parse loi: {e}")
            _interruptible_sleep(5)
        except Exception as _sdk_timeout_err:
            # [SDK] Xu ly cac loi SDK: DeadlineExceeded, ServiceUnavailable, 429, v.v.
            _err_name  = type(_sdk_timeout_err).__name__
            _err_str   = str(_sdk_timeout_err).lower()   # dung cho string-match fallback
            _err_class = _err_name.lower()

            # ── [FIX 429 v3] Lay HTTP code + gRPC status TRUC TIEP tu SDK ─────────
            # APIError.code = int HTTP status (chinh xac 100%)
            # APIError.status = string gRPC status ("RESOURCE_EXHAUSTED", "UNAVAILABLE"...)
            # Dung nay de phan loai, khong phu thuoc vao format chuoi str(err)
            _sdk_http_code   = _get_sdk_error_code(_sdk_timeout_err)
            _sdk_grpc_status = _get_sdk_error_status(_sdk_timeout_err)  # UPPER_SNAKE

            # ── Phat hien loai loi uu tien SDK attributes ────────────────────────
            # Uu tien 1: SDK code chinh xac (int)
            # Uu tien 2: gRPC status string
            # Uu tien 3: string-match fallback (tranh mat loi)

            # 429 RESOURCE_EXHAUSTED — uu tien phat hien som truoc ca 400/503
            _is_429 = (
                _sdk_http_code == 429
                or _sdk_grpc_status == "RESOURCE_EXHAUSTED"
                # String fallback: bao gom ca dang Google hay tra
                or any(kw in _err_str for kw in (
                    "429",
                    "resource_exhausted",
                    "resource exhausted",           # khong underscore
                    "resource has been exhausted",  # Google hay dung dang nay
                    "quota exceeded",
                    "quota has been exceeded",
                    "daily limit exceeded",
                    "rate limit",
                    "ratequota",
                ))
            )

            # 503 / 5xx — ServerError (server qua tai, chua xu ly request)
            _is_503 = (
                500 <= _sdk_http_code < 600
                or _sdk_grpc_status in ("UNAVAILABLE", "INTERNAL", "UNKNOWN")
                or any(kw in _err_str for kw in (
                    "503", "service unavailable", "overloaded",
                    "backend error", "internal server error",
                ))
            ) and not _is_429   # 429 KHONG phai 5xx du SDK co the dung ServerError

            # Timeout
            _is_timeout = (
                _sdk_grpc_status in ("DEADLINE_EXCEEDED",)
                or any(kw in _err_str for kw in ("timeout", "deadline", "timed out", "deadline exceeded"))
            ) and not _is_429 and not _is_503

            # 400 Bad Request
            _is_400 = (
                _sdk_http_code == 400
                or (_sdk_grpc_status in ("INVALID_ARGUMENT", "FAILED_PRECONDITION")
                    and not _is_429)
                or any(kw in _err_str for kw in (
                    "thinkingbudget", "thinkingconfig",
                    "invalid argument", "failed_precondition",
                ))
                or (
                    "bad request" in _err_str
                    and not _is_429
                )
                or (
                    "400" in _err_str
                    and not _is_429
                    and not _is_503
                )
            )

            _is_grounding  = any(kw in _err_str for kw in (
                "grounding", "google_search", "url_context", "search", "code_execution"
            ))
            _is_recitation = "recitation" in _err_str

            # ── Phan loai chi tiet 429 (dung classify_429_error) ────────────────
            # classify_429_error: uu tien structured QuotaFailure tu body,
            # fallback RetryInfo, fallback string-match dac trung RPD.
            # [FIX] Truyen them _sdk_http_code de classify co the dung HTTP code.
            _q429       = classify_429_error(_sdk_timeout_err, _err_str) if _is_429 else None
            _is_429_rpd = _is_429 and _q429 is not None and _q429["kind"] == "rpd"

            # ── Phan loai loi: conn / auth_definitive / auth_transient ──────────────
            # [THIET KE] 3 nhom rieng biet, xu ly doc lap:
            #
            # 1. _is_conn_error   : mat mang / SSL / gRPC channel drop
            #    Server CHUA nhan request -> refund RPD + backoff ngan + retry
            #
            # 2. _is_auth_definitive : key CHAC CHAN hong (co structured api_key_invalid
            #    hoac class SDK la UnauthenticatedError / PermissionDenied)
            #    -> blacklist session 24h, nhay key khac
            #
            # 3. _is_auth_transient : auth-looking error nhung KO chac la key hong
            #    (401/403 trong message nhung dong thoi co dau hieu SSL/gRPC/network)
            #    -> exponential backoff (30->60->120s cap) + refund RPD + rebuild client
            #    -> retry MAI theo RPD quota; KHONG bao gio lock 24h vi dem so lan
            #
            # [LY DO TAO 2 LOI AUTH] Google genai SDK doi khi embed 401/403/api_key
            # vao message gRPC du request bi reset truoc khi server xu ly -> phai tach
            # ra de tranh blacklist oan key con quota.
            # ─────────────────────────────────────────────────────────────────────────
            _err_class = _err_name.lower()

            # Conn error: class name hoac keywords network/SSL ro rang
            _is_conn_error = (
                not _is_429
                and (
                    any(kw in _err_class for kw in ("client", "connect", "network",
                                                     "transport", "channel"))
                    or any(kw in _err_str for kw in (
                        "connection", "connect", "network", "ssl", "tls", "certificate",
                        "socket", "eof", "broken pipe", "reset by peer", "name resolution",
                        "dns", "unreachable", "refused", "no route", "handshake",
                        "clienterror", "failed to connect", "remote end closed",
                        "connection aborted", "connection reset"
                    ))
                )
            )

            # Auth definitive: co structured data xac nhan KEY SAI THAT SU
            # (chi dung keyword chinh xac cua Google API, khong dung chuoi ngan)
            _is_auth_definitive = (
                not _is_429
                and not _is_conn_error   # conn error khong phai auth key sai
                and (
                    # Keyword chinh xac tu structured Google API error
                    any(kw in _err_str for kw in ("api_key_invalid", "invalid api key",
                                                   "api key not valid"))
                    # Hoac class SDK ro rang la auth (khong phai ClientError chung chung)
                    or any(kw in _err_class for kw in ("unauthenticatederror",
                                                        "permissiondeniederror",
                                                        "authenticationerror"))
                )
            )

            # Auth transient: co 401/403/permission trong message NHUNG khong chac key hong
            # (co the la gRPC channel reset, SSL session expire, SDK glitch...)
            # Bao gom ca truong hop _is_conn_error = False nhung khong phai definitive
            _is_auth_transient = (
                not _is_429
                and not _is_conn_error
                and not _is_auth_definitive
                and any(kw in _err_str for kw in ("401", "403", "permission", "api key",
                                                   "unauthenticated", "unauthorized"))
            )

            # ── [LOCATION BLOCKED] 400 FAILED_PRECONDITION "User location not supported" ──
            # Tat ca key tren CUNG server alwaysdata bi chan vi vi tri dia ly.
            # Retry cac key khac la vo nghia (same server = same ban) → thoat ngay,
            # set cooldown GEMINI_LOCATION_BLOCK_S, fallback Groq qua router.
            _is_location_blocked = (
                "user location is not supported" in _err_str
                or "location is not supported for the api" in _err_str
            )
            if _is_location_blocked:
                # [PROXY-AWARE] Neu co proxy (CF Worker), location block la bat thuong.
                # Proxy co IP US -> Google khong nen block. Co the proxy gap su co tam thoi.
                # -> Khong set global block; refund RPD + xoay key tiep theo.
                _has_proxy = bool(GEMINI_PROXY_URL) and IS_CLOUD
                try:
                    active_mgr.limiters[key_idx].refund_rpd()
                except Exception:
                    pass
                if _has_proxy:
                    print(f"[SDK] LOCATION BLOCK K{key_idx+1} qua proxy — co the proxy gap su co tam thoi. "
                          f"Khong set global block; xoay sang key tiep theo.")
                    _interruptible_sleep(3)
                    continue
                # Khong co proxy: set global cooldown nhu cu
                _gemini_location_block_until = time.time() + GEMINI_LOCATION_BLOCK_S
                print(f"[SDK] LOCATION BLOCKED K{key_idx+1}: Gemini chan server nay "
                      f"(400 FAILED_PRECONDITION) — thoat ngay, cooldown {GEMINI_LOCATION_BLOCK_S}s, "
                      f"router se dung Groq/fallback.")
                return None

            if _is_recitation:
                print(f"[DEBUG][SDK] RECITATION loi — fallback title_only, tat grounding tam thoi")
                grounding_ok = False
                _disable_grounding_temporarily("RECITATION_sdk", seconds=60)
                _interruptible_sleep(2)
                continue

            # ── [CONN ERROR] Mat mang / SSL / gRPC drop ────────────────────────────
            # Server chua nhan request -> refund RPD + backoff ngan + rebuild client
            if _is_conn_error and not _is_auth_definitive:
                try:
                    active_mgr.limiters[key_idx].refund_rpd()
                    print(f"[RPD] Hoan tra RPD K{key_idx+1} do loi ket noi "
                          f"(day_count={active_mgr.limiters[key_idx].day_count})")
                except Exception:
                    pass
                _conn_wait = min(5 * (attempt + 1), 30)   # 5s, 10s... cap 30s
                print(f"[DEBUG][SDK] Loi ket noi/mang ({_err_name}) K{key_idx+1} "
                      f"— refund RPD, doi {_conn_wait}s roi retry "
                      f"(attempt {attempt+1}/{MAX_RETRIES})")
                print(f"[DEBUG][SDK] Chi tiet: {str(_sdk_timeout_err)[:200]}")
                _interruptible_sleep(_conn_wait)
                continue

            # ── [AUTH DEFINITIVE] Key CHAC CHAN hong — blacklist session ───────────
            # Structured data Google xac nhan api_key_invalid hoac class SDK ro rang
            if _is_auth_definitive:
                print(f"[DEBUG][SDK] AUTH DEFINITIVE K{key_idx+1}: key sai/het han ({_err_name}) "
                      f"— blacklist session 24h")
                _auth_blacklist.add(key_idx)
                active_mgr.limiters[key_idx].last_call_time = time.time() + 86400
                print(f"[DEBUG][SDK] K{key_idx+1} blacklist (tong: {len(_auth_blacklist)} key)")
                if active_mgr.has_available_key_excluding(key_idx):
                    print(f"[DEBUG][SDK] Con key sach — nhay key khac")
                    continue
                if active_tag == "" and not key_manager_fallback.all_rpd_exhausted():
                    print(f"[DEBUG][SDK] {GEMINI_MODEL} het key sach (auth) "
                          f"-> DUNG MODEL DU PHONG: {GEMINI_MODEL_FALLBACK}")
                    active_mgr, active_model, active_tag = (
                        key_manager_fallback, GEMINI_MODEL_FALLBACK, "lite"
                    )
                    continue
                print(f"[DEBUG][SDK] Het key sach — bo qua tin nay")
                return None

            # ── [AUTH TRANSIENT] Auth-looking error nhung KHONG chac key hong ──────
            # Nguyen nhan thuong gap: gRPC channel reset, SSL session expire, SDK glitch.
            # KHONG blacklist, KHONG lock 24h. Chi backoff + refund RPD + rebuild client.
            # Key chi dung khi het RPD that su (quota system tu xu ly).
            if _is_auth_transient:
                _auth_transient_count[key_idx] = _auth_transient_count.get(key_idx, 0) + 1
                _atr_n = _auth_transient_count[key_idx]
                # Exponential backoff: 30s -> 60s -> 120s (cap), tranh goi ngay lai vong lap
                _atr_wait = min(30 * (2 ** (_atr_n - 1)), 120)   # 30, 60, 120, 120, ...
                active_mgr.limiters[key_idx].last_call_time = time.time() + _atr_wait
                try:
                    active_mgr.limiters[key_idx].refund_rpd()
                    print(f"[RPD] Hoan tra RPD K{key_idx+1} do auth transient "
                          f"(day_count={active_mgr.limiters[key_idx].day_count})")
                except Exception:
                    pass
                print(f"[DEBUG][SDK] AUTH TRANSIENT K{key_idx+1} lan {_atr_n} "
                      f"({_err_name}) — doi {_atr_wait}s, rebuild client, retry "
                      f"(attempt {attempt+1}/{MAX_RETRIES})")
                print(f"[DEBUG][SDK] Chi tiet: {str(_sdk_timeout_err)[:200]}")
                _interruptible_sleep(_atr_wait)
                continue   # _build_genai_client() o dau vong lap se tao fresh client

            if _is_400:
                # thinkingConfig khong ho tro hoac grounding loi 400
                if thinking_budget != 0 and any(kw in _err_str for kw in ("thinking", "thinkingbudget", "thinkingconfig")):
                    thinking_budget = 0
                    max_tokens      = 8192
                    print(f"[THINKING][SDK] 400 thinkingConfig loi — fallback mode thuong (tokens=8192)")
                    continue
                if use_url_ctx and "url_context" in _err_str:
                    print(f"[GROUNDING][SDK] url_context 400 — thu lai chi voi google_search")
                    use_url_ctx = False
                    continue
                if grounding_ok and _is_grounding:
                    _disable_grounding_temporarily(f"400_sdk_{_err_name}", seconds=180)
                    grounding_ok = False
                    print(f"[GROUNDING][SDK] Search khong ho tro — tat grounding, retry title_only")
                    continue
                print(f"[DEBUG][SDK] 400 khac, bo qua: {_err_name}: {str(_sdk_timeout_err)[:150]}")
                return None

            if _is_429:
                active_mgr.mark_key_error(key_idx, 429)
                # [FIX #2] Phan loai chinh xac 429: RPD / RPM / TPM / unknown
                # classify_429_error() da in log chi tiet o ben trong.
                _lim_429 = active_mgr.limiters[key_idx]

                if _is_429_rpd:
                    # RPD thuc su (co structured data xac nhan PerDay violation)
                    _lim_429.day_count = _lim_429.rpd_limit  # danh dau het RPD
                    _lim_429.last_call_time = time.time() + 86400  # penalty het ngay
                    _lim_429.unknown_429_count = 0  # reset (da ro loai)
                    print(f"[RPD][SDK] K{key_idx+1} 429 RPD CONFIRMED — het RPD ngay, "
                          f"danh dau exhausted (day_count={_lim_429.day_count}/{_lim_429.rpd_limit})")
                    if active_mgr.has_available_key_excluding(key_idx):
                        print(f"[RPD][SDK] Con key khac — nhay key ngay")
                        continue
                    # [FIX FALLBACK] Vua het key CUOI CUNG cua model hien tai do RPD —
                    # truoc day code return None ngay tai day, KHONG BAO GIO thu model
                    # du phong (chi acquire_next() moi kiem tra fallback qua RuntimeError,
                    # nhung nhanh nay return truoc khi kip goi lai acquire_next()).
                    # Gio: neu dang dung model chinh va model du phong con quota -> nhay.
                    if active_tag == "" and not key_manager_fallback.all_rpd_exhausted():
                        print(f"[RPD][SDK] {GEMINI_MODEL} het RPD toan bo "
                              f"-> DUNG MODEL DU PHONG: {GEMINI_MODEL_FALLBACK}")
                        active_mgr, active_model, active_tag = (
                            key_manager_fallback, GEMINI_MODEL_FALLBACK, "lite"
                        )
                        continue
                    print(f"[RPD][SDK] Het tat ca key co quota (ca model du phong neu co) "
                          f"— bo qua tin nay")
                    return None

                # Kiem tra TPM: dua vao classify result (chinh xac hon string-match)
                _q429_kind = _q429["kind"] if _q429 else "unknown"
                _q429_retry = _q429["retry_delay"] if _q429 else None
                _is_429_tpm = _q429_kind == "tpm"
                # Fallback string-match cho TPM neu classify tra unknown (khong co structured data)
                if not _is_429_tpm and _q429_kind == "unknown":
                    _is_429_tpm = any(kw in _err_str for kw in ("token", "tpm"))

                if _is_429_tpm:
                    _lim_429.unknown_429_count = 0  # TPM ro rang, reset
                    _cur_tpm = _lim_429.current_tpm()
                    _new_ceiling = max(4096, _cur_tpm + _effective_mt - 512)
                    if _lim_429.tpm_ceiling is not None:
                        _new_ceiling = min(_lim_429.tpm_ceiling, _new_ceiling)
                    _lim_429.tpm_ceiling = _new_ceiling
                    print(f"[TPM][SDK] K{key_idx+1} 429 TPM — ceiling={_new_ceiling:,}")

                    # [AUTO GIAM DAN NOI DUNG - TPM] Ngoai ha max_tokens/ceiling
                    # (dieu chinh OUTPUT), giam luon DAU VAO (_gathered_text tu
                    # Tavily, buoc 1) neu do dai noi dung chinh la nguyen nhan
                    # vuot TPM — day la thay doi CHINH theo yeu cau: uu tien FULL
                    # content truoc, chi giam khi that su cham TPM, giam theo
                    # tung nac % (10, 20, 30...) qua _reduce_content_by_pct(),
                    # dung extractive compress de giu lai phan quan trong nhat
                    # thay vi cat tho theo vi tri.
                    if _gathered_text_orig and _tpm_reduction_pct < TPM_AUTO_REDUCE_MAX_PCT:
                        _tpm_reduction_pct = min(
                            _tpm_reduction_pct + TPM_AUTO_REDUCE_STEP_PCT, TPM_AUTO_REDUCE_MAX_PCT
                        )
                        _gathered_text = _reduce_content_by_pct(_gathered_text_orig, _tpm_reduction_pct)
                        full_prompt = _build_full_prompt(_gathered_text)
                        print(f"[TPM][AUTO-REDUCE] Giam noi dung dau vao do TPM: "
                              f"-{_tpm_reduction_pct}% ({len(_gathered_text_orig)} -> "
                              f"{len(_gathered_text)} chars)")

                    if max_tokens > 8192:
                        max_tokens = max(8192, max_tokens // 2)
                    if active_mgr.has_available_key_excluding(key_idx):
                        continue
                    _tpm_wait = int(_q429_retry) if (_q429_retry and _q429_retry <= 120) else 60
                    print(f"[TPM][SDK] Het key sach — cho {_tpm_wait}s cho TPM reset...")
                    _interruptible_sleep(_tpm_wait)
                    continue

                if any(kw in _err_str for kw in ("grounding", "google_search", "url_context", "search", "code_execution")):
                    _disable_grounding_temporarily("tool_quota_429_sdk", seconds=300)
                    grounding_ok = False
                    continue

                # RPM ro rang hoac unknown — xu ly theo classify kind
                if _q429_kind == "rpm":
                    _lim_429.unknown_429_count = 0  # RPM ro rang, reset
                    if active_mgr.has_available_key_excluding(key_idx):
                        print(f"[KEY][SDK] K{key_idx+1} 429 RPM (confirmed) — nhay key ngay")
                        continue
                    # Dung retry_delay tu Google neu co (chinh xac hon backoff cua ta)
                    if _q429_retry and _q429_retry <= 120:
                        _rpm_wait = _q429_retry + random.uniform(1, 3)
                    else:
                        _rpm_wait = min(base_wait * (2 ** attempt) + random.uniform(2, 8), 120)
                    print(f"[KEY][SDK] K{key_idx+1} 429 RPM — het key sach, cho {_rpm_wait:.0f}s...")
                    _interruptible_sleep(_rpm_wait)
                    continue

                # kind == "unknown" — 429 khong xac dinh duoc loai
                _lim_429.unknown_429_count += 1
                _unk_cnt = _lim_429.unknown_429_count
                print(f"[429-UNKNOWN][SDK] K{key_idx+1} 429 mo ho (unknown_429_count={_unk_cnt}/"
                      f"{UNKNOWN_429_ESCALATE_THRESHOLD}) — xu ly nhu RPM tam thoi")

                if _unk_cnt >= UNKNOWN_429_ESCALATE_THRESHOLD:
                    # Nhieu lan 429 mo ho lien tiep: NOT danh dau het RPD (co the sai)
                    # Chi penalty 300s de tranh goi lai ngay, sau do key tu hoi phuc.
                    # [FIX FALSE-RPD] Truoc day: day_count=rpd_limit -> khoa key 24h
                    # -> neu thuc ra la RPM, key sach bi mat ca ngay.
                    # Giai phap moi: chi penalty ngan, KHONG tang day_count.
                    _pen_secs = 300  # 5 phut penalty, du de RPM window clear
                    _lim_429.last_call_time = time.time() + _pen_secs
                    print(f"[429-UNKNOWN][SDK] K{key_idx+1} da {_unk_cnt} lan 429 mo ho lien tiep "
                          f"(>= {UNKNOWN_429_ESCALATE_THRESHOLD}) — penalty {_pen_secs}s "
                          f"(KHONG khoa 24h, tranh false-RPD exhaustion)")
                    if active_mgr.has_available_key_excluding(key_idx):
                        print(f"[429-UNKNOWN][SDK] Con key khac — nhay key ngay")
                        continue
                    print(f"[429-UNKNOWN][SDK] Het key sach — cho {_pen_secs}s roi thu lai")
                    _interruptible_sleep(min(_pen_secs, 120))
                    continue

                # unknown nhung chua dat nguong escalate -> coi nhu RPM, rotate key / backoff
                if active_mgr.has_available_key_excluding(key_idx):
                    print(f"[KEY][SDK] K{key_idx+1} 429 unknown — nhay key ngay")
                    continue
                _wait_time = min(base_wait * (2 ** attempt) + random.uniform(2, 8), 120)
                print(f"[KEY][SDK] K{key_idx+1} 429 unknown — het key sach, cho {_wait_time:.0f}s...")
                _interruptible_sleep(_wait_time)
                continue

            if _is_503 or _is_timeout:
                # [FIX RPD-REFUND] Hoan tra RPD cho key nay:
                # 503 = server qua tai, chua xu ly request.
                # Timeout = server khong phan hoi, chua chac da xu ly.
                # Ca 2 truong hop: API quota CHUA bi tieu thu thuc su.
                try:
                    active_mgr.limiters[key_idx].refund_rpd()
                    print(f"[RPD] Hoan tra RPD K{key_idx+1} do "
                          f"{'503' if _is_503 else 'timeout'} "
                          f"(day_count={active_mgr.limiters[key_idx].day_count})")
                except Exception:
                    pass

                _503_streak += 1 if _is_503 else 0
                _n_keys = len(active_mgr.keys)
                if _is_timeout:
                    _503_streak = 0
                print(f"[DEBUG][SDK] {_err_name} (K{key_idx+1}, 503_streak={_503_streak})")
                if _is_503:
                    # [IS_CLOUD 503 FAST-HANDOFF] Moi lan 503: kiem tra PC status
                    # va thoat ngay neu PC dang chay — de PC xu ly thay (co Groq/Gemini).
                    # [FIX PER-STREAK] Truoc day chi check streak=1. Nay check MOI streak:
                    # neu PC vua bat len trong luc cloud dang retry, handoff ngay luon.
                    if IS_CLOUD:
                        # Re-check PC status moi lan 503 (khong chi streak=1)
                        _pc_now = check_pc_alive_from_gitlab()
                        if _pc_now:
                            print(f"[DEBUG][SDK] 503 streak={_503_streak} (IS_CLOUD, PC=ON) "
                                  f"— THOAT SOM, nhuong cho PC xu ly.")
                            if _gather_out is not None:
                                _gather_out['is_503_handoff'] = True
                            return None
                        else:
                            print(f"[DEBUG][SDK] 503 streak={_503_streak} (IS_CLOUD, PC=OFF) "
                                  f"— cloud tu retry 30s.")
                    # Non-cloud hoac IS_CLOUD+PC_OFF: retry voi 30s wait.
                    print(f"[DEBUG][SDK] 503 (streak={_503_streak}) — cho 30s "
                          f"de server phuc hoi (KHONG nhay key ngay)")
                    _interruptible_sleep(30)
                    # Sau khi cho 30s xong: neu cloud, check lai PC lan nua
                    # (PC co the da bat len trong 30s vua cho)
                    if IS_CLOUD and check_pc_alive_from_gitlab():
                        print(f"[DEBUG][SDK] 503 sau 30s wait — PC vua bat len, handoff ngay.")
                        if _gather_out is not None:
                            _gather_out['is_503_handoff'] = True
                        return None
                    # Chon key tot nhat co the dung luc nay
                    if not active_mgr.has_available_key_excluding(-1):  # -1 = kiem tra tat ca
                        # [FIX FALLBACK] Tuong tu nhanh RPD confirmed — truoc khi bo qua
                        # tin nay, thu nhay sang model du phong neu dang dung model chinh
                        # va model du phong con it nhat 1 key chua het RPD hom nay.
                        if active_tag == "" and not key_manager_fallback.all_rpd_exhausted():
                            print(f"[DEBUG][SDK] {GEMINI_MODEL} het key kha dung (503) "
                                  f"-> DUNG MODEL DU PHONG: {GEMINI_MODEL_FALLBACK}")
                            active_mgr, active_model, active_tag = (
                                key_manager_fallback, GEMINI_MODEL_FALLBACK, "lite"
                            )
                            continue
                        print(f"[DEBUG][SDK] 503: het key kha dung — thoat som")
                        return None
                    continue

                if _is_timeout:
                    if active_mgr.has_available_key_excluding(key_idx):
                        print(f"[DEBUG][SDK] Timeout — con key sach, nhay ngay")
                        continue
                    _interruptible_sleep(5)
                    continue

            # Loi SDK khong xac dinh — log va retry sau delay ngan
            print(f"[DEBUG][SDK] Loi SDK: {_err_name}: {str(_sdk_timeout_err)[:200]}")
            import traceback as _sdk_tb
            print(_sdk_tb.format_exc()[:500])
            _interruptible_sleep(5)
        except Exception as e:
            import traceback
            print(f"[DEBUG] Loi khong mong doi: {type(e).__name__}: {e}")
            print(traceback.format_exc())
            _interruptible_sleep(5)

    print(f"[DEBUG] Het retry ({MAX_RETRIES} attempts)! Bo qua tin nay.")
    return None


def display(db):
    global total_scraped, api_calls, current_task

    os.system('cls' if os.name == 'nt' else 'clear')
    idnt    = math.cos(0)  # = 1.0 (float), dung lam he so trong tinh toan ben duoi
    now_ts  = time.time()

    # [FIX v2] Dung cutoff theo phien giao dich UTC (khong phai VN midnight nua)
    # Chi hien thi tin TU DAU PHIEN HIEN TAI tro di, fallback rolling 12h neu loi
    try:
        _disp_cutoff = _session_cutoff_utc()
        _disp_cutoff_vn = datetime.fromtimestamp(_disp_cutoff, tz=_VN_TZ).strftime('%H:%M VN')
    except Exception:
        _disp_cutoff = now_ts - 43200   # fallback: rolling 12h
        _disp_cutoff_vn = "fallback-12h"
    active = [n for n in db if n.get('status') == 'DONE'
              and isinstance(n.get('timestamp', None), (int, float))
              and (n['timestamp'] >= _disp_cutoff or n['timestamp'] > now_ts)]
    # [FIX SORT] Sort theo pub_ts (gio dang bai THAT) thay vi timestamp noi bo
    # pub_ts = gio dang bai goc tu RSS; timestamp co the = now_ts khi bai qua cu (fix cleanup)
    # Fallback ve timestamp neu pub_ts chua co (tin cu trong DB chua co field nay)
    active.sort(key=lambda x: x.get('pub_ts', x['timestamp']), reverse=True)

    # [FIX HEAT] Dung pub_ts (gio dang bai that) de tinh heat bar 1h
    # tranh truong hop timestamp=now_ts lam tat ca tin cu deu tinh la 'moi trong 1h'
    news_1h  = [n for n in active if (now_ts - n.get('pub_ts', n['timestamp'])) < 3600]
    density  = len(news_1h)
    vach     = min(density // 2, 10)
    h_col    = RED if vach >= 7 else (YELLOW if vach >= 4 else GREEN)
    heat_bar = f"{h_col}[{'|'*vach}{' '*(10-vach)}]{RESET}"

    # ── [SOURCE DIVERSITY WEIGHTING] ────────────────────────────────────────
    # [NANG CAP] Dung TOAN BO tin trong ngay de tinh avg_score thay vi chi 15 tin.
    # Moi source_domain chi contribute 1 tin (tin moi nhat) de tranh overweight 1 narrative.
    # Tin outlier (|diem - median| > 2.5) khong tinh vao avg nhung van hien thi.
    _OUTLIER_THRESHOLD   = 2.5 # diem |tin - median| > nguong nay = outlier, skip khoi avg

    # Buoc 1: chon 1 tin dai dien / domain (tin moi nhat trong TOAN BO active — khong gioi han 15)
    _seen_domains: dict[str, dict] = {}   # domain -> tin dai dien
    for _n in active:
        _dom = (_n.get('source_domain') or 'unknown').lower().strip()
        # Giu tin DAU TIEN gap (active da sort moi nhat -> dau tien = moi nhat cua domain)
        if _dom not in _seen_domains:
            _seen_domains[_dom] = _n

    # Buoc 2: lay toan bo tin da de-duped theo domain (khong cap so luong)
    _diverse_tins = list(_seen_domains.values())

    # Buoc 3: tinh median de xac dinh outlier
    _div_scores = [_n['diem'] for _n in _diverse_tins]
    if _div_scores:
        _sorted_s = sorted(_div_scores)
        _mid      = len(_sorted_s) // 2
        _median   = (_sorted_s[_mid] if len(_sorted_s) % 2 else
                     (_sorted_s[_mid - 1] + _sorted_s[_mid]) / 2.0)
    else:
        _median = 5.0

    # Buoc 4: tinh weighted avg — skip outlier (outlier van hien thi trong danh sach tin)
    weighted_sum, total_weight = 0, 0
    _skipped_outliers = 0
    for _rank, _n in enumerate(_diverse_tins):
        if abs(_n['diem'] - _median) > _OUTLIER_THRESHOLD:
            _skipped_outliers += 1
            continue   # outlier: khong tinh vao avg, van hien thi trong danh sach
        weight        = idnt / (_rank + 1)
        weighted_sum += _n['diem'] * weight
        total_weight += weight

    avg_score = weighted_sum / total_weight if total_weight > 0 else (idnt * 5)
    trend     = "BUY" if avg_score > 6.0 else "SELL" if avg_score < 4.0 else "WAIT"
    t_col     = GREEN if trend == "BUY" else RED if trend == "SELL" else YELLOW

    now            = datetime.now()
    now_str        = now.strftime("%H:%M:%S")

    print(f"{YELLOW}!!!!!!!!!!!!!!!!!!!!!!!! V6: PREDATOR - GEMINI GROUNDING EDITION (TITLE SCAN + AI SELF-SEARCH) !!!!!!!!!!!!!!!!!!!!!!!!{RESET}")
    if TEST_MODE:
        print(f"{BG_RED}  *** TEST MODE ACTIVE - M5 LOCK DISABLED - DAT TEST_MODE=False TRUOC KHI CHAY THAT ***  {RESET}")
    print("=" * 110)

    status_msg = "CRITICAL" if vach >= 7 else ("ACTIVE" if vach >= 4 else "STABLE")
    print(f"@@ {CYAN}NEWS HEAT:{RESET}   {heat_bar} {h_col}{status_msg}{RESET} ({density} elite news/hr)")

    waiting_count = len([i for i in db if i.get('status') == 'WAITING'])
    error_count   = len([i for i in db if i.get('status') == 'ERROR'])
    print(f"@@ {CYAN}MONITOR:{RESET} {YELLOW}{current_task}{RESET} | {CYAN}QUEUE:{RESET} {YELLOW}{waiting_count}{RESET} | {RED}ERROR:{RESET} {RED}{error_count}{RESET} | {CYAN}CALLS:{RESET} {YELLOW}{api_calls}{RESET}")

    f_count = max(0, total_scraped - session_elite)
    # [DIVERSITY] Hien thi so tin thuc su tinh vao avg (sau diversity filter + outlier skip)
    _div_tins_used = len(_diverse_tins) - _skipped_outliers
    _div_info = (f" | {CYAN}AVG-SRC:{RESET} {_div_tins_used}/{len(active)} tins"
                 + (f" {YELLOW}({_skipped_outliers} outlier skip){RESET}" if _skipped_outliers else ""))
    print(f"@@ {CYAN}PERFORMANCE:{RESET} Scraped: {total_scraped} | {GREEN}Elite: {session_elite}{RESET} | {RED}Filtered: {f_count}{RESET}{_div_info}")
    print(f"@@ {CYAN}KEYS ({len(GEMINI_API_KEYS)}) [{GEMINI_MODEL}]:{RESET}  {key_manager.status_all()} | MinDelay: {MIN_DELAY_BETWEEN_CALLS}s")
    # [MODEL DU PHONG] Chi hien them dong nay khi model chinh da het RPD (dang/co the dung du phong)
    if key_manager.all_rpd_exhausted():
        print(f"@@ {CYAN}KEYS DU PHONG ({len(GEMINI_API_KEYS)}) [{GEMINI_MODEL_FALLBACK}]:{RESET}  {key_manager_fallback.status_all()}")

    session_raw      = get_session_context()
    m                = re.search(r'\[SESSION:\s*([^\[|]+)', session_raw)
    session_name_only = m.group(1).strip().rstrip(']').strip() if m else "UNKNOWN"
    print(f"@@ {CYAN}STATUS:{RESET} {t_col}{trend}{RESET} | {CYAN}AVG:{RESET} {t_col}{round(avg_score, 2)}{RESET} | {now_str} | {CYAN}SESSION:{RESET} {MAGENTA}{session_name_only}{RESET} | {CYAN}TIN TU:{RESET} {MAGENTA}{_disp_cutoff_vn}{RESET}")
    print("=" * 110)

    # [CLOUD IDLE] Khi PC dang chay: cloud (alwaysdata) chi in header,
    # an danh sach tin tranh log rac. Khi cloud chay doc lap (PC tat): in full.
    if IS_CLOUD and _pc_alive_cache:
        print(f"[DISPLAY] PC dang chay — {BOT_ENV} idle, an danh sach tin de giam log.")
        print("=" * 110)
        return

    for i, n in enumerate(active[:20]):
        color = GREEN if n['diem'] > 7 else (RED if n['diem'] < 4 else YELLOW)
        tag   = f"{BG_GREEN}[HOT BUY]{RESET} " if n['diem'] > 8.5 else (f"{BG_RED}[HOT SELL]{RESET} " if n['diem'] < 1.5 else "")

        fm       = n.get('fetch_mode', '?')
        fm_color = GREEN if fm == 'grounded' else (YELLOW if fm in ('grounded_sim', 'compressed') else RED)
        fm_label = {'grounded': 'GRND', 'grounded_sim': 'GSIM', 'full': 'FULL',
                    'compressed': 'CMPR', 'title_only': 'TITL'}.get(fm, fm[:4].upper())
        fm_tag   = f"[{fm_color}{fm_label}{RESET}]"

        print(f"No.{i+1:02} | [{color}{n['diem']:0.1f}{RESET}] {fm_tag} | {n['vn_pub']} | {tag}{n['title'][:75]}")
        summary_text = remove_accents(n.get('summary', 'No summary available'))
        print(f"      >> AI: {CYAN}{summary_text}{RESET}")
        print("-" * 110)


# ============================================================
# [GITLAB UPLOADER]
# Upload file DB tin tuc len GitLab sau moi vong xu ly.
# Su dung GitLab Files API (PUT = create or update).
# ============================================================

# [UPLOAD DEDUP] Cache MD5 hash cua tung file da upload len GitLab.
# Key = gitlab_path (ten file trong repo), Value = md5 hex string.
# Neu noi dung file khong doi → skip upload → tiet kiem bang thong.
_gitlab_upload_hash_cache: dict = {}  # {gitlab_path: md5_hex}

import hashlib as _hashlib

def _file_md5(path: str) -> str:
    """Tinh MD5 cua file, tra ve hex string."""
    h = _hashlib.md5()
    with open(path, 'rb') as _f:
        for chunk in iter(lambda: _f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _gitlab_upload_file(local_path: str, gitlab_path: str = None) -> bool:
    """
    Upload 1 file len GitLab repository.
    local_path  : duong dan file tren may (vd: "xauusd_m5_news.json")
    gitlab_path : duong dan trong repo (mac dinh = ten file)
    Tra ve True neu thanh cong, False neu that bai.
    """
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        print("[GITLAB] SKIP: chua dat GITLAB_TOKEN hoac GITLAB_PROJECT_ID")
        return False

    if not os.path.exists(local_path):
        print(f"[GITLAB] File khong ton tai: {local_path}")
        return False

    import base64 as _b64
    gitlab_path = gitlab_path or os.path.basename(local_path)
    encoded_path = urllib.parse.quote(gitlab_path, safe='')

    with open(local_path, 'rb') as f:
        content_b64 = _b64.b64encode(f.read()).decode()

    # [UPLOAD DEDUP] So sanh MD5 voi lan upload truoc — skip neu noi dung khong doi
    _gpath_key = gitlab_path or os.path.basename(local_path)
    try:
        _current_md5 = _file_md5(local_path)
        _cached_md5  = _gitlab_upload_hash_cache.get(_gpath_key, "")
        if _current_md5 == _cached_md5:
            # Noi dung y chang → khong upload, tiet kiem bang thong
            return True  # Xem nhu thanh cong (du lieu da dong bo truoc do)
    except Exception:
        pass  # Loi tinh MD5 → cu upload binh thuong, an toan

    url_check = (
        f"{GITLAB_API_BASE}/projects/{urllib.parse.quote(GITLAB_PROJECT_ID, safe='')}/"
        f"repository/files/{encoded_path}"
    )
    headers = {"PRIVATE-TOKEN": GITLAB_TOKEN, "Content-Type": "application/json"}

    # Kiem tra file da ton tai chua (GET) de chon PUT vs POST
    try:
        r_check = requests.get(
            url_check,
            params={"ref": GITLAB_BRANCH},
            headers=headers,
            timeout=15,
            verify=False,
        )
        file_exists = r_check.status_code == 200
    except Exception as e:
        print(f"[GITLAB] Loi kiem tra file: {e}")
        return False

    payload = {
        "branch":         GITLAB_BRANCH,
        "content":        content_b64,
        "encoding":       "base64",
        "commit_message": (
            f"[V88-Bot] Auto-update {gitlab_path} "
            f"at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        ),
    }

    method = "PUT" if file_exists else "POST"
    # [FIX 3] Retry 3 lan cho loi reference conflict (GitLab concurrent write / stale ref)
    for _upload_attempt in range(3):
        try:
            resp = requests.request(
                method,
                url_check,
                headers=headers,
                json=payload,
                timeout=20,
                verify=False,
            )
            if resp.status_code in (200, 201):
                print(f"[GITLAB] Upload OK ({method}): {gitlab_path} | status={resp.status_code}")
                # Cap nhat hash cache sau khi upload thanh cong
                try:
                    _gitlab_upload_hash_cache[_gpath_key] = _current_md5
                except Exception:
                    pass
                return True
            # Loi 400 reference conflict: re-fetch last_commit_id va thu lai
            if resp.status_code == 400 and 'reference' in resp.text.lower() and _upload_attempt < 2:
                print(f"[GITLAB] Ref conflict ({resp.status_code}) attempt {_upload_attempt+1} — re-fetch va thu lai...")
                try:
                    r2 = requests.get(url_check, params={'ref': GITLAB_BRANCH}, headers=headers, timeout=10, verify=False)
                    if r2.status_code == 200:
                        _last_commit = r2.json().get('last_commit_id', '')
                        if _last_commit:
                            payload['last_commit_id'] = _last_commit
                except Exception:
                    pass
                time.sleep(1 * (_upload_attempt + 1))
                continue
            print(f"[GITLAB] Upload loi ({method}): {resp.status_code} | {resp.text[:200]}")
            return False
        except Exception as e:
            print(f"[GITLAB] Exception khi upload (attempt {_upload_attempt+1}): {e}")
            if _upload_attempt < 2:
                time.sleep(2)
    return False


def save_db(db: list, *, retries: int = 3, delay: float = 0.5) -> bool:
    """
    [ATOMIC SAVE] Ghi DB xuong disk an toan.

    Uu diem so voi json.dump() truc tiep:
      - Atomic: ghi vao file .tmp truoc, rename sau -> KHONG BAO GIO corrupt DB
        du process bi kill / cloud restart giua chung.
      - Retry: thu lai 3 lan neu ghi loi (cloud /tmp doi khi busy).
      - Centralized: 1 ham duy nhat -> de maintain, de debug.

    Su dung:
        save_db(db)          # ghi binh thuong
        ok = save_db(db)     # kiem tra ket qua neu can
    """
    tmp_path = DB_FILE + ".tmp"
    for attempt in range(1, retries + 1):
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(db, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, DB_FILE)   # atomic tren Linux/Windows
            return True
        except Exception as e:
            print(f"[SAVE-DB] Loi lan {attempt}/{retries}: {e}")
            if attempt < retries:
                time.sleep(delay)
    # Het retry — ghi thang de cuoi cung co du lieu
    try:
        with open(DB_FILE, 'w', encoding='utf-8') as f:
            json.dump(db, f, ensure_ascii=False, indent=2)
        print("[SAVE-DB] Fallback ghi thang OK (khong atomic)")
        return True
    except Exception as e2:
        print(f"[SAVE-DB] CRITICAL: Khong the luu DB: {e2}")
        return False


_db_sync_last_ts:  float = 0.0    # throttle cho merge-upload
_DB_SYNC_MIN_GAP:  float = 10.0   # toi thieu 10s giua 2 lan merge-upload

# [BANDWIDTH OPT] Cloud throttle: chi upload DB len GitLab moi N giay (tren cloud)
# PC khong bi anh huong. force=True luon bypass.
# Override qua env: DB_SYNC_THROTTLE_S (default 300 = 5 phut)
_DB_CLOUD_THROTTLE_S: float = float(os.environ.get("DB_SYNC_THROTTLE_S", "300"))
_db_cloud_last_upload_ts: float = 0.0  # tracking lan upload cloud gan nhat


def gitlab_sync_db(db: list = None, *, force: bool = False):
    """
    Upload DB + eval history + blacklist len GitLab.

    [READ-MERGE-WRITE v2 — DB SYNC CHUAN]
    Khi co db reference:
      1. Download phien ban hien tai tu GitLab
      2. Merge voi local db (STATUS > FETCH_MODE > TIMESTAMP)
         → DONE+grounded (Gemini cloud) luon thang DONE+title_only (Groq PC)
      3. Luu merged xuong disk (cap nhat db[:] in-place)
      4. Upload merged len GitLab
    Dam bao PC va cloud KHONG bao gio ghi de du lieu cua nhau.

    force=True: bo qua throttle (dung cho 503-handoff, cloud-idle, ...)
    """
    global _db_sync_last_ts, _db_cloud_last_upload_ts
    if not GITLAB_TOKEN:
        return

    # ── [BANDWIDTH OPT] Cloud throttle: skip upload DB neu chua den gio ─
    # Chi ap dung IS_CLOUD va khi co db reference. force=True luon bypass.
    if IS_CLOUD and db is not None and not force:
        _now_throttle = time.time()
        if _now_throttle - _db_cloud_last_upload_ts < _DB_CLOUD_THROTTLE_S:
            _remaining = int(_DB_CLOUD_THROTTLE_S - (_now_throttle - _db_cloud_last_upload_ts))
            # Skip hoan toan (ca DB lau eval blacklist) — tat ca se duoc upload o lan tiep
            # Khong log de tranh spam; chi hien luc debug
            return
    # ─────────────────────────────────────────────────────────────────────

    # ── DB: Read-Merge-Write ──────────────────────────────────────────────
    if db is not None and GITLAB_PROJECT_ID:
        _now = time.time()
        if not force and (_now - _db_sync_last_ts < _DB_SYNC_MIN_GAP):
            # Throttle: khong merge-upload qua day
            pass  # van upload plain (see below)
        else:
            _db_gitlab_name = os.path.basename(DB_FILE)
            try:
                # 1. Download
                _raw = _gitlab_download_file(_db_gitlab_name)
                if _raw:
                    _remote = json.loads(_raw.decode('utf-8'))
                    # 2. Tinh cutoff
                    try:
                        _cutoff = _session_cutoff_utc()
                    except Exception:
                        _cutoff = _now - 43200
                    # 3. Merge
                    _n_before = len(db)
                    _merged   = _db_merge_two(db, _remote, _cutoff, _now)
                    _n_after  = len(_merged)
                    # 4. Cap nhat in-place + luu
                    db[:] = _merged
                    save_db(db)
                    print(f"[DB-SYNC] Read-Merge-Write OK: "
                          f"local={_n_before} + remote={len(_remote)} → {_n_after} tin")
                    # 5. Upload merged
                    _gitlab_upload_file(DB_FILE, _db_gitlab_name)
                    _db_sync_last_ts = _now
                    if IS_CLOUD:
                        _db_cloud_last_upload_ts = _now  # reset cloud throttle timer
                    # Khong can upload lai o cuoi -> return sau eval/blacklist
                    # (fall-through xu ly eval + blacklist phia duoi)
                else:
                    # GitLab chua co file (lan dau) — upload thang
                    save_db(db)
                    _gitlab_upload_file(DB_FILE, _db_gitlab_name)
                    _db_sync_last_ts = _now
                    if IS_CLOUD:
                        _db_cloud_last_upload_ts = _now  # reset cloud throttle timer
            except Exception as _se:
                print(f"[DB-SYNC] Loi merge: {_se} — fallback upload local")
                save_db(db)
                try:
                    _gitlab_upload_file(DB_FILE)
                except Exception:
                    pass

    elif os.path.exists(DB_FILE):
        # Khong co db reference: upload plain nhu cu
        _gitlab_upload_file(DB_FILE)

    # ── Eval history (khong can merge) ───────────────────────────────────
    if os.path.exists(PATH_EVAL_HISTORY):
        _gitlab_upload_file(PATH_EVAL_HISTORY)

    # ── Blacklist ─────────────────────────────────────────────────────────
    try:
        save_blacklist(force=False)
    except Exception as _bl_err:
        print(f"[BLACKLIST] Loi save trong gitlab_sync_db: {_bl_err}")


# ============================================================
# [CLOUD BACKUP] Backup cuon chieu DB len GitLab — chi chay tren cloud
#
# Muc tieu: cloud restart bat ky luc nao -> INIT keo backup moi nhat ve,
# KHONG mat tin da xu ly. Tranh re-process tin cu (ton Gemini quota).
#
# Thiet ke cuon chieu (rotating backup):
#   - N_SLOTS = 3 slot: backup_0.json, backup_1.json, backup_2.json
#   - Moi lan ghi: xoay slot (0->1->2->0) de luon co nhieu phien ban
#   - Ghi vao slot hien tai, khong bao gio xoa slot cu truoc khi ghi xong
#   - Tong dung luong: 3 ban sao DB -> khong tang vo han
#
# Tan suat ghi:
#   - _CLOUD_BACKUP_INTERVAL = 180s (3 phut) — du de khong mat nhieu
#   - Khong ghi sau moi tin (giam commit GitLab, tranh rate limit)
#
# Khi INIT (cloud/alwaysdata restart):
#   - Thu doc tung slot tu moi nhat den cu nhat
#   - Slot nao doc duoc va co tin hop le -> dung luon, khong thu tiep
#   - Merge voi gitlab_pull_db binh thuong sau do
#
# Chi cloud (alwaysdata) moi dung (PC chu dong, khong can):
#   IS_CLOUD la dieu kien bat buoc trong moi ham
# ============================================================

_CLOUD_BACKUP_N_SLOTS    = 3      # So slot cuon chieu
_CLOUD_BACKUP_INTERVAL   = 180    # Ghi backup moi 3 phut
_cloud_backup_last_ts    = 0.0    # Timestamp lan backup gan nhat
_cloud_backup_slot_idx   = 0      # Slot hien tai (0, 1, 2)

def _render_backup_path(slot: int) -> str:
    """Ten file backup tren GitLab theo slot index."""
    return f"render_backup_{slot}.json"


def cloud_backup_save(db: list) -> bool:
    """
    [RENDER ONLY] Ghi DB vao slot hien tai tren GitLab (cuon chieu).
    Tra ve True neu thanh cong, False neu that bai hoac khong phai Render.

    Cuon chieu: slot_idx tang dan (0->1->2->0...) sau moi lan ghi thanh cong.
    Moi slot luu them metadata: timestamp ghi, so tin, session cutoff.
    """
    global _cloud_backup_last_ts, _cloud_backup_slot_idx

    if not IS_CLOUD:
        return False
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return False
    if not db:
        return False

    now = time.time()
    if now - _cloud_backup_last_ts < _CLOUD_BACKUP_INTERVAL:
        return False   # Chua den gio backup

    slot      = _cloud_backup_slot_idx % _CLOUD_BACKUP_N_SLOTS
    slot_name = _render_backup_path(slot)

    # Dong goi backup: DB + metadata de kiem tra tinh hop le khi restore
    try:
        cutoff_utc = _session_cutoff_utc()
    except Exception:
        cutoff_utc = now - 43200

    payload = {
        "meta": {
            "saved_ts":    now,
            "saved_iso":   datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "saved_vn":    datetime.now(tz=_VN_TZ).strftime("%Y-%m-%d %H:%M:%S VN"),
            "slot":        slot,
            "n_records":   len(db),
            "cutoff_utc":  cutoff_utc,
            "version":     "render_backup_v1",
        },
        "db": db,
    }

    # Ghi ra /tmp, upload len GitLab
    tmp_path = f"/tmp/render_backup_{slot}.json.tmp"
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        print(f"[CLOUD-BACKUP] Loi ghi tmp: {e}")
        return False

    ok = _gitlab_upload_file(tmp_path, slot_name)
    try:
        os.remove(tmp_path)
    except Exception:
        pass

    if ok:
        _cloud_backup_last_ts  = now
        _cloud_backup_slot_idx = (slot + 1) % _CLOUD_BACKUP_N_SLOTS
        now_vn = datetime.now(tz=_VN_TZ).strftime("%H:%M:%S")
        print(f"[CLOUD-BACKUP] Slot {slot} ({slot_name}) — "
              f"{len(db)} tin | {now_vn} VN | next slot -> {_cloud_backup_slot_idx}")
        return True
    else:
        print(f"[CLOUD-BACKUP] Upload that bai slot {slot} — giu slot_idx, thu lai sau")
        return False


def cloud_backup_restore() -> list | None:
    """
    [CLOUD ONLY] Doc backup moi nhat tu GitLab khi INIT.
    Thu lan luot cac slot tu moi nhat den cu nhat.
    Tra ve list DB neu thanh cong, None neu tat ca slot deu that bai.

    Kiem tra hop le:
      - Phai la dict co key 'meta' va 'db'
      - 'db' phai la list khong rong
      - saved_ts phai trong vong 24h (tranh keo backup qua cu)
      - Co it nhat 1 record hop le (co timestamp + title)

    [FIX v2]
      - Sau khi restore thanh cong: cap nhat _cloud_backup_slot_idx = (slot_found + 1) % N
        Tranh lan save tiep theo ghi de slot moi nhat bang noi dung cu hon.
      - Loc cutoff phien hien tai (_session_cutoff_utc) truoc khi tra ve:
        Dam bao tin cu hon phien luon bi loai, ke ca khi gitlab_pull_db fail.
    """
    global _cloud_backup_slot_idx

    if not IS_CLOUD:
        return None
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return None

    now = time.time()
    MAX_AGE_S = 86400   # Backup qua 24h: bo qua, khong dang tin cay

    # Thu tung slot theo thu tu: slot moi nhat truoc
    # _cloud_backup_slot_idx tro den slot SE DUOC GHI TIEP THEO
    # -> slot moi nhat = (slot_idx - 1) % N
    checked = []
    for i in range(_CLOUD_BACKUP_N_SLOTS):
        slot = (_cloud_backup_slot_idx - 1 - i) % _CLOUD_BACKUP_N_SLOTS
        slot_name = _render_backup_path(slot)
        checked.append(slot_name)

        raw = _gitlab_download_file(slot_name)
        if not raw:
            print(f"[CLOUD-BACKUP] Slot {slot} ({slot_name}): khong tai duoc — thu slot ke")
            continue

        try:
            payload = json.loads(raw.decode('utf-8'))
        except Exception as e:
            print(f"[CLOUD-BACKUP] Slot {slot}: JSON loi ({e}) — thu slot ke")
            continue

        # Kiem tra cau truc
        if not isinstance(payload, dict) or 'meta' not in payload or 'db' not in payload:
            print(f"[CLOUD-BACKUP] Slot {slot}: cau truc sai — thu slot ke")
            continue

        meta   = payload['meta']
        db_bak = payload['db']

        if not isinstance(db_bak, list) or len(db_bak) == 0:
            print(f"[CLOUD-BACKUP] Slot {slot}: db rong — thu slot ke")
            continue

        saved_ts = meta.get('saved_ts', 0)
        age_s    = now - saved_ts
        if age_s > MAX_AGE_S:
            print(f"[CLOUD-BACKUP] Slot {slot}: qua cu ({age_s/3600:.1f}h > 24h) — thu slot ke")
            continue

        # [FIX v2] Loc theo session cutoff TRUOC KHI kiem tra so luong record hop le.
        # Dam bao tin cu hon phien hien tai luon bi loai ngay tai day,
        # ke ca khi gitlab_pull_db fail o buoc sau.
        try:
            _cutoff = _session_cutoff_utc()
        except Exception:
            _cutoff = now - 43200   # fallback: 12h truoc
        db_bak_filtered = [n for n in db_bak
                           if isinstance(n, dict)
                           and isinstance(n.get('timestamp', None), (int, float))
                           and (n['timestamp'] >= _cutoff or n['timestamp'] > now + 300)]
        _dropped_cutoff = len(db_bak) - len(db_bak_filtered)
        if _dropped_cutoff > 0:
            _cutoff_vn = datetime.fromtimestamp(_cutoff, tz=_VN_TZ).strftime('%H:%M VN')
            print(f"[CLOUD-BACKUP] Slot {slot}: loc cutoff {_cutoff_vn} "
                  f"-> bo {_dropped_cutoff} tin cu, giu {len(db_bak_filtered)} tin")

        # Dem record hop le (co timestamp + title) sau khi da loc cutoff
        valid_records = [n for n in db_bak_filtered
                         if isinstance(n.get('title', ''), str)
                         and len(n.get('title', '').strip()) > 0]
        if len(valid_records) == 0:
            print(f"[CLOUD-BACKUP] Slot {slot}: khong co record hop le sau loc cutoff — thu slot ke")
            continue

        saved_vn = meta.get('saved_vn', '?')
        print(f"[CLOUD-BACKUP] Restore tu slot {slot} ({slot_name}): "
              f"{len(valid_records)} tin hop le | luu luc {saved_vn} | age={age_s/60:.0f}p")

        # [FIX v2] Cap nhat slot_idx de lan save tiep theo ghi vao slot KE TIEP (khong ghi de slot nay).
        # Vi du: restore tu slot 2 -> slot_idx = (2+1)%3 = 0 -> save tiep theo vao slot 0.
        _cloud_backup_slot_idx = (slot + 1) % _CLOUD_BACKUP_N_SLOTS
        print(f"[CLOUD-BACKUP] slot_idx cap nhat -> {_cloud_backup_slot_idx} "
              f"(save tiep theo vao slot {_cloud_backup_slot_idx})")
        return valid_records

    print(f"[CLOUD-BACKUP] Tat ca {_CLOUD_BACKUP_N_SLOTS} slot deu that bai "
          f"({', '.join(checked)}) — dung DB local + gitlab_pull binh thuong")
    return None


def _gitlab_download_file(gitlab_path: str) -> bytes | None:
    """Tai noi dung 1 file tu GitLab. Tra ve bytes hoac None."""
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return None
    encoded_path = urllib.parse.quote(gitlab_path, safe='')
    proj_encoded = urllib.parse.quote(GITLAB_PROJECT_ID, safe='')
    url = (f"{GITLAB_API_BASE}/projects/{proj_encoded}"
           f"/repository/files/{encoded_path}/raw")
    try:
        r = requests.get(
            url,
            params={"ref": GITLAB_BRANCH},
            headers={"PRIVATE-TOKEN": GITLAB_TOKEN},
            timeout=15,
            verify=False,
        )
        if r.status_code == 200:
            return r.content
        print(f"[GITLAB-DL] {gitlab_path} status={r.status_code} — bo qua")
        return None
    except Exception as e:
        print(f"[GITLAB-DL] Loi tai {gitlab_path}: {e}")
        return None


def _processing_claims_local_path() -> str:
    """Duong dan local cua processing_claims.json — cung quy uoc voi DB_FILE
    (cloud dung /tmp/, PC dung thu muc hien tai)."""
    _dir = os.path.dirname(DB_FILE)
    return os.path.join(_dir, PROCESSING_CLAIMS_FILENAME) if _dir else PROCESSING_CLAIMS_FILENAME


def pull_processing_claims() -> dict:
    """
    [AUTO - CROSS-INSTANCE CLAIM] Tai processing_claims.json tu GitLab —
    dict {title: {"by": "PC"/"ALWAYSDATA", "ts": epoch}} cho biet tin nao
    dang duoc instance nao xu ly. Tra ve {} neu chua co file / loi / chua
    dat GitLab (an toan — coi nhu khong co claim nao, hanh vi cu khong doi).
    """
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return {}
    raw = _gitlab_download_file(PROCESSING_CLAIMS_FILENAME)
    if not raw:
        return {}
    try:
        _claims = json.loads(raw.decode('utf-8'))
        return _claims if isinstance(_claims, dict) else {}
    except Exception as e:
        print(f"[CLAIM] Loi parse processing_claims.json: {e} — coi nhu khong co claim")
        return {}


def push_processing_claims(claims: dict) -> bool:
    """
    [AUTO - CROSS-INSTANCE CLAIM] Ghi claims dict xuong local roi upload len
    GitLab. Loi khong lam crash bot — chi la mat 1 nhip dong bo claim, se tu
    dong dung o lan pull/push ke tiep.
    """
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return False
    try:
        _local_path = _processing_claims_local_path()
        with open(_local_path, 'w', encoding='utf-8') as f:
            json.dump(claims, f, ensure_ascii=False)
        return _gitlab_upload_file(_local_path, PROCESSING_CLAIMS_FILENAME)
    except Exception as e:
        print(f"[CLAIM] Loi push processing_claims.json: {e}")
        return False


def filter_out_claimed_by_other_instance(candidate_indices: list, db: list) -> list:
    """
    [AUTO - CROSS-INSTANCE CLAIM] Loc bo khoi danh sach index nhung tin dang
    duoc INSTANCE KHAC (PC hoac ALWAYSDATA — khac BOT_ENV cua chinh minh)
    claim va claim do con "tuoi" (< PROCESSING_CLAIM_STALE_S giay). Tin claim
    boi CHINH MINH, hoac claim da qua han, hoac khong co claim -> giu lai
    binh thuong. Loi pull claim (mang, GitLab down...) -> tra ve nguyen ban
    khong loc gi (an toan, khong chan xu ly).
    """
    try:
        _claims = pull_processing_claims()
    except Exception as e:
        print(f"[CLAIM] Loi pull claims (bo qua loc, xu ly binh thuong): {e}")
        return candidate_indices

    if not _claims:
        return candidate_indices

    _now = time.time()
    _kept = []
    _skipped_titles = []
    for _i in candidate_indices:
        _title = db[_i].get('title', '')
        _c = _claims.get(_title)
        if (_c and _c.get('by') != BOT_ENV
                and (_now - _c.get('ts', 0)) < PROCESSING_CLAIM_STALE_S):
            _skipped_titles.append(_title[:50])
            continue
        _kept.append(_i)

    if _skipped_titles:
        print(f"[CLAIM] Bo qua {len(_skipped_titles)} tin dang duoc instance khac xu ly: "
              f"{_skipped_titles[:3]}{'...' if len(_skipped_titles) > 3 else ''}")
    return _kept


# ── DB merge helper (dung chung boi gitlab_pull_db VA gitlab_sync_db) ──────
def _db_merge_two(local_db: list, remote_db: list, cutoff_ts: float, now_ts: float = 0) -> list:
    """
    Merge hai DB lists thanh mot DB thong nhat.
    Thu tu uu tien khi cung title:
      1. STATUS: DONE > ERROR > WAITING
      2. FETCH_MODE: grounded > grounded_sim > title_only  (khi cung status)
      3. TIMESTAMP: moi hon thang  (khi cung status + fetch_mode)
    Tranh Groq (title_only) tren PC de boc ket qua Gemini (grounded) cua cloud.
    [CUTOFF] Chi giu tin tu phien hien tai (>= cutoff_ts).
    """
    _now = now_ts or time.time()
    def _valid(n):
        ts = n.get('timestamp', 0)
        return isinstance(ts, (int, float)) and (ts >= cutoff_ts or ts > _now)

    local_valid  = [n for n in local_db  if _valid(n)]
    remote_valid = [n for n in remote_db if _valid(n)]

    STATUS_RANK = {'DONE': 2, 'ERROR': 1, 'WAITING': 0, 'PERM_ERROR': 1}
    FETCH_RANK  = {'grounded': 3, 'grounded_sim': 2, 'title_only': 1, '': 0}

    merged: dict = {}
    # remote_valid truoc: uu tien remote neu tieu chi bang nhau
    for news in (remote_valid + local_valid):
        key = news.get('title', '').lower().strip()
        if not key:
            continue
        if key not in merged:
            merged[key] = news
        else:
            exist = merged[key]
            rs  = STATUS_RANK.get(news.get('status',  'WAITING'), 0)
            es_ = STATUS_RANK.get(exist.get('status', 'WAITING'), 0)
            if rs > es_:
                merged[key] = news                          # status tot hon
            elif rs == es_:
                rf  = FETCH_RANK.get(news.get('fetch_mode',  ''), 0)
                ef_ = FETCH_RANK.get(exist.get('fetch_mode', ''), 0)
                if rf > ef_:
                    merged[key] = news                      # fetch_mode tot hon
                elif rf == ef_:
                    # [CONTENT PROTECT] Uu tien full_content DAI HON truoc —
                    # tranh Render (truncated 500c) ghi de PC (full content).
                    _news_clen  = len(news.get('full_content',  '') or '')
                    _exist_clen = len(exist.get('full_content', '') or '')
                    if _news_clen > _exist_clen + 50:        # news co content dai hon ro rang
                        merged[key] = news
                    elif _exist_clen <= _news_clen + 50:     # content tuong duong -> moi hon thang
                        if news.get('timestamp', 0) > exist.get('timestamp', 0):
                            merged[key] = news

    # [FIX CONTENT UPGRADE] Post-merge: neu winner bi truncated nhung
    # co 1 version khac co full content (dai hon) -> upgrade winner.
    _all_by_key: dict = {}
    for _src in (remote_valid + local_valid):
        _k = _src.get('title', '').lower().strip()
        if _k not in _all_by_key:
            _all_by_key[_k] = []
        _all_by_key[_k].append(_src)
    for _k, _winner in merged.items():
        if not _winner.get('_content_truncated'):
            continue
        _w_clen = len(_winner.get('full_content', '') or '')
        for _alt in _all_by_key.get(_k, []):
            _a_clen = len(_alt.get('full_content', '') or '')
            if _a_clen > _w_clen + 50 and not _alt.get('_content_truncated'):
                # Alt co full content that su — upgrade winner
                _winner['full_content']       = _alt['full_content']
                _winner['_content_truncated'] = False
                _winner.pop('_content_full_len', None)
                break

    # [FIX _cached_gather + summary] Post-merge: dam bao _cached_gather va summary
    # 503-handoff khong bi mat khi merge.
    # Bug: remote (cu, khong co cache, summary="Waiting for AI grounding...")
    # duoc insert truoc → local (moi, co cache, summary="Cloud 503 — cho PC xu ly")
    # co cung status/fetch/timestamp → khong replace → cache + summary bi mat.
    # Fix: copy _cached_gather va summary tu version nao co cache (la version moi nhat
    # sau handoff), tranh mat du lieu Phase 1 khi merge voi GitLab version cu.
    _all_sources = remote_valid + local_valid
    for _src in _all_sources:
        _src_key = _src.get('title', '').lower().strip()
        if _src_key not in merged:
            continue
        _winner = merged[_src_key]
        # Copy _cached_gather tu bat ky version nao co no
        if _src.get('_cached_gather') and not _winner.get('_cached_gather'):
            _winner['_cached_gather'] = _src['_cached_gather']
        # Copy summary 503-handoff cung tu version co _cached_gather (de PC biet)
        # [FIX] Chi copy khi winner CHUA DONE — neu da DONE thi AI da co summary
        # that su, KHONG duoc ghi de bang "Cloud 503 — cho PC xu ly".
        if (_src.get('_cached_gather')
                and 'Cloud 503' in _src.get('summary', '')
                and 'Cloud 503' not in _winner.get('summary', '')
                and _winner.get('status') != 'DONE'):
            _winner['summary'] = _src['summary']

    return sorted(merged.values(), key=lambda x: x.get('timestamp', 0), reverse=True)



def gitlab_pull_db(local_db: list, now_ts: float) -> list:
    """
    Tai xauusd_m5_news.json tu GitLab va MERGE voi DB local.
    Uu tien: DONE > ERROR > WAITING; cung status -> grounded > title_only -> moi hon thang.
    """
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        print("[GITLAB-PULL] Chua dat token/project — dung DB local")
        return local_db

    print("[GITLAB-PULL] Dang tai DB tu GitLab...")
    _db_gitlab_name = os.path.basename(DB_FILE)
    raw = _gitlab_download_file(_db_gitlab_name)
    if not raw:
        print("[GITLAB-PULL] Khong tai duoc DB — dung DB local")
        return local_db

    try:
        remote_db = json.loads(raw.decode('utf-8'))
        print(f"[GITLAB-PULL] DB remote: {len(remote_db)} tin")
    except Exception as e:
        print(f"[GITLAB-PULL] Loi parse: {e} — dung DB local")
        return local_db

    # Tinh cutoff theo phien giao dich (nhat quan voi cleanup + display)
    try:
        _pull_cutoff = _session_cutoff_utc()
        _cutoff_str  = datetime.fromtimestamp(_pull_cutoff, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        _cutoff_vn   = datetime.fromtimestamp(_pull_cutoff, tz=_VN_TZ).strftime('%H:%M VN')
        print(f"[GITLAB-PULL] Cutoff phien UTC: {_cutoff_str} (= {_cutoff_vn})")
    except Exception:
        _pull_cutoff = now_ts - 43200
        _cutoff_str  = "fallback-12h"
        _cutoff_vn   = "fallback-12h"

    _n_local  = sum(1 for n in local_db  if isinstance(n.get('timestamp', 0), (int, float)) and (n.get('timestamp', 0) >= _pull_cutoff))
    _n_remote = sum(1 for n in remote_db if isinstance(n.get('timestamp', 0), (int, float)) and (n.get('timestamp', 0) >= _pull_cutoff))
    print(f"[GITLAB-PULL] local={_n_local} remote={_n_remote} (cutoff {_cutoff_str} = {_cutoff_vn})")

    result = _db_merge_two(local_db, remote_db, _pull_cutoff, now_ts)
    print(f"[GITLAB-PULL] Sau merge: {len(result)} tin")
    return result


# ============================================================
# [PC HEARTBEAT SENDER]
# Bot tren PC gui heartbeat len GitLab (ghi file heartbeat.json)
# dinh ky moi 60s de alwaysdata.com biet PC dang chay.
# alwaysdata.com doc heartbeat.json tu GitLab; neu PC active -> cloud idle.
# PC tat -> heartbeat bi xoa -> cloud tiep tuc xu ly binh thuong.
# ============================================================
# [PC SINGLE-INSTANCE LOCK — PID FILE]
# Dam bao chi co 1 process PC chay cung 1 luc.
# Tranh truong hop CrashRestarter.Popen() spawn process con song song,
# hoac user chay bot 2 lan → 2 process cung gui heartbeat.
# ============================================================

_PC_PID_FILE = "bot_pc.pid"

def _is_pid_alive(pid: int) -> bool:
    """Kiem tra PID co dang chay khong (cross-platform)."""
    try:
        os.kill(pid, 0)   # signal 0 = chi kiem tra, khong gui gi
        return True
    except (OSError, ProcessLookupError):
        return False
    except Exception:
        return False


def _acquire_pc_instance_lock():
    """
    [PC STARTUP] Kiem tra + gianh quyen chay doc quyen.
    - Neu PID file ton tai va PID do van song: kill no (tuong duong 'take over')
    - Ghi PID hien tai vao file
    Chi chay khi BOT_ENV == 'PC'.
    """
    if BOT_ENV != "PC":
        return
    my_pid = os.getpid()
    # Doc PID cu (neu co)
    if os.path.exists(_PC_PID_FILE):
        try:
            with open(_PC_PID_FILE, "r") as _f:
                old_pid = int(_f.read().strip())
            if old_pid != my_pid and _is_pid_alive(old_pid):
                print(f"[PID-LOCK] Phat hien instance cu PID={old_pid} van chay — dang kill...", flush=True)
                try:
                    import signal as _sig
                    os.kill(old_pid, _sig.SIGTERM)
                    time.sleep(1.5)   # cho no tat
                    if _is_pid_alive(old_pid):
                        import ctypes
                        ctypes.windll.kernel32.TerminateProcess(
                            ctypes.windll.kernel32.OpenProcess(1, False, old_pid), 0
                        )
                    print(f"[PID-LOCK] Instance cu PID={old_pid} da bi tat", flush=True)
                except Exception as _ke:
                    print(f"[PID-LOCK] Canh bao: khong kill duoc PID={old_pid}: {_ke}", flush=True)
            elif old_pid == my_pid:
                pass  # restart trong cung process (hiem)
            else:
                print(f"[PID-LOCK] PID={old_pid} (cu) da tat — ghi de PID moi", flush=True)
        except Exception as _pe:
            print(f"[PID-LOCK] Doc PID file loi: {_pe} — ghi de", flush=True)
    # Ghi PID hien tai
    try:
        with open(_PC_PID_FILE, "w") as _f:
            _f.write(str(my_pid))
        print(f"[PID-LOCK] Ghi PID={my_pid} vao {_PC_PID_FILE} OK", flush=True)
    except Exception as _we:
        print(f"[PID-LOCK] Canh bao: khong ghi duoc PID file: {_we}", flush=True)


def _release_pc_instance_lock():
    """[PC SHUTDOWN] Xoa PID file khi tat."""
    if BOT_ENV != "PC":
        return
    try:
        if os.path.exists(_PC_PID_FILE):
            # Chi xoa neu file chua PID cua chinh minh (tranh xoa PID cua process khac)
            with open(_PC_PID_FILE, "r") as _f:
                stored = int(_f.read().strip())
            if stored == os.getpid():
                os.remove(_PC_PID_FILE)
                print(f"[PID-LOCK] Da giai phong PID file: {_PC_PID_FILE}", flush=True)
    except Exception as _re:
        print(f"[PID-LOCK] Loi giai phong PID file: {_re}", flush=True)


_hb_last_sent: float = 0.0
_HB_INTERVAL  = 60   # Gui heartbeat moi 60s: cloud check moi 90s, 60s la du tuoi, giam commit GitLab

def send_pc_heartbeat():
    """
    Ghi file heartbeat.json len GitLab voi timestamp hien tai.
    Chi chay khi BOT_ENV == 'PC' va GITLAB_TOKEN duoc dat.
    [PID GUARD]      Neu PID file khong con thuoc process nay → bo qua (ghost).
    [PLATFORM GUARD] Neu khong phai Windows → skip du BOT_ENV=PC
                     (bao ve khi cloud chua dat BOT_ENV → default 'PC').
    """
    global _hb_last_sent
    if BOT_ENV != "PC":
        return
    # [PLATFORM SAFETY] Double-check OS: alwaysdata=Linux, PC=Windows.
    # Neu muon chay PC tren Linux, phai dat BOT_ENV=PC ro rang trong env.
    import platform as _plat
    if _plat.system() != "Windows":
        return
    if not GITLAB_TOKEN:
        return
    if _shutdown_done:
        return   # Khong gui sau khi da shutdown
    if time.time() - _hb_last_sent < _HB_INTERVAL:
        return
    # [PID GUARD] Dam bao chinh minh la instance hop le
    try:
        if os.path.exists(_PC_PID_FILE):
            with open(_PC_PID_FILE, "r") as _f:
                stored_pid = int(_f.read().strip())
            if stored_pid != os.getpid():
                print(f"[HEARTBEAT] Ghost process (my PID={os.getpid()} != stored={stored_pid}) — skip", flush=True)
                return
    except Exception:
        pass   # Neu doc loi → van gui (an toan hon)

    hb_data = json.dumps({
        "ts":  time.time(),
        "env": "PC",
        "iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    tmp_path = "/tmp/v88_heartbeat.json" if os.name != 'nt' else "v88_heartbeat_tmp.json"
    try:
        with open(tmp_path, 'w') as f:
            f.write(hb_data)
        ok = _gitlab_upload_file(tmp_path, "heartbeat.json")
        if ok:
            _hb_last_sent = time.time()
            print("[HEARTBEAT] PC heartbeat -> GitLab OK")
        try:
            os.remove(tmp_path)
        except Exception:
            pass
    except Exception as e:
        print(f"[HEARTBEAT] Loi gui heartbeat: {e}")


# ============================================================
# [PC SHUTDOWN — XOA HEARTBEAT + RESTART HF]
# ============================================================

def _delete_heartbeat_from_gitlab():
    """Xoa heartbeat.json tren GitLab khi PC tat."""
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return
    encoded_path = urllib.parse.quote("heartbeat.json", safe='')
    proj_encoded = urllib.parse.quote(GITLAB_PROJECT_ID, safe='')
    url = f"{GITLAB_API_BASE}/projects/{proj_encoded}/repository/files/{encoded_path}"
    try:
        resp = requests.delete(
            url,
            headers={"PRIVATE-TOKEN": GITLAB_TOKEN},
            json={"branch": GITLAB_BRANCH, "commit_message": "[V88-Bot] PC shutdown — remove heartbeat"},
            timeout=10, verify=False,
        )
        if resp.status_code in (200, 204):
            print("[SHUTDOWN] Xoa heartbeat.json tren GitLab OK")
        else:
            print(f"[SHUTDOWN] Xoa heartbeat loi: {resp.status_code}")
    except Exception as e:
        print(f"[SHUTDOWN] Loi xoa heartbeat: {e}")


def _wake_cloud_service():
    """
    PC vua tat -> ping URL cua Service alwaysdata (ALWAYSDATA_APP_URL) de bao
    hieu service tiep tuc xu ly ngay (khong doi PC-check timeout).

    Service alwaysdata KHONG bi sleep (alwaysdata tu giam sat/tu restart), nen
    ping nay khong bat buoc de "danh thuc", nhung van huu ich de bao cho vong
    lap ben do biet PC vua tat va co the chuyen sang xu ly ngay thay vi cho
    het CLOUD_IDLE_SLEEP giay.

    Chi goi khi CLOUD_APP_URL duoc dat va BOT_ENV == 'PC'. Ten ham giu nguyen
    "_wake_cloud_service" de tuong thich nguoc voi cac cho da goi no (chi con
    dung cho alwaysdata — alwaysdata.com da bi go bo).
    """
    if not CLOUD_APP_URL:
        print("[SHUTDOWN] ALWAYSDATA_APP_URL chua dat "
              "— bo qua wake cloud (van chay binh thuong, chi la khong bao som).")
        return
    ping_url = CLOUD_APP_URL.rstrip('/') + '/ping'
    for attempt in range(1, 4):   # thu toi da 3 lan
        try:
            resp = requests.get(ping_url, timeout=20, verify=False)
            if resp.status_code == 200:
                print(f"[SHUTDOWN] Wake cloud OK (attempt {attempt}): {ping_url}")
                return
            print(f"[SHUTDOWN] Wake cloud HTTP {resp.status_code} (attempt {attempt})")
        except Exception as e:
            print(f"[SHUTDOWN] Wake cloud loi (attempt {attempt}): {e}")
        if attempt < 3:
            time.sleep(3)
    print("[SHUTDOWN] Wake cloud: het retry — se tu tiep tuc o chu ky check tiep theo")


_shutdown_done = False   # flag chong goi on_pc_shutdown nhieu lan

def on_pc_shutdown():
    """
    Goi khi bot PC tat. Chi chay khi BOT_ENV == PC.
    [FIX] _shutdown_done flag: dam bao chi chay 1 lan du atexit + signal + finally
          cung keo duoc.
    Quy trinh:
      1. Xoa heartbeat.json tren GitLab -> cloud biet PC da ngung
      2. Ping URL cloud -> cloud tiep tuc xu ly ngay (co ALWAYSDATA_APP_URL)
    """
    global _shutdown_done
    if BOT_ENV != "PC":
        return
    if _shutdown_done:
        return
    _shutdown_done = True
    print("[SHUTDOWN] PC bot dang tat — xoa heartbeat va wake cloud...")
    # [BLACKLIST PERSIST] Force-save blacklist truoc khi tat de khong mat data
    try:
        save_blacklist(force=True)
        print("[SHUTDOWN] Blacklist da luu truoc khi tat OK")
    except Exception as _bl_sd_err:
        print(f"[SHUTDOWN] Canh bao: Khong luu duoc blacklist: {_bl_sd_err}")
    _delete_heartbeat_from_gitlab()
    _release_pc_instance_lock()   # [PID-LOCK] Giai phong sau khi xoa heartbeat
    _wake_cloud_service()


import atexit as _hf_atexit
_hf_atexit.register(on_pc_shutdown)
# NOTE: SIGTERM/SIGINT/SIGBREAK duoc xu ly boi _setup_signal_handlers() ben duoi (unified handler).
# Handler do goi on_pc_shutdown() + set _shutdown_requested + raise SystemExit(0) — du cho ca PC lan cloud.

# ── [WINDOWS] SetConsoleCtrlHandler — bat X tren PowerShell/CMD ─────────────
# Ctrl+C  -> CTRL_C_EVENT      (0) — da co SIGINT o tren
# Ctrl+Break -> CTRL_BREAK_EVENT (1) — da co SIGBREAK o tren
# Nhan X  -> CTRL_CLOSE_EVENT  (2) — CHI co qua ctypes, SIGBREAK KHONG bat duoc
# Logoff  -> CTRL_LOGOFF_EVENT (5)
# Shutdown-> CTRL_SHUTDOWN_EVENT(6)
# Windows cho toi da ~5 giay de xu ly CTRL_CLOSE_EVENT truoc khi force-kill.
if _platform.system() == "Windows":
    try:
        import ctypes, ctypes.wintypes as _wt

        _CTRL_CLOSE_EVENT    = 2
        _CTRL_LOGOFF_EVENT   = 5
        _CTRL_SHUTDOWN_EVENT = 6
        _HandlerRoutine = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_ulong)

        def _win_console_handler(event):
            if event in (_CTRL_CLOSE_EVENT, _CTRL_LOGOFF_EVENT, _CTRL_SHUTDOWN_EVENT):
                print(f"[SHUTDOWN] Windows console event {event} — cleanup...")
                on_pc_shutdown()
                # Block ~4s: Windows force-kill sau 5s, can du thoi gian upload GitLab
                import time as _t; _t.sleep(4)
            return False  # False = chuyen event xuong handler ke tiep (cho phep tat)

        _win_handler_ref = _HandlerRoutine(_win_console_handler)  # giu ref tranh GC
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_handler_ref, True)
        print("[SHUTDOWN] Windows SetConsoleCtrlHandler da dang ky OK")
    except Exception as _e:
        print(f"[SHUTDOWN] Khong dang ky duoc SetConsoleCtrlHandler: {_e}")


# ============================================================
# [CLOUD AUTO-PAUSE / THROTTLE]
# alwaysdata.com kiem tra heartbeat.json tren GitLab.
# Neu PC dang chay (heartbeat < 3 phut): cloud throttle (ngu sau, khong xu ly).
# Neu PC ngung > 3 phut: cloud tiep tuc chay binh thuong.
#
# Logic PC <-> cloud:
#   PC BAT  : gui heartbeat len GitLab moi 60s
#             -> cloud doc heartbeat, phat hien PC dang chay
#             -> cloud ngu sau (CLOUD_IDLE_SLEEP giay), khong xu ly tin
#             -> cloud van giu /ping server song (monitoring ben ngoai neu co)
#
#   PC TAT  : on_pc_shutdown() xoa heartbeat tren GitLab + wake ping cloud
#             -> cloud check GitLab: heartbeat gone -> tiep tuc xu ly binh thuong
#             -> alwaysdata Service khong bi sleep (tu giam sat)
# ============================================================

# _PC_ALIVE_THRESHOLD da xoa: khong dung timestamp nua, chi check file ton tai hay khong
CLOUD_IDLE_SLEEP   = 30   # Idle du lau de khong bi loop lien tuc khi PC dang chay on dinh

def check_pc_alive_from_gitlab() -> bool:
    """
    Kiem tra PC co dang chay khong bang cach xem heartbeat.json co TON TAI tren GitLab khong.

    Logic don gian, chac chan, khong phu thuoc timestamp:
      - PC BAT  : send_pc_heartbeat() UPLOAD heartbeat.json len GitLab dinh ky (moi 30s)
      - PC TAT  : on_pc_shutdown() XOA heartbeat.json khoi GitLab
      - Cloud check:
          200 (file CO)  = PC dang chay -> True
          404 (file KHONG CO) = PC da tat  -> False

    Khong so sanh age/timestamp nua -> khong co false negative do GitLab lag.
    """
    global _pc_alive_cache
    if not GITLAB_TOKEN or not GITLAB_PROJECT_ID:
        return False

    encoded_path = urllib.parse.quote("heartbeat.json", safe='')
    proj_encoded = urllib.parse.quote(GITLAB_PROJECT_ID, safe='')
    url = f"{GITLAB_API_BASE}/projects/{proj_encoded}/repository/files/{encoded_path}/raw"
    try:
        r = requests.get(
            url,
            params={"ref": GITLAB_BRANCH},
            headers={"PRIVATE-TOKEN": GITLAB_TOKEN},
            timeout=10,
            verify=False,
        )
        if r.status_code == 200:
            # File ton tai = PC dang chay
            # Log age de debug nhung KHONG dung de quyet dinh
            try:
                data = json.loads(r.text)
                age  = time.time() - float(data.get("ts", 0))
                print(f"[HB-CHECK] heartbeat.json TON TAI — PC dang chay (HB age: {age:.0f}s)")
            except Exception:
                print(f"[HB-CHECK] heartbeat.json TON TAI — PC dang chay")
            _pc_alive_cache = True
            return True
        elif r.status_code == 404:
            # File khong ton tai = PC da tat (on_pc_shutdown da xoa file)
            print(f"[HB-CHECK] heartbeat.json KHONG TON TAI (404) — PC da tat")
            _pc_alive_cache = False
            return False
        else:
            # Loi mang / GitLab down -> an toan: gia su PC ngung de cloud tiep tuc
            print(f"[HB-CHECK] GitLab tra status={r.status_code} — gia su PC ngung")
            _pc_alive_cache = False
            return False
    except Exception as e:
        print(f"[HB-CHECK] Loi ket noi GitLab: {e} — gia su PC ngung")
        _pc_alive_cache = False
        return False


def cloud_check_and_maybe_idle():
    """
    [AUTO - GENERALIZED 2026-07] Cloud (ALWAYSDATA): kiem tra PC heartbeat.
    Chi chay khi IS_CLOUD (BOT_ENV == RENDER hoac ALWAYSDATA).

    Logic moi (gon, chinh xac):
      - Heartbeat TON TAI  -> PC dang chay -> cloud idle ngay (return).
        Vong lap chinh goi periodic_cloud_check() dinh ky se check lai sau.
      - Heartbeat KHONG CO -> PC tat hoac chua bat.
        Doi toi da CLOUD_IDLE_SLEEP giay (chunk 15s) xem PC co bat len khong.
        Neu PC bat len trong thoi gian cho -> thoat som.
        Neu het gio ma van khong thay PC -> cloud tiep tuc chay binh thuong.

    Ly do KHONG dem thoi gian khi PC dang chay:
      Heartbeat ton tai la du chac chan. Khong can dem 120s them, vua thua vua lam
      log nhieu. Cloud idle ngay, vong lap se check lai o chu ky tiep theo.
    """
    if not IS_CLOUD:
        return
    print(f"[CLOUD-CHECK] BOT_ENV={BOT_ENV} | GITLAB_TOKEN={'SET' if GITLAB_TOKEN else 'MISSING'}")
    print("[CLOUD-CHECK] Kiem tra PC heartbeat...")

    if check_pc_alive_from_gitlab():
        # Heartbeat ton tai -> PC dang chay -> cloud idle ngay, khong lam gi them
        print("[CLOUD-CHECK] PC DANG CHAY — cloud idle, cho chu ky check tiep theo.")
        return

    # Heartbeat khong co -> PC tat hoac chua bat
    if IS_CRON_MODE:
        print("[CLOUD-CHECK] PC KHONG CHAY — cron mode tiep tuc ngay.")
        return

    # Doi toi da CLOUD_IDLE_SLEEP giay, check lai moi 15s de phat hien PC bat len som
    print(f"[CLOUD-CHECK] PC KHONG CHAY — cho toi da {CLOUD_IDLE_SLEEP}s "
          f"(chunk 15s) xem PC co bat len khong...")
    _idle_start = time.time()
    _CHUNK      = 15
    while time.time() - _idle_start < CLOUD_IDLE_SLEEP:
        time.sleep(_CHUNK)
        if check_pc_alive_from_gitlab():
            print(f"[CLOUD-CHECK] PC BAT LEN sau {time.time()-_idle_start:.0f}s — "
                  f"cloud idle, cho chu ky check tiep theo.")
            return
        print(f"[CLOUD-CHECK] Van chua thay PC ({time.time()-_idle_start:.0f}s / {CLOUD_IDLE_SLEEP}s)...")
    print(f"[CLOUD-CHECK] Het {CLOUD_IDLE_SLEEP}s, PC van chua bat — cloud tiep tuc chay binh thuong.")


# ============================================================
# [CLOUD PERIODIC PC CHECK — trong vong lap chinh]
# Cu _PC_CHECK_INTERVAL giay cloud kiem tra lai PC.
# Neu PC bat len luc nao do -> cloud tu dong idle.
# ============================================================

_last_pc_check: float = 0.0
_PC_CHECK_INTERVAL    = 90   # cloud check PC moi 90s (HB gui moi 30s → 3 lan HB trong 1 chu ky check)

# ============================================================
# ============================================================
# [DB AUTO-CLEANUP v2] Don tin khong phai hom nay (theo VN timezone).
#
# THAY DOI SO VOI v1:
#   - Cutoff = 00:00:00 VN hom nay (thay vi rolling 24h).
#     -> Dam bao chi giu tin TRONG NGAY GIAO DICH HIEN TAI.
#     -> AI context/scoring luon dung ngay, tranh tin hom qua lam nhieu.
#   - Validate tung record truoc khi giu: loai record corrupt/thieu field.
#   - Self-healing: neu cleanup throw Exception, tu dong retry lan 2 voi
#     fallback logic don gian (rolling 24h) de bot khong bi dung.
#   - _cleanup_consecutive_errors: dem loi lien tiep, neu >= 3 thi force
#     reset DB ve [] (cuc doan) de tranh bot bi treo mai mai.
#   - Log day du: bao nhieu tin giu, bao nhieu xoa, next cleanup luc may gio VN.
#   - _DB_CLEANUP_INTERVAL = 300s (5 phut): check thuong xuyen hon,
#     dam bao tin cu duoc don ngay sau khi qua nua dem.
# ============================================================

_last_db_cleanup: float        = 0.0
_DB_CLEANUP_INTERVAL: int      = 300    # Check moi 5 phut
_cleanup_consecutive_errors: int = 0   # Self-healing: dem loi lien tiep
_MAX_CLEANUP_ERRORS: int        = 3    # Sau N loi: force reset DB de tiep tuc chay

# ── [CLEANUP BLACKLIST v2 — TIME-AWARE] ──────────────────────────────────────
# Van de goc: cleanup xoa tin cu khoi DB, nhung RSS Google van tra ve cac tin do.
# Vong scan ke tiep thay tin "moi" (khong con trong DB) -> luu lai -> cleanup xoa tiep -> loop.
#
# Van de v1 (chi loc title): tin cung tieu de NHUNG KHAC NGAY (vd: "Gold price falls today"
# xuat hien moi ngay) bi block oan -> miss tin moi hop le.
#
# Giai phap v2 (TIME-AWARE):
#   - Luu tuple (title_key, pub_ts) thay vi chi title_key.
#   - pub_ts = Unix timestamp UTC cua tin (float) — nhat quan voi toan bo bot.
#   - SCAN check: chi block khi CA title LAN timestamp cung phien (>= session_cutoff).
#   - Tin cung tieu de nhung KHAC PHIEN (timestamp < session_cutoff) -> KHONG block.
#
# Khong dung DD/MM string — cung ngay ma khac phien thi noi dung khac hoàn toan.
# So sanh truc tiep timestamp vs session_cutoff: chinh xac, nhat quan, tranh bug ranh gioi ngay.
# Set nay chi ton tai trong session hien tai (reset khi bot restart = session moi).
# ─────────────────────────────────────────────────────────────────────────────

# Dict: title_key (str) -> set of pub_ts (float, Unix timestamp UTC)
# Vi du: {"gold price falls today": {1716556800.0, 1716560400.0}}
# -> Block khi title trung VA pub_ts >= session_cutoff (cung phien).
# -> Cho phep cung title nhung khac phien (pub_ts < session_cutoff) scan binh thuong.
_cleaned_titles: dict = {}          # {title_key: set_of_pub_timestamps}
_CLEANED_TITLES_MAX  = 500          # Gioi han so title_key de tranh memory leak


def _cleaned_titles_add(title: str, pub_ts: float) -> None:
    """
    Them 1 entry vao blacklist cleanup (title + timestamp UTC).
    pub_ts: Unix timestamp UTC cua tin — luu truc tiep, khong doi sang DD/MM.
    Block check sau nay dung: any(ts >= session_cutoff) trong set timestamps.

    [LRU FIX] Khi vuot _CLEANED_TITLES_MAX: xoa entry co max(ts) NHO NHAT
    (tuc la tin cu nhat, it kha nang con hieu luc), KHONG phai xoa theo FIFO.
    Ly do: FIFO xoa theo thu tu chen vao dict — entry quan trong (tin vua cleanup)
    co the nam o dau dict va bi xoa trong khi entry cu hon lai duoc giu lai.
    LRU theo max-ts dam bao giu lai cac entry gan nhat, bao ve dedup tot nhat.
    """
    global _cleaned_titles
    title_key = title.lower().strip()
    if not title_key:
        return
    if title_key not in _cleaned_titles:
        _cleaned_titles[title_key] = set()
    _cleaned_titles[title_key].add(float(pub_ts))

    # [LRU FIX] Trim neu vuot gioi han — xoa entry co max(ts) nho nhat (cu nhat)
    if len(_cleaned_titles) > _CLEANED_TITLES_MAX:
        _target = len(_cleaned_titles) - _CLEANED_TITLES_MAX + (_CLEANED_TITLES_MAX // 10)
        # Sap xep theo max timestamp tang dan: entry cu nhat o dau
        _sorted_keys = sorted(
            _cleaned_titles.keys(),
            key=lambda k: max(_cleaned_titles[k]) if _cleaned_titles[k] else 0.0
        )
        for _k in _sorted_keys[:_target]:
            del _cleaned_titles[_k]


def _is_in_cleaned_blacklist(title: str, pub_ts: float) -> bool:
    """
    Kiem tra tin co trong blacklist cleanup khong, THEO CA TITLE LAN PHIEN.

    Tra ve True (block) chi khi:
      - title_key co trong _cleaned_titles, VA
      - pub_ts cua tin nay >= session_cutoff (cung phien voi it nhat 1 entry da luu).

    Tin cung tieu de nhung KHAC PHIEN (pub_ts < session_cutoff) -> False -> scan binh thuong.
    Khong dung DD/MM: cung ngay ma khac phien thi noi dung khac hoàn toan.
    """
    title_key = title.lower().strip()
    if title_key not in _cleaned_titles:
        return False
    try:
        session_cutoff = _session_cutoff_utc()
    except Exception:
        return False
    # Block khi tin nay cung phien (pub_ts >= session_cutoff)
    # VA da co it nhat 1 entry trong blacklist cung phien (ts >= session_cutoff)
    if pub_ts < session_cutoff:
        return False   # Tin khac phien -> cho qua
    return any(ts >= session_cutoff for ts in _cleaned_titles[title_key])



# ============================================================
# [DEDUP BLACKLIST PERSIST] Luu/tai blacklist qua restart bot
#
# Van de: khi bot restart, _cleaned_titles mat sach -> RSS tra tin cu -> bot xu ly lai.
# Giai phap: persist blacklist ra file JSON local + sync len GitLab.
#
# Thiet ke:
#   - File: BLACKLIST_FILE (dedup_blacklist.json)
#   - Format: {"session_cutoff": float, "entries": {"title_key": [ts1, ts2, ...]}}
#             ts = Unix timestamp UTC (float) cua tin — KHONG dung DD/MM string.
#   - Khi SAVE  : ghi file local -> upload GitLab (nhu DB_FILE)
#   - Khi LOAD  : doc GitLab truoc, fallback local; loc bo ts < session_cutoff
#   - Don dep   : moi lan load/save deu loc timestamp het hieu luc theo _session_cutoff_utc()
#                 -> file khong bao gio tang vo han
#   - Interval  : save moi _BLACKLIST_SAVE_INTERVAL giay (default 120s), khong save tung lan
#   - Cai dat nhe: chi JSON nho, khong anh huong performance
# ============================================================

_BLACKLIST_SAVE_INTERVAL = 120    # Luu blacklist moi 120s, tranh spam GitLab commit
_blacklist_last_saved: float = 0.0


def _blacklist_to_dict() -> dict:
    """
    Chuyen _cleaned_titles (dict title->set_of_timestamps) sang format JSON-serializable.
    Loc bo entry khong co timestamp nao >= session_cutoff (het hieu luc) de giu file gon.
    Format: {"title_key": [ts1, ts2, ...]} — timestamp UTC float.
    """
    try:
        cutoff    = _session_cutoff_utc()
        cutoff_vn = datetime.fromtimestamp(cutoff, tz=_VN_TZ)

        entries = {}
        for title_key, ts_set in _cleaned_titles.items():
            # Chi giu cac timestamp van con trong phien hien tai
            valid_ts = [ts for ts in ts_set if ts >= cutoff]
            if valid_ts:
                entries[title_key] = sorted(valid_ts)   # list float de JSON serialize

        return {
            "session_cutoff": cutoff,
            "cutoff_vn":      cutoff_vn.strftime('%Y-%m-%d %H:%M VN'),
            "saved_ts":       time.time(),
            "saved_vn":       datetime.now(tz=_VN_TZ).strftime('%Y-%m-%d %H:%M:%S VN'),
            "n_entries":      len(entries),
            "entries":        entries,
        }
    except Exception as e:
        print(f"[BLACKLIST] _blacklist_to_dict loi: {e}")
        return {}


def _blacklist_from_dict(data: dict) -> int:
    """
    Tai _cleaned_titles tu dict da doc tu file.
    Loc bo timestamp cu hon session_cutoff hien tai (het hieu luc).
    Tra ve so luong entry (title_key) da nap thanh cong.
    """
    global _cleaned_titles
    if not isinstance(data, dict) or 'entries' not in data:
        return 0
    try:
        cutoff = _session_cutoff_utc()

        loaded  = 0
        skipped = 0
        raw_entries = data.get('entries', {})
        for title_key, ts_list in raw_entries.items():
            if not title_key or not isinstance(ts_list, list):
                continue
            # Chi giu timestamp van con trong phien hien tai
            valid = set(float(ts) for ts in ts_list
                        if isinstance(ts, (int, float)) and float(ts) >= cutoff)
            if valid:
                if title_key not in _cleaned_titles:
                    _cleaned_titles[title_key] = set()
                _cleaned_titles[title_key].update(valid)
                loaded += 1
            else:
                skipped += 1

        # [LRU FIX] Trim neu can — xoa entry co max(ts) nho nhat (cu nhat), KHONG phai FIFO
        if len(_cleaned_titles) > _CLEANED_TITLES_MAX:
            _overflow = len(_cleaned_titles) - _CLEANED_TITLES_MAX + (_CLEANED_TITLES_MAX // 10)
            _sorted_keys = sorted(
                _cleaned_titles.keys(),
                key=lambda k: max(_cleaned_titles[k]) if _cleaned_titles[k] else 0.0
            )
            for _k in _sorted_keys[:_overflow]:
                del _cleaned_titles[_k]

        return loaded
    except Exception as e:
        print(f"[BLACKLIST] _blacklist_from_dict loi: {e}")
        return 0


def save_blacklist(force: bool = False) -> bool:
    """
    Ghi blacklist xuong file local va upload GitLab.
    - force=False : chi save neu da qua _BLACKLIST_SAVE_INTERVAL giay
    - force=True  : save ngay lap tuc (dung khi shutdown hoac cleanup)
    Tra ve True neu save thanh cong.
    """
    global _blacklist_last_saved
    now = time.time()
    if not force and (now - _blacklist_last_saved) < _BLACKLIST_SAVE_INTERVAL:
        return False   # Chua den gio, bo qua

    if not _cleaned_titles:
        return False   # Khong co gi de luu

    data = _blacklist_to_dict()
    if not data or not data.get('entries'):
        return False

    tmp_path = BLACKLIST_FILE + ".tmp"
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, BLACKLIST_FILE)
    except Exception as e:
        print(f"[BLACKLIST] Loi ghi file: {e}")
        try: os.remove(tmp_path)
        except Exception: pass
        return False

    _blacklist_last_saved = now
    n = data.get('n_entries', 0)
    print(f"[BLACKLIST] Saved local OK: {n} entries -> {BLACKLIST_FILE}")

    # Upload len GitLab (best-effort, khong block neu loi)
    if GITLAB_TOKEN and GITLAB_PROJECT_ID:
        try:
            _gitlab_upload_file(BLACKLIST_FILE, os.path.basename(BLACKLIST_FILE))
        except Exception as _gle:
            print(f"[BLACKLIST] GitLab upload loi: {_gle} (da luu local OK)")

    return True


def load_blacklist() -> int:
    """
    Tai blacklist khi bot khoi dong.
    Thu tu: GitLab (moi nhat) -> local file (fallback).
    Loc bo entry cu hon session_cutoff hien tai.
    Tra ve so luong entry da nap vao _cleaned_titles.
    """
    global _cleaned_titles

    # Thu 1: tai tu GitLab
    raw_gitlab = None
    if GITLAB_TOKEN and GITLAB_PROJECT_ID:
        try:
            raw_gitlab = _gitlab_download_file(os.path.basename(BLACKLIST_FILE))
        except Exception as _e:
            print(f"[BLACKLIST] GitLab download loi: {_e}")

    if raw_gitlab:
        try:
            data = json.loads(raw_gitlab.decode('utf-8'))
            loaded = _blacklist_from_dict(data)
            saved_vn = data.get('saved_vn', '?')
            print(f"[BLACKLIST] Load tu GitLab OK: {loaded} entries hieu luc | saved: {saved_vn}")
            return loaded
        except Exception as e:
            print(f"[BLACKLIST] GitLab parse loi: {e} — thu local")

    # Thu 2: tai tu file local
    if os.path.exists(BLACKLIST_FILE):
        try:
            with open(BLACKLIST_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            loaded = _blacklist_from_dict(data)
            saved_vn = data.get('saved_vn', '?')
            print(f"[BLACKLIST] Load tu local OK: {loaded} entries hieu luc | saved: {saved_vn}")
            return loaded
        except Exception as e:
            print(f"[BLACKLIST] Local parse loi: {e} — bat dau blacklist trong")

    print("[BLACKLIST] Khong co file blacklist — bat dau session moi (blacklist trong)")
    return 0


def _validate_news_record(n: dict) -> bool:
    """
    Kiem tra record hop le truoc khi giu lai trong DB.
    Tra ve True neu record du dung de xu ly, False neu bi corrupt.
    """
    if not isinstance(n, dict):
        return False
    ts = n.get('timestamp', None)
    if ts is None or not isinstance(ts, (int, float)):
        return False
    title = n.get('title', '')
    if not isinstance(title, str) or len(title.strip()) == 0:
        return False
    return True


def _cleanup_old_news(db: list) -> tuple[list, int]:
    """
    [v3 - SESSION UTC] Loc bo tin TRUOC DAU PHIEN GIAO DICH HIEN TAI (UTC/GMT chuan)
    va tin bi corrupt.

    Nguyen tac:
      - CURRENT SESSION : timestamp >= dau phien hien tai (UTC) -> GIU LAI
      - STALE           : timestamp <  dau phien hien tai (UTC) -> XOA
      - FUTURE          : timestamp >  now + 300s (loi parse)   -> GIU, khong xoa nham
      - CORRUPT         : record khong hop le                    -> XOA, log canh bao

    Lich phien (UTC) dung lam cutoff:
      00:00-08:00 UTC (07:00-15:00 VN) = Asian Session   -> cutoff 00:00 UTC
      08:00-13:00 UTC (15:00-20:00 VN) = London Session  -> cutoff 08:00 UTC
      13:00-22:00 UTC (20:00-05:00 VN) = NY Session      -> cutoff 08:00 UTC (giu ca London)
      22:00-00:00 UTC (05:00-07:00 VN) = Off-hours       -> cutoff 22:00 UTC

    Hien thi:
      - Log thoi gian cutoff theo gio VN de de doc
      - Tin co vn_pub hien thi theo gio VN (khong thay doi)

    Self-healing:
      - Neu bat ky buoc nao raise Exception -> fallback sang rolling-12h logic
      - fallback cung fail -> tra ve db goc nguyen ven (khong xoa gi)
    """
    global _cleanup_consecutive_errors

    now = time.time()

    # ── Buoc 1: Validate tung record, loai corrupt ────────────────────────
    valid_db    = []
    corrupt_cnt = 0
    for n in db:
        if _validate_news_record(n):
            valid_db.append(n)
        else:
            corrupt_cnt += 1
    if corrupt_cnt > 0:
        print(f"[CLEANUP] Phat hien {corrupt_cnt} record corrupt — da loai bo")

    # ── Buoc 2: Tinh cutoff = dau phien giao dich hien tai (UTC) ─────────
    try:
        session_cutoff = _session_cutoff_utc()
        future_cap     = now + 300      # Tin nao timestamp > now+5p = loi parse -> giu

        # Hien thi cutoff theo gio VN de de doc
        cutoff_vn_str  = datetime.fromtimestamp(session_cutoff, tz=_VN_TZ).strftime('%H:%M VN')
        cutoff_utc_str = datetime.fromtimestamp(session_cutoff, tz=timezone.utc).strftime('%H:%M UTC')

        fresh = []
        stale = []
        for n in valid_db:
            ts = n['timestamp']
            if ts >= future_cap:
                # Tin tuong lai (loi parse): giu lai, log canh bao
                print(f"[CLEANUP] CANH BAO timestamp tuong lai: "
                      f"{ts:.0f} (now={now:.0f}) | {n.get('title','')[:50]}")
                fresh.append(n)
            elif ts >= session_cutoff:
                fresh.append(n)
            else:
                stale.append(n)

        dropped = len(stale) + corrupt_cnt
        if stale:
            now_vn_str = datetime.now(tz=_VN_TZ).strftime('%Y-%m-%d %H:%M:%S')
            print(f"[CLEANUP] Don {len(stale)} tin cu (truoc {cutoff_utc_str} = {cutoff_vn_str}) + "
                  f"{corrupt_cnt} corrupt | DB: {len(db)} -> {len(fresh)} | "
                  f"Now VN: {now_vn_str}")
            for n in stale[:5]:
                age_h = (now - n['timestamp']) / 3600
                print(f"  [STALE] [{n.get('vn_pub','?')}] age={age_h:.1f}h | "
                      f"{n.get('title','')[:60]}")
            if len(stale) > 5:
                print(f"  ... va {len(stale) - 5} tin cu khac")

            # ── [CLEANUP BLACKLIST v2 — TIME-AWARE] Ghi nhan title+timestamp bi cleanup ──
            # Tranh SCAN luu lai cac tin nay o vong ke tiep (RSS van tra ve tin cu).
            # v2: luu theo (title, pub_ts UTC) -> chi block tin CUNG PHIEN, khac phien van scan OK.
            for _n in stale:
                _n_title = _n.get('title', '')
                # [FIX] Dung pub_ts (publish time) thay timestamp (scan time).
                _n_ts    = _n.get('pub_ts') or _n.get('timestamp', now)
                if _n_title:
                    _cleaned_titles_add(_n_title, _n_ts)
            print(f"[CLEANUP] Blacklist v2 cap nhat: {len(_cleaned_titles)} title-key da cleanup trong session")
            # Force-save ngay sau cleanup: blacklist vua co them entries moi quan trong.
            # Neu bot restart ngay sau cleanup, blacklist se duoc keo ve day du tu GitLab.
            try:
                save_blacklist(force=True)
            except Exception as _bl_save_err:
                print(f"[CLEANUP] Loi save blacklist: {_bl_save_err}")
        else:
            print(f"[CLEANUP] Tat ca {len(fresh)} tin deu trong phien hien tai "
                  f"(tu {cutoff_utc_str} = {cutoff_vn_str})"
                  f"{' | ' + str(corrupt_cnt) + ' corrupt da xoa' if corrupt_cnt else ''}")

        # Log thoi gian cleanup ke tiep
        next_cleanup_ts  = now + _DB_CLEANUP_INTERVAL
        next_cleanup_str = datetime.fromtimestamp(next_cleanup_ts, tz=_VN_TZ).strftime('%H:%M:%S')
        print(f"[CLEANUP] Cutoff phien: {cutoff_utc_str} (= {cutoff_vn_str}) | "
              f"Cleanup ke tiep luc ~{next_cleanup_str} VN (sau {_DB_CLEANUP_INTERVAL}s)")

        _cleanup_consecutive_errors = 0   # Reset counter khi thanh cong
        return fresh, dropped

    except Exception as _primary_err:
        # ── Fallback: rolling 12h (tuong duong 1.5 phien, it co kha nang loi) ──
        _cleanup_consecutive_errors += 1
        print(f"[CLEANUP] LOI PRIMARY ({_primary_err}) — "
              f"thu fallback rolling-12h (loi lien tiep: {_cleanup_consecutive_errors})")
        try:
            cutoff12 = now - 43200   # 12 tieng = ~1.5 phien giao dich
            fresh_fb = [n for n in db if isinstance(n, dict)
                        and isinstance(n.get('timestamp', None), (int, float))
                        and n['timestamp'] >= cutoff12]
            dropped_fb = len(db) - len(fresh_fb)
            print(f"[CLEANUP] Fallback OK: giu {len(fresh_fb)}/{len(db)} tin "
                  f"(rolling 12h, bo {dropped_fb})")
            _cleanup_consecutive_errors = 0
            return fresh_fb, dropped_fb

        except Exception as _fallback_err:
            _cleanup_consecutive_errors += 1
            print(f"[CLEANUP] LOI FALLBACK ({_fallback_err}) — giu nguyen DB")

            # ── Self-healing cuoi cung: force reset neu qua nhieu loi lien tiep ──
            if _cleanup_consecutive_errors >= _MAX_CLEANUP_ERRORS:
                print(f"[CLEANUP] SELF-HEAL: {_cleanup_consecutive_errors} loi lien tiep >= "
                      f"{_MAX_CLEANUP_ERRORS} — FORCE RESET DB de bot tiep tuc chay!")
                _cleanup_consecutive_errors = 0
                return [], len(db)   # Xoa sach, bot se scan lai tu dau

            return db, 0   # Giu nguyen, thu lai vong sau

def restart_hf_space():
    """
    [LEGACY STUB] Ham nay khong con dung - da chuyen sang cloud (alwaysdata).
    Giu lai de tuong thich nguoc neu co code nao goi.
    """
    print("[LEGACY] restart_hf_space() khong con dung (da chuyen sang cloud/alwaysdata)")


def periodic_hf_check():
    """
    [RENAMED -> periodic_cloud_check()] Giu alias de tuong thich nguoc.
    """
    periodic_cloud_check()


def periodic_cloud_check():
    """
    [FIX] Kiem tra PC dinh ky tu cloud (alwaysdata) moi 90s. Neu PC bat
    len -> cloud idle. _last_pc_check = 0.0 khi khoi dong -> check NGAY LAP TUC
    o vong dau tien. Sau do check moi _PC_CHECK_INTERVAL giay.

    [OPT] Neu PC bat len: goi cloud_check_and_maybe_idle() thay vi ngu truc tiep,
    dam bao su dung cung co che interruptible sleep (phat hien PC tat som).
    """
    global _last_pc_check
    if not IS_CLOUD:
        return
    elapsed = time.time() - _last_pc_check
    if elapsed < _PC_CHECK_INTERVAL:
        print(f"[CLOUD-CHECK] Skip ({elapsed:.0f}s / {_PC_CHECK_INTERVAL}s)")
        return
    _last_pc_check = time.time()
    print(f"[CLOUD-CHECK] Kiem tra PC (moi {_PC_CHECK_INTERVAL}s)...")
    if check_pc_alive_from_gitlab():
        print(f"[CLOUD-CHECK] PC BAT LEN — cloud idle (interruptible)...")
        cloud_check_and_maybe_idle()   # su dung interruptible sleep, phat hien PC tat som
        # Sau khi thoat idle: cho du _PC_CHECK_INTERVAL giay truoc khi check lai.
        # Tranh loop lien tuc neu HB van con "tre" sau khi PC vua tat.
        _last_pc_check = time.time()
        return
    print("[CLOUD-CHECK] PC khong chay — cloud tiep tuc binh thuong.")


# ============================================================
# [CLOUD KEEPALIVE SERVER]
# alwaysdata.com free tier yeu cau co HTTP server lang nghe tren PORT.
# Server nay phuc vu 2 muc dich:
#   1. alwaysdata giu process song (Service, khong phai worker)
#   2. cron-job.org ping /ping moi 10 phut de tranh app bi sleep
#
# Thread daemon: tu dong tat khi main thread ket thuc.
# Khong anh huong den logic bot (chay song song).
#
# Endpoints:
#   GET /ping   -> 200 OK "pong" (cho cron-job.org)
#   GET /health -> 200 JSON trang thai bot
#   GET /status -> 200 JSON chi tiet (api_calls, task, uptime)
# ============================================================

_cloud_start_time = time.time()

def _start_cloud_keepalive_server():
    """
    Khoi chay HTTP server nhe tren PORT cua cloud (alwaysdata).
    Dung http.server thuan Python, khong can Flask/uvicorn.
    Chi goi khi IS_CLOUD (BOT_ENV == RENDER hoac ALWAYSDATA).

    [AUTO - GENERALIZED 2026-07] Ten ham giu nguyen "_start_cloud_keepalive_server"
    de tuong thich nguoc (goi tu main()), nhung gio dung chung cho ca 2 nen tang:
      - RENDER: bind IPv4 0.0.0.0:{PORT do Render gan, mac dinh 10000}.
      - ALWAYSDATA: [MOI] bind IPv6 ::{PORT trong 8300-8499, mac dinh 8300} —
        alwaysdata YEU CAU bind :: (IPv6) cho Services can duoc goi tu ngoai
        (xem help.alwaysdata.com/en/services). CLOUD_BIND_IP/CLOUD_PORT da tu
        chon dung gia tri nay tuy BOT_ENV (xem config o dau file).
    Ca 2 deu doc duoc qua bien moi truong PORT/IP neu nguoi dung tu dat khac.

    [FIX BUG "Address already in use"] Truoc day server_close() KHONG BAO GIO
    duoc goi sau khi serve_forever() thoat (ca thanh cong lan loi) — socket cu
    bi "ro ri" (khong dong hood), khien lan bind tiep theo (watchdog restart)
    that bai vinh vien voi loi Errno 98 "Address already in use", quan sat
    thay tren log san xuat cloud. Da fix: LUON goi server.server_close()
    trong finally, du serve_forever() thoat vi ly do gi.

    [CLOUD OPT] Cac toi uu con giu nguyen:
      - SO_REUSEADDR: tranh "Address already in use" sau restart nhanh
      - socket.timeout: giai phong connection treo, tranh thread leak
      - Watchdog thread: tu dong restart server neu serve_forever() thoat bat ngo
        (gio co exponential backoff 5s->60s thay vi co dinh 5s, tranh spam log
        neu bind that bai lien tuc do nguyen nhan khong tu phuc hoi duoc)
      - /logs endpoint: xem tail debug.log tu xa (debug tu xa khong can SSH)
      - /ping, /health, /status: cho monitoring/uptime-checker ben ngoai (neu co)
    """
    if not IS_CLOUD:
        return

    import threading
    import socket as _socket
    from http.server import HTTPServer, BaseHTTPRequestHandler

    _bind_ipv6 = (':' in CLOUD_BIND_IP)   # vd "::" -> True

    class _ReuseAddrHTTPServer(HTTPServer):
        """HTTPServer voi SO_REUSEADDR + socket timeout de on dinh tren cloud."""
        allow_reuse_address = True   # tuong duong setsockopt SO_REUSEADDR
        # [ALWAYSDATA] Can AF_INET6 khi bind "::" — HTTPServer mac dinh AF_INET
        # (IPv4) se bind that bai neu dia chi la IPv6. Cac truong hop khac van dung IPv4 binh
        # thuong (_bind_ipv6=False -> khong doi gi, giu nguyen AF_INET mac dinh).
        if _bind_ipv6:
            address_family = _socket.AF_INET6

        def server_bind(self):
            # [CLOUD OPT] SO_REUSEADDR: tranh loi bind sau khi cloud restart nhanh
            self.socket.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
            super().server_bind()

        def get_request(self):
            # [CLOUD OPT] socket timeout: giai phong connection treo (cron-job timeout)
            req, client = super().get_request()
            req.settimeout(30)
            return req, client

    # [CLOUD FIX] Bien dem ping de log thong ke (khong spam moi request)
    _ping_count = [0]
    _ping_last_log = [0.0]

    class _KeepaliveHandler(BaseHTTPRequestHandler):
        # [CLOUD FIX] Log ping moi 10 lan thay vi tat hoan toan — tranh spam nhung van biet bot song
        def log_message(self, format, *args):
            _ping_count[0] += 1
            now = time.time()
            # Log moi 10 request HOAC moi 5 phut — du biet cron-job hoat dong
            if _ping_count[0] % 10 == 1 or (now - _ping_last_log[0]) >= 300:
                _ping_last_log[0] = now
                uptime_s = int(now - _cloud_start_time)
                # [FIX] Neu ket noi bi timeout/dut TRUOC KHI doc xong request
                # line (vd client mo socket roi khong gui gi), BaseHTTPRequestHandler
                # goi log_error() -> log_message() nhung self.command/self.path
                # CHUA TUNG duoc gan (chi gan sau khi parse request line thanh
                # cong) -> AttributeError lam crash thread xu ly request do.
                # Dung getattr voi default de an toan trong moi truong hop.
                _cmd  = getattr(self, 'command', '?')
                _path = getattr(self, 'path', '?')
                print(f"[PING] #{_ping_count[0]} {_cmd} {_path} "
                      f"| uptime={uptime_s//3600}h{(uptime_s%3600)//60}m "
                      f"| task={current_task[:40]}", flush=True)

        def _send_json(self, status: int, data: dict):
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, status: int, text: str):
            body = text.encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split('?')[0].rstrip('/')

            # /ping /health — endpoint chinh cho monitoring/uptime-checker ben ngoai
            # hoac monitoring thu cong (alwaysdata).
            # [FIX BUG 4] Snapshot current_task NGAY TAI DAY (khong lay qua lock).
            # current_task la str thuong (GIL bao ve doc), assignment la atomic trong CPython.
            # Tranh response bi delay neu main thread dang giu lock nao do.
            # [CLOUD FIX] Tra ve JSON + Content-Length ro rang de monitor
            # khong phai doi EOF truoc khi tinh la 200 OK.
            if path in ('', '/', '/ping', '/health'):
                _task_snap  = current_task          # atomic read, no lock needed
                uptime_s    = int(time.time() - _cloud_start_time)
                self._send_json(200, {
                    "status":  "ok",
                    "pong":    True,
                    "bot":     "V88-Bot-News",
                    "env":     BOT_ENV,
                    "uptime":  f"{uptime_s//3600}h{(uptime_s%3600)//60}m",
                    "task":    _task_snap,
                    "ts":      int(time.time()),
                })

            # /status — chi tiet hon
            elif path == '/status':
                uptime_s = int(time.time() - _cloud_start_time)
                self._send_json(200, {
                    "status":        "ok",
                    "bot":           "V88-Bot-News",
                    "env":           BOT_ENV,
                    "uptime_sec":    uptime_s,
                    "uptime_human":  f"{uptime_s//3600}h{(uptime_s%3600)//60}m{uptime_s%60}s",
                    "current_task":  current_task,
                    "api_calls":     api_calls,
                    "total_scraped": total_scraped,
                    "session_elite": session_elite,
                    "ping_count":    _ping_count[0],
                    "ts":            int(time.time()),
                    "iso":           datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                })

            # [CLOUD OPT] /logs — xem tail 300 dong debug.log tu xa, debug khong can SSH
            # [FIX BUG 3] Doc an toan bang deque(maxlen=300): chi giu 300 dong cuoi trong RAM,
            # khong load toan bo file (tranh OOM khi log lon sau nhieu gio chay).
            elif path == '/logs':
                try:
                    _tail_buf: deque = deque(maxlen=300)
                    with open(_LOG_FILE, 'r', encoding='utf-8', errors='replace') as _lf:
                        for _ln in _lf:
                            _tail_buf.append(_ln)
                    tail = "".join(_tail_buf)
                    self._send_text(200, tail)
                except Exception as _le:
                    self._send_text(200, f"[LOGS] Khong doc duoc log: {_le}")

            # 404 cho moi path khac
            else:
                self._send_text(404, "Not found")

        # HEAD request (mot so uptime monitor dung HEAD thay GET)
        def do_HEAD(self):
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Connection', 'close')
            self.end_headers()

    def _run_server_once() -> bool:
        """Tao va chay 1 instance server. Tra ve True neu chay OK, False neu bind loi."""
        for _retry in range(5):
            server = None
            try:
                server = _ReuseAddrHTTPServer((CLOUD_BIND_IP, CLOUD_PORT), _KeepaliveHandler)
                # [FIX] Dia chi IPv6 (vd "::") phai bo trong ngoac vuong [..] trong URL,
                # neu khong "http://::8300" se bi hieu sai (dau : cua port dinh vao dia chi).
                _host_for_url = f"[{CLOUD_BIND_IP}]" if ':' in CLOUD_BIND_IP else CLOUD_BIND_IP
                _base_url = CLOUD_APP_URL.rstrip('/') if CLOUD_APP_URL else f"http://{_host_for_url}:{CLOUD_PORT}"
                print(f"[CLOUD] HTTP server lang nghe {CLOUD_BIND_IP}:{CLOUD_PORT} (attempt {_retry+1})", flush=True)
                print(f"[CLOUD] Ping URL  : {_base_url}/ping", flush=True)
                print(f"[CLOUD] Status URL: {_base_url}/status", flush=True)
                print(f"[CLOUD] Logs URL  : {_base_url}/logs", flush=True)
                server.serve_forever()
                return True   # thoat binh thuong (shutdown() duoc goi)
            except OSError as _e:
                if _retry < 4:
                    print(f"[CLOUD] Port {CLOUD_PORT} busy, thu lai 3s... ({_retry+1}/5)", flush=True)
                    time.sleep(3)
                else:
                    print(f"[CLOUD] Khong the bind {CLOUD_BIND_IP}:{CLOUD_PORT}: {_e}", flush=True)
                    return False
            except Exception as _e:
                print(f"[CLOUD] Server loi: {_e}", flush=True)
                return False
            finally:
                # [FIX BUG "Address already in use"] LUON dong socket cu, du
                # serve_forever() thoat vi shutdown() hay vi exception — neu
                # khong, socket "ro ri" con giu port, lam moi lan restart cua
                # watchdog bind that bai vinh vien (Errno 98).
                if server is not None:
                    try:
                        server.server_close()
                    except Exception:
                        pass
        return False

    # [CLOUD OPT] Watchdog loop: tu dong restart neu serve_forever() thoat bat ngo.
    # [FIX] Exponential backoff (5s -> 10s -> 20s -> ... -> toi da 60s) thay vi
    # co dinh 5s — neu nguyen nhan bind loi khong tu phuc hoi duoc (vd port bi
    # process khac giu that su, ngoai tam kiem soat cua bot), tranh spam log
    # va CPU vo ich hang tram lan/gio.
    def _watchdog_server():
        _backoff = 5
        while True:
            _ok = False
            try:
                _ok = _run_server_once()
            except Exception as _we:
                print(f"[CLOUD-WATCHDOG] Server crash: {_we} — restart sau {_backoff}s")
            time.sleep(_backoff)
            print(f"[CLOUD-WATCHDOG] Restart HTTP server...")
            _backoff = 5 if _ok else min(_backoff * 2, 60)

    _t = threading.Thread(target=_watchdog_server, name="cloud-keepalive", daemon=True)
    _t.start()





# ============================================================
# [CLOUD OPT] SIGTERM HANDLER — Graceful shutdown tren Linux/Render
# alwaysdata.com gui SIGTERM truoc khi kill process (deploy moi, scale down...).
# Xu ly: flush log, dong sach, tranh corrupt DB.
# ============================================================
def _setup_signal_handlers():
    """
    Cai dat signal handler DUY NHAT cho ca PC (Windows/Linux) va cloud.
    [FIX] Gop 2 handler thanh 1 — tranh ghi de nhau:
      - Set _shutdown_requested = True  -> _interruptible_sleep thoat ngay
      - Goi on_pc_shutdown()            -> xoa heartbeat + wake cloud (PC only)
      - flush log
      - raise SystemExit(0)            -> __main__ finally cleanup
    Tren Windows: SIGBREAK (Ctrl+Break) cung duoc xu ly.
    """
    import signal as _sig

    def _unified_handler(signum, frame):
        global _shutdown_requested
        _sig_map = {
            getattr(_sig, 'SIGTERM',  15): "SIGTERM",
            getattr(_sig, 'SIGINT',    2): "SIGINT",
            getattr(_sig, 'SIGBREAK', -1): "SIGBREAK",
        }
        _sig_name = _sig_map.get(signum, f"SIG{signum}")
        print(f"\n[SIGNAL] {_sig_name} nhan duoc — dang tat bot an toan...", flush=True)

        # Step 1: Set flag -> _interruptible_sleep thoat ngay, tranh SIGKILL khi dang sleep
        _shutdown_requested = True
        # [FIX v2] Set event -> _interruptible_sleep dung Event.wait() thoat NGAY LAP TUC
        # thay vi phai doi het chunk 1s. Quan trong khi sleep 60s cho TPM/429 reset.
        try:
            _shutdown_event.set()
        except Exception:
            pass

        # Step 2: [FIX BUG 5] Goi on_pc_shutdown() tu THREAD RIENG, KHONG goi truc tiep
        # trong signal handler context.
        # Ly do: on_pc_shutdown() goi requests HTTP (GitLab upload/delete) — day la
        # non-reentrant I/O. Goi truc tiep tu signal handler co the deadlock neu GIL
        # dang bi giu boi I/O thread khac (du hiem tren CPython, la thiet ke sai).
        # Giai phap: spawn daemon thread nhe, join() toi da 8s de cho HTTP call xong
        # truoc khi raise SystemExit. 8s < cloud SIGKILL timeout (~30s) -> an toan.
        try:
            _cleanup_done = _threading.Event()
            def _do_cleanup():
                try:
                    on_pc_shutdown()
                except Exception as _ce:
                    try:
                        print(f"[SIGNAL] on_pc_shutdown() loi: {_ce}", flush=True)
                    except Exception:
                        pass
                finally:
                    _cleanup_done.set()
            _ct = _threading.Thread(target=_do_cleanup, name="signal-cleanup", daemon=True)
            _ct.start()
            # Cho toi da 8s de cleanup xong — cloud cho ~30s truoc SIGKILL
            _ct.join(timeout=8.0)
            if _ct.is_alive():
                print("[SIGNAL] Cleanup thread chua xong sau 8s — tiep tuc shutdown", flush=True)
        except Exception as _e:
            print(f"[SIGNAL] Khoi dong cleanup thread loi: {_e}", flush=True)

        # Step 3: Flush log
        try:
            if isinstance(sys.stdout, _Tee): sys.stdout.flush()
            if isinstance(sys.stderr, _Tee): sys.stderr.flush()
        except Exception:
            pass

        # Step 4: SystemExit -> __main__ finally chay _quit_selenium_driver + atexit
        raise SystemExit(0)

    _registered = []
    for _s in (_sig.SIGTERM, _sig.SIGINT):
        try:
            _sig.signal(_s, _unified_handler)
            _registered.append(_s.name if hasattr(_s, 'name') else str(_s))
        except (OSError, ValueError):
            pass

    # Windows: them SIGBREAK (Ctrl+Break)
    if hasattr(_sig, 'SIGBREAK'):
        try:
            _sig.signal(_sig.SIGBREAK, _unified_handler)
            _registered.append("SIGBREAK")
        except (OSError, ValueError):
            pass

    if _registered:
        print(f"[SIGNAL] Handler da cai dat: {', '.join(_registered)}")
    else:
        print("[SIGNAL] Canh bao: khong the dang ky bat ky signal nao")

_setup_signal_handlers()


def main():
    global total_scraped, session_elite, current_task, api_calls

    # ── [CRON MODE] Setup bien kiem soat cron run ───────────────────────────
    _cron_run_start     = time.time()    # Thoi diem bat dau cron run
    _cron_items_done    = [0]            # So tin da cham thanh cong (mutable list)
    _cron_score_attempts = [0]           # Tong so lan thu cham (tranh loop khi loi lien tuc)

    def _cron_should_exit() -> bool:
        """True neu da du dieu kien thoat cron: het item, qua so lan thu, hoac het thoi gian."""
        if not IS_CRON_MODE:
            return False
        elapsed = time.time() - _cron_run_start
        if _cron_items_done[0] >= CRON_MAX_ITEMS:
            print(f"[CRON] Da cham xong {_cron_items_done[0]}/{CRON_MAX_ITEMS} tin "
                  f"({elapsed:.0f}s) — HOAN THANH, thoat cron.")
            return True
        if _cron_score_attempts[0] >= CRON_MAX_ITEMS * 2:
            print(f"[CRON] Da thu {_cron_score_attempts[0]} lan "
                  f"({_cron_items_done[0]} DONE, {elapsed:.0f}s) — dung de tranh loop.")
            return True
        if elapsed >= CRON_MAX_RUNTIME_S:
            print(f"[CRON] Timeout {elapsed:.0f}s >= {CRON_MAX_RUNTIME_S}s "
                  f"({_cron_items_done[0]} tin da cham) — het gio, thoat cron.")
            return True
        return False

    # ── [CLOUD STARTUP LOG] In ro rang de kiem tra tren alwaysdata dashboard ────
    if IS_CLOUD:
        # [CLOUD FIX] Set PYTHONUNBUFFERED runtime (backup, nen set trong env var)
        os.environ.setdefault('PYTHONUNBUFFERED', '1')
        print("=" * 60, flush=True)
        print(f"[CLOUD] V88-Bot-News dang khoi dong tren {BOT_ENV}", flush=True)
        print(f"[CLOUD] PORT           = {CLOUD_PORT} (bind {CLOUD_BIND_IP})", flush=True)
        print(f"[CLOUD] DB_FILE        = {DB_FILE}", flush=True)
        print(f"[CLOUD] MODEL          = {GEMINI_MODEL}", flush=True)
        print(f"[CLOUD] MODEL DU PHONG = {GEMINI_MODEL_FALLBACK} "
              f"(tu dong dung khi model chinh het RPD ca ngay)", flush=True)
        print(f"[CLOUD] BOT_ENV        = {BOT_ENV}", flush=True)
        print(f"[CLOUD] CLOUD_APP_URL  = {CLOUD_APP_URL or '(chua dat — OK, chi can GITLAB_TOKEN)'}", flush=True)
        print(f"[CLOUD] Python         = {_platform.python_version()} | {_platform.system()}", flush=True)
        print(f"[CLOUD] Khoi dong      : {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}", flush=True)
        # [FIX] Bo dia chi IPv6 trong ngoac vuong [..] cho URL hop le (xem giai
        # thich chi tiet o _run_server_once() ben duoi, cung 1 loi).
        _host_for_default_url = f"[{CLOUD_BIND_IP}]" if ':' in CLOUD_BIND_IP else CLOUD_BIND_IP
        _default_ping_base = f"http://{_host_for_default_url}:{CLOUD_PORT}"
        _ping_base = CLOUD_APP_URL.rstrip('/') if CLOUD_APP_URL else _default_ping_base
        print(f"[CLOUD] Ping URL       : {_ping_base}/ping", flush=True)
        print(f"[CLOUD] Status URL     : {_ping_base}/status", flush=True)
        print(f"[CLOUD] Logs URL       : {_ping_base}/logs", flush=True)
        print("=" * 60, flush=True)

    # ── [PRIORITY 0] Khoi chay cloud keepalive server TRUOC TIEN ────────────
    # alwaysdata.com yeu cau HTTP server san sang trong vong 60s sau khi deploy.
    # Phai start TRUOC moi logic khac (init DB, scan RSS, Gemini...).
    # [CRON] CronJob KHONG can HTTP server (chay 1-shot, khong co ping).
    if not IS_CRON_MODE:
        _start_cloud_keepalive_server()

    # ── [PRIORITY 1] Gui heartbeat NGAY LAP TUC khi PC khoi dong ────────────
    # Phai gui truoc moi thu khac (truoc ca cloud_check, init DB, scan RSS...)
    # de cloud biet PC dang chay va idle ngay, khong cho den vong lap chinh.
    # Reset _hb_last_sent = 0 de bypass kiem tra interval 60s.
    if BOT_ENV == "PC" and GITLAB_TOKEN:
        # [PID-LOCK] Ghi PID truoc khi gui heartbeat — dam bao single instance
        _acquire_pc_instance_lock()
        global _hb_last_sent
        _hb_last_sent = 0.0          # force gui ngay, bo qua interval check
        print("[STARTUP] Gui heartbeat khoi dong truoc khi init...")
        send_pc_heartbeat()
        print("[STARTUP] Heartbeat gui xong — cloud se idle trong ~90s.")

    # --- [KHOI DONG] Kiem tra PC heartbeat khi cloud vua boot ---
    # cloud_check_and_maybe_idle(): neu PC dang chay -> cloud idle CLOUD_IDLE_SLEEP giay,
    # sau do tiep tuc vong lap chinh (khong xu ly trung lap voi PC).
    # Chi co hieu luc khi IS_CLOUD; tren PC -> return ngay.
    cloud_check_and_maybe_idle()

    # [RPD] Khoi phuc RPD tu file local + GitLab SAU KHI tat ca function da dinh nghia.
    # Goi o day thay vi module-level de _gitlab_download_file() chac chan ton tai.
    rpd_restore_from_file()

    # [NANG CAP] Bo loc HOT_KEYWORDS va ELITE_SOURCES:
    # Giao quyen phan loai va loc tin hoan toan cho AI (Gemini).
    # AI se tu quyet dinh tin nao anh huong den vang XAU/USD.
    # Moi tin tu RSS Google News deu duoc dua vao queue de AI cham diem.

    db     = []
    now_ts = time.time()

    # Load DB file local, loc bo tin TRUOC DAU PHIEN GIAO DICH HIEN TAI (UTC/GMT chuan)
    # [FIX v3] Dung _session_cutoff_utc() thay _vn_today_start_ts() de nhat quan
    # voi cleanup va gitlab_pull — tranh INIT giu tin cu roi gitlab_pull keo them tin cu
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, 'r', encoding='utf-8') as f:
                temp_db = json.load(f)
            if not isinstance(temp_db, list):
                print(f"[INIT] DB corrupt (khong phai list) — reset ve []")
                temp_db = []
            _init_cutoff     = _session_cutoff_utc()
            _init_cutoff_vn  = datetime.fromtimestamp(_init_cutoff, tz=_VN_TZ).strftime('%H:%M VN')
            _init_cutoff_utc = datetime.fromtimestamp(_init_cutoff, tz=timezone.utc).strftime('%H:%M UTC')
            # Giu tin trong phien hien tai + tin tuong lai (loi parse, tranh xoa nham)
            db = [n for n in temp_db
                  if isinstance(n, dict)
                  and isinstance(n.get('timestamp', None), (int, float))
                  and (n['timestamp'] >= _init_cutoff or n['timestamp'] > now_ts + 300)]
            dropped = len(temp_db) - len(db)
            print(f"[INIT] DB local: {len(temp_db)} tin -> con lai {len(db)} tin "
                  f"(cutoff phien {_init_cutoff_utc} = {_init_cutoff_vn}, bo {dropped} tin cu/corrupt)")
        except json.JSONDecodeError as e:
            print(f"[INIT] DB JSON corrupt ({e}) — SELF-HEAL: reset ve []")
            db = []
            # Backup file bi loi de debug
            try:
                import shutil as _sh
                _bak = DB_FILE + ".corrupt_bak"
                _sh.copy2(DB_FILE, _bak)
                print(f"[INIT] Backup DB corrupt -> {_bak}")
            except Exception:
                pass
        except Exception as e:
            print(f"[INIT] Loi doc DB local: {e} — SELF-HEAL: reset ve []")
            db = []

    # [CLOUD BACKUP RESTORE] Chi chay tren cloud khi restart bat ngo.
    # Thu keo backup cuon chieu (render_backup_0/1/2.json — ten file legacy) tu GitLab ve.
    # Uu tien: backup moi nhat -> cu dan (slot se duoc check theo thu tu).
    # Neu restore thanh cong: merge voi DB local de co ban day du nhat.
    # Neu that bai (lan dau deploy, GitLab chua co backup): tiep tuc binh thuong.
    # NOTE: cloud_backup_restore() tu loc cutoff ben trong —
    #       tin cu hon phien hien tai (theo _session_cutoff_utc) se bi bo qua
    #       khi merge voi gitlab_pull_db ngay sau, dam bao nhat quan.
    # [AUTO] IS_CLOUD (ALWAYSDATA). Ten file backup tren GitLab van giu
    # "render_backup_*.json" — chi la ten file legacy, khong doi de tranh phai migrate data cu.
    if IS_CLOUD:
        try:
            _bak_db = cloud_backup_restore()
            if _bak_db:
                # Merge backup vao DB local: uu tien DB local (moi hon) cho tin trung lap
                # Dung dict theo title de dedup nhanh
                _merge_map: dict = {}
                _STATUS_RANK = {'DONE': 2, 'ERROR': 1, 'WAITING': 0}
                for _n in (_bak_db + db):   # db local duoc xet SAU -> thang khi ngang cap
                    _k = _n.get('title', '').lower().strip()
                    if not _k:
                        continue
                    if _k not in _merge_map:
                        _merge_map[_k] = _n
                    else:
                        _ex = _merge_map[_k]
                        _rn = _STATUS_RANK.get(_n.get('status',  'WAITING'), 0)
                        _re = _STATUS_RANK.get(_ex.get('status', 'WAITING'), 0)
                        if _rn > _re or (_rn == _re and _n.get('timestamp', 0) >= _ex.get('timestamp', 0)):
                            _merge_map[_k] = _n
                _db_before = len(db)
                db = sorted(_merge_map.values(), key=lambda x: x.get('timestamp', 0), reverse=True)
                print(f"[INIT][CLOUD-BACKUP] Merge backup OK: "
                      f"local={_db_before} + backup={len(_bak_db)} -> {len(db)} tin sau dedup")
            else:
                print("[INIT][CLOUD-BACKUP] Khong co backup hop le — dung DB local")
        except Exception as _rb_err:
            print(f"[INIT][CLOUD-BACKUP] Loi restore: {_rb_err} — tiep tuc voi DB local")

    # [SYNC] Tai DB tu GitLab va merge — dam bao du lieu day du khi chuyen PC<->HF
    try:
        db = gitlab_pull_db(db, now_ts)
    except Exception as _pull_err:
        print(f"[INIT] Loi gitlab_pull_db: {_pull_err} — giu DB local")

    # Luu DB da merge xuong local ngay
    if save_db(db):
        print(f"[INIT] DB sau merge: {len(db)} tin — da luu local")
    else:
        print(f"[INIT] Canh bao: Luu DB sau merge that bai")

    # ── [BLACKLIST PERSIST] Tai blacklist khi khoi dong ──────────────────────
    # Keo tu GitLab (moi nhat) hoac fallback local. Loc entry cu hon session_cutoff.
    # Dam bao khi bot restart, tin da xu ly cung phien khong bi scan lai.
    try:
        _bl_loaded = load_blacklist()
        print(f"[INIT] Blacklist: {_bl_loaded} entries hieu luc da nap vao _cleaned_titles")
    except Exception as _bl_err:
        print(f"[INIT] Canh bao: load_blacklist loi: {_bl_err} — bat dau blacklist trong")

    if os.path.exists(PATH_EVAL_HISTORY) and (now_ts - os.path.getmtime(PATH_EVAL_HISTORY)) > 86400:
        try:
            os.remove(PATH_EVAL_HISTORY)
            with open(PATH_EVAL_HISTORY, 'w', encoding='utf-8') as f:
                json.dump([], f)
        except Exception:
            pass

    # ── [SELF-HEAL] Khoi chay he thong tu phuc hoi ──────────────────────────────
    # Phai goi SAU KHI DB da duoc load/merge (de DB_FILE co gia tri chinh xac)
    # va TRUOC vong lap chinh (de HealthMonitor, ThreadWatchdog, patch save_db
    # hoat dong ngay tu vong dau tien).
    # self_heal.start() la idempotent — goi nhieu lan chi chay 1 lan.
    # Ben trong se tu dong goi _patch_save_db_with_backup() (v2 FIX).
    self_heal.start()

    # [CLOUD OPT] Watchdog thread: phat hien main loop bi treo / khong con alive.
    # Moi vong lap chinh phai cap nhat _main_loop_heartbeat trong toi da MAIN_WATCHDOG_TIMEOUT giay.
    # Neu khong — watchdog in canh bao va tat process de alwaysdata tu dong restart.
    _main_loop_heartbeat = [time.time()]   # list de co the ghi tu thread khac
    MAIN_WATCHDOG_TIMEOUT = 1800           # 30 phut: du cho cac tac vu nang nhat (Gemini, Tavily, cleanup...)

    if IS_CLOUD and not IS_CRON_MODE:
        import threading as _wdth
        def _main_watchdog():
            while True:
                time.sleep(60)
                elapsed = time.time() - _main_loop_heartbeat[0]
                if elapsed > MAIN_WATCHDOG_TIMEOUT:
                    print(f"[WATCHDOG] CANH BAO: Main loop KHONG HOAT DONG trong "
                          f"{elapsed:.0f}s > {MAIN_WATCHDOG_TIMEOUT}s — TU RESTART process.",
                          flush=True)
                    # [AUTO SELF-RESTART] Dung os.execv thay os._exit(1):
                    # execv() THAY THE process hien tai bang 1 process Python moi
                    # chay cung script + argv — cung PID, alwaysdata khong mat dau.
                    # Khac os._exit: khong phu thuoc alwaysdata tu restart (doi khi treo).
                    # Cho 3s truoc khi restart de flush log va he thong kip ghi nhat ky.
                    try:
                        time.sleep(3)
                        print("[WATCHDOG] Dang restart process...", flush=True)
                        os.execv(sys.executable, [sys.executable] + sys.argv)
                    except Exception as _wd_err:
                        # execv that bai (hiem) → fallback os._exit de alwaysdata restart
                        print(f"[WATCHDOG] execv that bai: {_wd_err} — fallback os._exit(1)", flush=True)
                        os._exit(1)
        _wd_t = _wdth.Thread(target=_main_watchdog, name="main-watchdog", daemon=True)
        _wd_t.start()
        print(f"[WATCHDOG] Main loop watchdog da khoi chay (timeout={MAIN_WATCHDOG_TIMEOUT}s, mode=self-restart)")

    # [CLOUD SYNC] Theo doi trang thai PC vong truoc de phat hien chuyen tiep
    # PC-ALIVE -> PC-TAT: khi do cloud can pull GitLab truoc khi scan RSS
    # tranh tinh trang db RAM cu khong co tin PC da cham -> dedup miss -> goi Gemini lai.
    # [FIX] Khoi tao = _pc_alive_cache (state da check luc startup) thay vi False.
    # Tranh race: neu cloud vua restart va PC dang chay, _prev_pc_alive=False khien
    # wake-up sync bi bo qua neu PC tat truoc khi cloud kip vao fast-path lan dau.
    _prev_pc_alive: bool = _pc_alive_cache  # True neu PC dang chay luc cloud khoi dong

    # [FIX BUG 2] Tao _rss_session 1 lan duy nhat truoc while True, reuse qua cac vong lap.
    # Tranh tao/dong session moi moi ~30-60s (ton resource khong can thiet).
    # Neu session loi se duoc recreate tu dong trong vong lap (kiem tra _rss_session is None).
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry as _Retry
    def _make_rss_session():
        _s = requests.Session()
        _s.mount("https://", HTTPAdapter(max_retries=_Retry(
            total=3, backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET"], raise_on_status=False,
        )))
        _s.verify = False
        return _s
    _rss_session = _make_rss_session()
    print("[INIT] RSS session da tao (reuse qua cac vong lap)")

    # [SESSION RESET] Theo doi cutoff de detect chuyen phien giao dich
    # -> auto-reset total_scraped / session_elite -> display() luon chinh xac
    _last_session_cutoff: float = 0.0

    # [CLOUD-ONLY] Theo doi thoi diem quet RSS THAT SU (network call) gan nhat.
    # 0.0 -> ep quet ngay lan dau tien khi vua khoi dong (khong doi du 15 phut).
    # PC KHONG dung bien nay de gioi han — PC luon quet moi vong lap nhu cu.
    _last_rss_scan_ts: float = 0.0

    # [PC PERIODIC PULL] PC pull DB tu GitLab moi PC_PULL_INTERVAL giay
    # de thay items cloud da cham (DONE) — tranh re-score sau khi claim het han.
    # Cloud KHONG dung (cloud co wake-up sync rieng khi PC vua tat).
    PC_PULL_INTERVAL    = 120   # 2 phut
    _last_pc_pull_ts: float = 0.0

    if IS_CRON_MODE:
        print(f"[CRON] *** {BOT_ENV} CRONJOB KHOI DONG "
              f"(max={CRON_MAX_ITEMS} tin, timeout={CRON_MAX_RUNTIME_S}s) ***", flush=True)

    while True:
        # [CLOUD OPT] Cap nhat heartbeat dau moi vong lap — watchdog theo doi
        _main_loop_heartbeat[0] = time.time()
        # [FIX BUG 1] Refresh now_ts dau moi vong lap tranh timestamp stale sau nhieu gio chay
        now_ts = time.time()

        # [CRON] Kiem tra dieu kien thoat dau moi vong (het item hoac het gio)
        if _cron_should_exit():
            break

        # ── [SESSION RESET] Reset counter khi chuyen phien giao dich ────────────
        # total_scraped / session_elite tang lien tuc tu luc khoi dong — khong reset.
        # display() dung chung tinh f_count, sau vai gio con so bi lech.
        # Fix: detect khi _session_cutoff_utc() thay doi (Asian->London->NY->Off)
        # -> reset ve 0 de display() luon hien so chinh xac cua phien hien tai.
        try:
            _cur_cutoff = _session_cutoff_utc()
            if _cur_cutoff != _last_session_cutoff:
                if _last_session_cutoff > 0:   # khong reset lan dau khoi dong
                    _cutoff_vn = datetime.fromtimestamp(_cur_cutoff, tz=_VN_TZ).strftime('%H:%M VN')
                    print(f"[SESSION] Chuyen phien giao dich -> reset total_scraped/session_elite | "
                          f"cutoff moi: {_cutoff_vn}")
                    total_scraped = 0
                    session_elite = 0
                _last_session_cutoff = _cur_cutoff
        except Exception:
            pass

        # ── [CLOUD IDLE FAST-PATH] ───────────────────────────────────────────
        # Neu IS_CLOUD va PC dang chay: skip toan bo RSS + Gemini.
        # Chi giu: cloud_check (cap nhat cache) + display (header) + sleep.
        # Giam log rac, tiet kiem bandwidth, tranh xu ly trung lap voi PC.
        if IS_CLOUD:
            try:
                periodic_cloud_check()
            except SystemExit:
                raise
            except Exception as _pc_err:
                print(f"[CLOUD-CHECK] Loi: {_pc_err}")

            if _pc_alive_cache:
                # PC dang chay — cloud chi hien header va ngu, khong scan RSS
                _prev_pc_alive = True
                # [FIX RACE CONDITION] Sync DB len GitLab TRUOC KHI idle.
                try:
                    gitlab_sync_db(db, force=True)  # force: upload truoc khi cloud idle
                except Exception as _idle_sync_err:
                    print(f"[CLOUD-IDLE-SYNC] Loi sync DB: {_idle_sync_err}")
                # [RPD IDLE SYNC] Pull RPD tu GitLab de cap nhat in-memory trong khi idle.
                # Cloud khong goi API khi idle → background upload khong chay →
                # in-memory khong biet PC dung them bao nhieu. Fix: pull dinh ky 60s.
                try:
                    _rpd_sync_all_from_gitlab()
                except Exception as _rpd_idle_err:
                    print(f"[RPD-IDLE-SYNC] Loi: {_rpd_idle_err}")
                display(db)
                if IS_CRON_MODE:
                    print("[CRON] PC dang chay — thoat cron run ngay (khong idle).", flush=True)
                    break
                _interruptible_sleep(30)
                continue

            # ── [CLOUD WAKE-UP SYNC] ─────────────────────────────────────────
            # Phat hien chuyen tiep: PC vua tat (vong truoc alive, vong nay khong).
            # Pull GitLab ngay de cap nhat db voi tat ca tin PC da cham xong.
            # Neu khong pull: db RAM van la ban cu -> dedup miss -> cloud goi Gemini lai.
            # not _pc_alive_cache la dieu kien da am hieu (chi toi duoc day khi False)
            # nen chi can kiem tra _prev_pc_alive la du.
            if _prev_pc_alive:
                print("[CLOUD-SYNC] PC vua tat — pull DB tu GitLab truoc khi scan/score...")
                try:
                    _sync_now_ts = time.time()
                    db = gitlab_pull_db(db, _sync_now_ts)
                    if save_db(db):
                        print(f"[CLOUD-SYNC] Pull xong: {len(db)} tin — da luu local, san sang score.")
                    else:
                        print(f"[CLOUD-SYNC] Canh bao: luu DB sau wake-up that bai")
                except Exception as _wake_err:
                    print(f"[CLOUD-SYNC] Loi pull DB: {_wake_err} — tiep tuc voi DB hien tai")
            _prev_pc_alive = False  # Reset: PC da xac nhan tat vong nay

        # ── 1. QUET TIN MOI ─────────────────────────────────────────
        try:
            # ── [RSS] Nguon tin cho intraday XAU/USD (4 nguon) ────────────────
            # Nguon 1: Kitco News   — chuyen trang vang so 1, 50 entries, 100% XAU
            # Nguon 2: GoogleNews-Gold        — tin vang truc tiep (XAU/XAUUSD/gold price)
            # Nguon 3: GoogleNews-Macro       — macro drivers (Fed/inflation/CPI/DXY/yields)
            # Nguon 4: GoogleNews-Geopolitics — dia chinh tri/chien tranh (Ukraine/Middle East/Iran)
            #
            # [FULL LINK, KHONG CAT NOI CHUOI] Moi URL viet FULL 1 dong duy nhat —
            # truoc day bi cat thanh nhieu doan noi ngam bang string concatenation,
            # de dinh sai dau "&"/"+"/ky tu encode khi sua sau nay ma kho phat hien.
            #
            # [BAI HOC VE QUERY - DUC KET QUA NHIEU LAN THU] Dung tu DON LE qua
            # rong (Fed, dollar, jobs, war...) KHONG dat trong ngoac kep se bi
            # Google News khop BAT KY bai nao chua tu do o BAT KY dau, khong quan
            # tam ngu canh -> ra rat nhieu tin RAC (vd "Belt Fed Potato Cannon",
            # "residents fed up", "Fed Up With Christian Pulisic" deu khop vi co
            # chu "Fed"; "War on Fentanyl"/phim anh deu khop vi co chu "war").
            # Fix: BOC cac tu de gay nham thanh CUM TU CO NGU CANH cu the trong
            # ngoac kep (vd "Fed rate", "Fed chair", "Fed minutes", "Fed policy"
            # thay vi "Fed" tran; "Ukraine war"/"Middle East" thay vi "war" tran).
            # Cac ten rieng/viet tat it trung (CPI, DXY, Iran, geopolitics,
            # inflation) van de o dang tran vi ban than chung da du dac thu.
            RSS_SOURCES = [
                (
                    "Kitco-News",
                    "https://news.kitco.com/rss/kitconewsfeed.xml"
                ),
                (
                    "GoogleNews-Gold",
                    "https://news.google.com/rss/search?q=(%22XAU%22+OR+%22XAUUSD%22+OR+%22Gold+price%22+OR+%22Gold+prices%22)+when:1d&hl=en-US&gl=US&ceid=US:en"
                ),
                (
                    "GoogleNews-Macro",
                    "https://news.google.com/rss/search?q=(%22Federal+Reserve%22+OR+%22Fed+rate%22+OR+%22Fed+chair%22+OR+%22Fed+minutes%22+OR+%22Fed+policy%22+OR+inflation+OR+CPI+OR+DXY+OR+%22treasury+yields%22)+when:1d&hl=en-US&gl=US&ceid=US:en"
                ),
                (
                    "GoogleNews-Geopolitics",
                    "https://news.google.com/rss/search?q=(%22Ukraine+war%22+OR+%22Middle+East%22+OR+Iran+OR+geopolitics)+when:1d&hl=en-US&gl=US&ceid=US:en"
                ),
            ]

            # ── [AUTO RSS PAUSE - QUIET HOURS] ──────────────────────────────
            # Truoc day: quiet hours chi tam dung GOI AI cham diem, RSS VAN
            # quet binh thuong — ton request mang + CPU parse vo ich vi AI
            # dang khong cham tin nao ca trong khung nay. Gio: NGUNG LUON
            # viec quet RSS trong khung quiet hours (mac dinh 02:00-07:00 VN)
            # — ap dung ALWAYSDATA (day la thanh phan chung, khong rieng
            # platform nao). Tin phat sinh trong khung nay (neu co) se duoc
            # quet BU ngay khi het gio quiet, khong bi mat — chi la khong quet
            # SOM hon luc do cung khong co gia tri gi (AI dang tam dung cham).
            if _is_bot_paused():
                _pause_reason = (
                    f"WEEKEND ({datetime.now(tz=_VN_TZ).strftime('%A')}) — thi truong dong cua"
                    if _is_market_weekend()
                    else f"QUIET HOURS ({AI_QUIET_START_HOUR_VN:02d}:00-{AI_QUIET_END_HOUR_VN:02d}:00 VN)"
                )
                print(f"[RSS] Dang trong khung {_pause_reason} "
                      f"— tam dung quet RSS va AI cham diem.")
                RSS_SOURCES = []

            # ── [AUTO RSS GATE - CLOUD ONLY] ──────────────────────────────
            # PC: khong dong vao doan nay, RSS_SOURCES giu nguyen -> quet
            # MOI vong lap (~30s) y het truoc gio, khong thay doi gi ca.
            #
            # IS_CLOUD (Render/PythonAnywhere): chi quet RSS THAT SU (network
            # call) moi RSS_SCAN_INTERVAL_CLOUD_S giay (mac dinh 1800s = 30 phut).
            # Neu CHUA den gio -> ep RSS_SOURCES = [] de vong for ben duoi
            # khong chay (0 request mang), nhung KHONG bo qua phan 2 (AI
            # cham diem) - AI van tiep tuc cham tin dang cho binh thuong o
            # ngay ben duoi trong CUNG vong lap nay, khong bi ep phai cho
            # du RSS quet lai roi moi duoc cham tiep.
            # [QUIET-HOURS] Neu dang quiet hours (da ep [] o tren), BO QUA gate
            # nay luon — khong can kiem tra/cap nhat timer, tranh log trung lap.
            # [AUTO] IS_CLOUD — gioi han tan suat quet that su
            # (moi RSS_SCAN_INTERVAL_CLOUD_S giay) de giam tai/rui ro 503.
            elif IS_CLOUD:
                _rss_elapsed = now_ts - _last_rss_scan_ts
                if _rss_elapsed < RSS_SCAN_INTERVAL_CLOUD_S:
                    _rss_remain_s = int(RSS_SCAN_INTERVAL_CLOUD_S - _rss_elapsed)
                    print(f"[RSS] {BOT_ENV}: chua den gio quet lai (con {_rss_remain_s}s) "
                          f"— bo qua quet vong nay, AI van cham tin dang cho binh thuong.")
                    RSS_SOURCES = []
                else:
                    _last_rss_scan_ts = now_ts
                    _rss_mode_str = f"qua CF proxy ({GEMINI_PROXY_URL})" if (IS_CLOUD and GEMINI_PROXY_URL) else "truc tiep"
                    print(f"[RSS] {BOT_ENV}: den gio quet lai (moi {RSS_SCAN_INTERVAL_CLOUD_S}s) "
                          f"— quet RSS {_rss_mode_str}...")

            # Headers chung — Kitco can Referer, Google News khong can
            _rss_headers_kitco = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                              'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
                'Accept-Encoding': 'gzip, deflate, br',
                'Connection': 'keep-alive',
                'Referer': 'https://news.kitco.com/',
            }
            _rss_headers_google = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                              'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
                'Accept': 'application/rss+xml, application/xml, text/xml, */*',
                'Accept-Language': 'en-US,en;q=0.9',
                'Accept-Encoding': 'gzip, deflate, br',
            }

            # [FIX BUG 2] Reuse _rss_session da tao truoc while True.
            # Neu session bi loi (None hoac exception truoc do), recreate ngay tai day.
            if _rss_session is None:
                _rss_session = _make_rss_session()
                print("[RSS] _rss_session da duoc recreate sau loi truoc do")

            all_entries     = []
            seen_titles_rss = set()
            _rss_ok_count   = 0

            for src_name, rss_url in RSS_SOURCES:
                try:
                    _entries_this_source = []
                    _fetch_ok = False

                    # [DA GO BO rss2json 2026-07] — PHUC HOI CHO CLOUD 2026-07
                    # Google News block IP Cloudflare datacenter (khong bypass bang
                    # header). rss2json.com co residential IP, Google khong block.
                    # Logic:
                    #   CLOUD + Google News -> rss2json.com (residential IP)
                    #   CLOUD + Kitco       -> CF proxy (Kitco OK voi CF IP)
                    #   PC                  -> direct (giu nguyen nhu cu)
                    _h = _rss_headers_kitco if "Kitco" in src_name else _rss_headers_google
                    _t = 15 if "Kitco" in src_name else 12

                    _is_google_news = "news.google.com" in rss_url
                    _use_rss2json   = IS_CLOUD and _is_google_news

                    if _use_rss2json:
                        # Uu tien: Google Apps Script (real-time) > feed2json/rss2json
                        _gs_ok = False
                        if GOOGLE_SCRIPT_RSS_URL:
                            # [P1] Google Apps Script: fetch raw RSS XML, feedparser parse
                            _gs_fetch_url = (
                                f"{GOOGLE_SCRIPT_RSS_URL.rstrip('/')}"
                                f"?url={urllib.parse.quote(rss_url, safe='')}"
                            )
                            try:
                                _rgs = _rss_session.get(_gs_fetch_url, timeout=_t)
                                print(f"[RSS] {src_name}: GScript HTTP {_rgs.status_code}")
                                if (_rgs.status_code == 200
                                        and len(_rgs.content) > 300
                                        and b'error' not in _rgs.content[:50].lower()):
                                    _gfeed = feedparser.parse(_rgs.content)
                                    if _gfeed.entries:
                                        _entries_this_source = _gfeed.entries
                                        _fetch_ok = True
                                        _gs_ok    = True
                                        print(f"[RSS] {src_name}: GScript OK "
                                              f"— {len(_entries_this_source)} entries")
                                    else:
                                        print(f"[RSS] {src_name}: GScript tra ve 0 entries "
                                              f"— fallback feed2json.")
                                else:
                                    print(f"[RSS] {src_name}: GScript HTTP {_rgs.status_code} "
                                          f"— fallback feed2json.")
                            except Exception as _gse:
                                print(f"[RSS] {src_name}: GScript loi ({_gse}) "
                                      f"— fallback feed2json.")

                        if not _gs_ok:
                            # [P2] feed2json / rss2json fallback
                            _is_rss2json_svc = "rss2json.com" in RSS2JSON_API_BASE
                            if _is_rss2json_svc:
                                _r2j_params = (
                                    f"?rss_url={urllib.parse.quote(rss_url, safe='')}"
                                    f"&count={RSS2JSON_COUNT}"
                                )
                                if RSS2JSON_API_KEY:
                                    _r2j_params += f"&api_key={RSS2JSON_API_KEY}"
                            else:
                                _r2j_params = f"?url={urllib.parse.quote(rss_url, safe='')}"
                            _r2j_url  = RSS2JSON_API_BASE + _r2j_params
                            _svc_name = "rss2json" if _is_rss2json_svc else "feed2json"
                            _r2 = _rss_session.get(_r2j_url, timeout=_t)
                            print(f"[RSS] {src_name}: {_svc_name} HTTP {_r2.status_code}")
                            if _r2.status_code == 200:
                                _j = _r2.json()
                                _raw_items = _j.get("items", [])
                                _ok = (_j.get("status") == "ok") if _is_rss2json_svc else isinstance(_raw_items, list)
                                if _ok:
                                    class _F2JEntry:
                                        __slots__ = ("title", "link", "published", "summary")
                                        def __init__(self, item):
                                            self.title     = item.get("title", "")
                                            self.link      = item.get("url",
                                                             item.get("link",
                                                             item.get("id", "")))
                                            self.published = item.get("date_published",
                                                             item.get("pubDate", ""))
                                            self.summary   = item.get("content_html",
                                                             item.get("summary",
                                                             item.get("description", "")))
                                    _entries_this_source = [_F2JEntry(it) for it in _raw_items]
                                    _fetch_ok = True
                                    print(f"[RSS] {src_name}: {_svc_name} OK "
                                          f"— {len(_entries_this_source)} entries")
                                else:
                                    print(f"[RSS] {src_name}: {_svc_name} loi "
                                          f"status={_j.get('status','?')} "
                                          f"msg={_j.get('message','?')}")
                            else:
                                print(f"[RSS] {src_name}: {_svc_name} HTTP {_r2.status_code}, bo qua.")
                    else:
                        # Cloud Kitco/other RSS: proxy de lay RSS qua server khong bi geo-block.
                        # Uu tien: GEMINI_PROXY_URL (CF Worker) hoac GOOGLE_SCRIPT_RSS_URL.
                        _rss_fetch_proxy = GEMINI_PROXY_URL or (GOOGLE_SCRIPT_RSS_URL if IS_CLOUD else "")
                        if IS_CLOUD and _rss_fetch_proxy:
                            _proxy_base = _rss_fetch_proxy.rstrip("/")
                            _fetch_url  = f"{_proxy_base}?url={urllib.parse.quote(rss_url, safe='')}"
                        else:
                            _fetch_url = rss_url
                        _r = _rss_session.get(_fetch_url, headers=_h, timeout=_t)

                        if _r.status_code == 200 and len(_r.content) > 300:
                            _feed = feedparser.parse(_r.content)
                            _entries_this_source = _feed.entries
                            _fetch_ok = True
                        else:
                            print(f"[RSS] {src_name}: HTTP {_r.status_code}, bo qua."
                                  f" | url={_fetch_url[:80]}")

                    if _fetch_ok:
                        # Pre-filter theo phien giao dich — khop voi AGE-GATE ben duoi.
                        # _session_cutoff_utc(): dau phien hien tai (UTC timestamp).
                        # Phien: Asian 00:00-08:00 UTC | London 08:00-13:00 UTC
                        #        NY 13:00-22:00 UTC    | Off 22:00-00:00 UTC
                        # Chi lay tin tu dau phien hien tai tro di.
                        # Fallback: neu entry khong co ngay -> van giu (AGE-GATE xu ly sau)
                        _rss_session_cutoff = _session_cutoff_utc()

                        _new = []
                        _skipped_old = 0
                        for _e in _entries_this_source:
                            if _e.title in seen_titles_rss:
                                continue
                            _e_pub_ts = None
                            try:
                                _ep_str = getattr(_e, 'published', '') or ''
                                if _ep_str:
                                    _ep_dt = dateparser.parse(
                                        _ep_str,
                                        settings={
                                            'RETURN_AS_TIMEZONE_AWARE': True,
                                            'TO_TIMEZONE': 'UTC',
                                        }
                                    )
                                    if _ep_dt is not None:
                                        _e_pub_ts = _ep_dt.timestamp()
                            except Exception:
                                pass

                            if _e_pub_ts is not None and _e_pub_ts < _rss_session_cutoff:
                                _skipped_old += 1
                                continue  # tin ngoai phien hien tai — bo qua
                            _new.append(_e)

                        seen_titles_rss.update(_e.title for _e in _new)
                        all_entries.extend(_new)
                        _rss_ok_count += 1
                        print(f"[RSS] {src_name}: {len(_new)} entries trong phien "
                              f"(bo qua {_skipped_old} tin cu, tong: {len(all_entries)})")

                except Exception as _e:
                    print(f"[RSS] {src_name} loi: {type(_e).__name__}: {_e} — bo qua.")
                    # [FIX 4] Chi recreate session neu la loi ket noi/SSL
                    _is_conn_err = any(kw in type(_e).__name__.lower()
                                       for kw in ('connect', 'ssl', 'timeout',
                                                  'protocol', 'chunked'))
                    if _is_conn_err:
                        try: _rss_session.close()
                        except Exception: pass
                        _rss_session = _make_rss_session()
                        print(f"[RSS] Recreate session do loi ket noi: "
                              f"{type(_e).__name__}")
            # [FIX BUG 2] KHONG close session o day — reuse sang vong lap ke tiep

            if _rss_ok_count == 0 and RSS_SOURCES:
                print("[RSS] CANH BAO: Tat ca nguon RSS deu that bai vong nay!")

            # Tao feed gia lap de dung chung code xu ly entry ben duoi
            class _FakeFeed:
                def __init__(self, entries): self.entries = entries
            feed = _FakeFeed(all_entries)
            print(f"[SCAN] {_rss_ok_count}/{len(RSS_SOURCES)} nguon OK — "
                  f"tong {len(all_entries)} entries truoc dedup")

            if not feed or not feed.entries:
                print(f"[SCAN] Khong co entries")
            else:
                # [DEDUP OPT] existing_titles_set: O(1) exact-match check thay vi O(n) list scan.
                # existing_titles_lower: normalized key (lower+strip) de SequenceMatcher khong
                # can goi .lower() lap lai moi lan so sanh.
                # existing_urls: set URL that — giu nguyen logic cu, da la set.
                existing_titles_set   = {i['title'] for i in db}
                existing_titles_lower = [i['title'].lower().strip() for i in db]
                # [V6.1 FIX] Dedup kep: theo URL that de bat bai trung title khac nhau
                existing_urls   = {i.get('_tmp_url', '') for i in db if i.get('_tmp_url', '')}
                new_count       = 0
                _scan_entry_idx = 0    # dem thu tu entry trong vong scan nay (dung lam ts offset)

                # ── [SCAN-SAVE] Hang so retry cho tung entry ──────────────────
                MAX_ENTRY_RETRIES = 3   # so lan thu lai toi da neu fetch/save loi
                RETRY_DELAY       = 2   # giay cho giua cac lan thu lai

                for e in feed.entries:
                    # ── Kiem tra trung lap TRUOC khi lam gi nang ──────────────
                    try:
                        # [V6.1 FIX] Lay URL 1 lan duy nhat o day, tai su dung xuong duoi
                        # Tranh goi _extract_real_url_from_entry 2 lan (gay log [URL-ENTRY] x2)
                        _entry_url = _extract_real_url_from_entry(e)

                        # Dedup theo URL that truoc (nhanh hon)
                        if _entry_url and _entry_url in existing_urls:
                            continue

                        # ── [PARSE THOI GIAN ENTRY — dung chung cho blacklist + dedup] ──
                        # Parse 1 lan o day, tai su dung cho ca 2 buoc kiem tra ben duoi.
                        # Tranh parse 2 lan (o day va trong retry loop ben duoi).
                        _entry_pub_ts = now_ts   # fallback = now neu khong parse duoc
                        try:
                            _ep_str = getattr(e, 'published', '') or ''
                            if _ep_str:
                                _ep_dt = dateparser.parse(
                                    _ep_str,
                                    settings={
                                        'RETURN_AS_TIMEZONE_AWARE': True,
                                        'TO_TIMEZONE': 'UTC',
                                        'PREFER_LOCALE_DATE_ORDER': False,
                                    }
                                )
                                if _ep_dt is not None:
                                    if _ep_dt.tzinfo is None:
                                        _ep_dt = _ep_dt.replace(tzinfo=timezone.utc)
                                    _entry_pub_ts = min(_ep_dt.timestamp(), now_ts + 300)
                        except Exception:
                            pass

                        # ── [RSS AGE GATE] Loc tin cu ngay tai dau vao RSS ──────────────
                        # Chi xu ly tin co pub_ts >= dau phien hien tai.
                        # Fallback: neu parse that bai (_entry_pub_ts == now_ts) -> cho qua.
                        _rss_age_gate_cutoff = _session_cutoff_utc()
                        _pub_ts_was_parsed   = (_entry_pub_ts != now_ts)
                        if _pub_ts_was_parsed and _entry_pub_ts < _rss_age_gate_cutoff:
                            _age_min   = int((now_ts - _entry_pub_ts) / 60)
                            _cutoff_vn = datetime.fromtimestamp(
                                _rss_age_gate_cutoff, tz=_VN_TZ).strftime('%H:%M')
                            print(f"[AGE-GATE] Bo qua tin cu {_age_min}min "
                                  f"(pub truoc {_cutoff_vn} VN): {e.title[:60]}")
                            continue

                        # ── [NOISE TITLE FILTER] Loc tin khong phai breaking news ────────
                        # Skip tin dang: weekly forecast, video recap, monthly outlook...
                        # Loc TRUOC dedup va DB save — tranh waste Gemini call cho tin nhieu.
                        # Pattern duoc dinh nghia trong NOISE_TITLE_PATTERNS (compile 1 lan).
                        if _is_noise_title(e.title):
                            print(f"[NOISE-FILTER] Skip tin nhieu (weekly/video/outlook): "
                                  f"{e.title[:70]}")
                            existing_titles_set.add(e.title)   # danh dau da xu ly
                            existing_titles_lower.append(e.title.lower().strip())
                            continue

                        # ── [CLEANUP BLACKLIST v2 — TIME-AWARE] ─────────────────────────
                        # Tranh resave tin vua bi cleanup (RSS Google van tra ve tin 8-16h cu).
                        # v2: chi block khi CUNG title VA CUNG PHIEN (pub_ts >= session_cutoff).
                        # Tin cung tieu de nhung KHAC PHIEN -> khong block -> scan binh thuong.
                        # Vi du: "Gold falls today" phien Asian bi cleanup
                        #        -> "Gold falls today" phien London van duoc scan OK.
                        if _is_in_cleaned_blacklist(e.title, _entry_pub_ts):
                            continue

                        # ── [DEDUP TITLE + PHIEN GIAO DICH — SESSION-AWARE] ─────────────
                        # Nguyen tac: tin bi coi la trung lap khi:
                        #   (1) Similarity tieu de > 0.85 (giong nhau cao), VA
                        #   (2) Ca hai tin deu nam TRONG CUNG PHIEN GIAO DICH hien tai.
                        #
                        # [DEDUP OPT v2] 2 buoc, tu nhanh den cham:
                        #   Buoc A: Exact-match O(1) vao existing_titles_set — bat trung hop
                        #           tieu de y chang (pho bien nhat), khong can Gemini.
                        #   Buoc B: Fuzzy SequenceMatcher O(n) — chi chay khi Buoc A khong match.
                        #           Dung existing_titles_lower (da normalized) de tranh
                        #           goi .lower() lap lai moi lan so sanh.
                        #           Filter them: chi so sanh voi tin CUNG PHIEN (ts >= cutoff)
                        #           truoc — giam n thuc te xuong con tin phien hien tai.
                        #
                        # Moc thoi gian dung: _session_cutoff_utc() — da co san trong bot.
                        # Phien giao dich (UTC):
                        #   Asian  : 00:00-08:00 UTC | London: 08:00-13:00 UTC
                        #   NY     : 13:00-22:00 UTC | Off   : 22:00-00:00 UTC
                        #
                        # Muc tieu:
                        #   - Cung tieu de, CUNG PHIEN -> skip (trung lap that su)
                        #   - Cung tieu de, KHAC PHIEN (tin cu truoc cutoff) -> scan OK
                        #   - Khac tieu de, bat ky phien -> scan OK
                        _dedup_session_cutoff = _session_cutoff_utc()
                        _e_title_lower        = e.title.lower().strip()
                        # [FIX] Normalized version (da strip source suffix) de dung trong
                        # Buoc B (fuzzy) va Buoc C (token-set). Buoc A van dung raw title
                        # vi existing_titles_set luu raw title goc (backward compat).
                        _e_title_norm         = _normalize_title_for_dedup(e.title)

                        # Buoc A: Exact-match O(1)
                        is_duplicate = e.title in existing_titles_set

                        # Buoc B: Fuzzy check — chi khi chua match exact
                        if not is_duplicate:
                            # Chi fuzzy-check tin trong cung phien de giam n thuc te
                            _session_db = [
                                n for n in db
                                if n.get('timestamp', 0) >= _dedup_session_cutoff
                            ]
                            is_duplicate = any(
                                difflib.SequenceMatcher(
                                    None, _e_title_norm,
                                    _normalize_title_for_dedup(n.get('title', ''))
                                ).ratio() > 0.80
                                for n in _session_db
                            )
                        # Buoc C: Token-set Jaccard — bat bien the dao tu / them-bot tu phu.
                        # SequenceMatcher nhan xet theo vi tri ky tu:
                        #   "XAU/USD Gold Forecast Weekly" vs "Gold Forecast XAU/USD"
                        #   -> ratio thap du cung tu -> lot qua Buoc B.
                        # Jaccard(giao/hop tap tu) bat duoc dang nay.
                        # [FIX] Dung _e_title_norm va _normalize_title_for_dedup()
                        # de strip source suffix truoc khi token-split.
                        # Nguong 0.78: du cao tranh false-positive, du thap bat bien the thiet thuc.
                        if not is_duplicate and _session_db:
                            _tokens_new = set(_e_title_norm.split())
                            _tokens_new = {t for t in _tokens_new if len(t) > 2}
                            if _tokens_new:
                                for _n in _session_db:
                                    _t_existing = set(
                                        _normalize_title_for_dedup(
                                            _n.get('title', '')
                                        ).split()
                                    )
                                    _t_existing = {t for t in _t_existing if len(t) > 2}
                                    if not _t_existing:
                                        continue
                                    _intersection = len(_tokens_new & _t_existing)
                                    _union        = len(_tokens_new | _t_existing)
                                    if _union > 0 and (_intersection / _union) > 0.78:
                                        is_duplicate = True
                                        break

                        if is_duplicate:
                            continue

                        total_scraped += 1
                        # [NANG CAP] Bo loc HOT_KEYWORDS / ELITE_SOURCES.
                        # Moi tin tu RSS deu duoc dua cho AI phan loai va cham diem.
                        # AI Gemini se tu quyet dinh tin nao anh huong den vang XAU/USD.
                        session_elite += 1
                    except Exception as _dup_err:
                        print(f"[SCAN] LOI kiem tra trung lap: {_dup_err} — bo qua entry nay")
                        continue

                    # ── [V6 - TITLE ONLY SCAN] Chi luu tieu de, khong fetch HTML ──────
                    # AI se tu tim noi dung qua Google Search Grounding trong buoc SCORE
                    _saved = False
                    for _attempt in range(1, MAX_ENTRY_RETRIES + 1):
                        try:
                            # [OPT] Tai su dung _entry_pub_ts da parse o buoc dedup phia tren.
                            # Khong parse lai dateparser (tranh double-parse, nhat quan thoi gian).
                            #
                            # [FIX DISPLAY] Neu pub_ts cua bai bao < session_cutoff thi cleanup se
                            # xoa tin ngay sau khi bot vua cham xong (bug chinh trong log).
                            # Giai phap: luu timestamp = now_ts de cleanup giu lai.
                            # vn_pub van hien thi gio dang bai that (pub_ts) de nguoi dung biet.
                            # Vi du: bai dang 03:11 VN, cutoff 15:00 VN
                            #   -> DB timestamp = now (~21:26) -> cleanup OK, tin khong bi xoa
                            #   -> vn_pub = '24/05 03:11' (giu nguyen gio that)
                            try:
                                _sess_cutoff_scan = _session_cutoff_utc()
                            except Exception:
                                _sess_cutoff_scan = now_ts - 43200
                            if _entry_pub_ts < _sess_cutoff_scan:
                                # [FIX TIMESTAMP TRUNG] Them offset nho theo thu tu entry
                                # tranh 2 tin scan cung vong bi gán cung now_ts (sort loi)
                                utc_ts = now_ts + (_scan_entry_idx * 0.001)
                                _pub_vn_str = datetime.fromtimestamp(_entry_pub_ts, tz=_VN_TZ).strftime('%d/%m %H:%M')
                                print(f'[SCAN] pub_ts cu ({_pub_vn_str}) < session_cutoff -> dung now_ts+{_scan_entry_idx*0.001:.3f} lam DB timestamp')
                            else:
                                utc_ts = _entry_pub_ts
                            vn_dt  = datetime.fromtimestamp(_entry_pub_ts, tz=_VN_TZ)   # hien thi gio dang bai that
                            # [V6.1 FIX] Dung _entry_url da lay o buoc dedup, KHONG goi lai
                            # _extract_real_url_from_entry lan nua (tranh log [URL-ENTRY] x2)
                            article_url = _entry_url

                            source_obj    = getattr(e, 'source', None)
                            src_href      = getattr(source_obj, 'href', '') if source_obj else ''
                            try:
                                from urllib.parse import urlparse as _urlparse
                                _parsed       = _urlparse(src_href)
                                source_domain = _parsed.netloc or src_href
                            except Exception:
                                source_domain = ''

                            # [V6] Chi luu title, khong fetch HTML
                            # AI se dung Google Search Grounding de tu tim noi dung
                            print(f"[SCAN] +title_only entry: {e.title[:70]}")

                            new_entry = {
                                'title':         e.title,
                                'vn_pub':        vn_dt.strftime("%d/%m %H:%M"),
                                'timestamp':     utc_ts,          # dung cho cleanup/dedup (co the = now_ts)
                                'pub_ts':        _entry_pub_ts,   # [FIX SORT] gio dang bai THAT dung de sort display
                                'diem':          5.0,
                                'status':        'WAITING',
                                'summary':       'Waiting for AI grounding...',
                                'fetch_mode':    'title_only',        # AI se update sau
                                'full_content':  e.title,             # placeholder
                                'source_domain': source_domain,
                                '_tmp_url':      article_url,         # giu URL de log / fallback
                                'scan_retry':    _attempt - 1,
                            }

                            # [V6.1 FIX] Khong ghi DB moi entry — gom lai ghi 1 lan cuoi loop
                            db.append(new_entry)
                            existing_titles_set.add(e.title)
                            existing_titles_lower.append(e.title.lower().strip())
                            if article_url:
                                existing_urls.add(article_url)

                            new_count += 1
                            _scan_entry_idx += 1   # tang counter sau moi entry luu thanh cong
                            _saved = True
                            print(f"[SCAN] +1 saved (attempt {_attempt}): {e.title[:70]}")
                            break  # thanh cong, thoat retry loop

                        except Exception as _entry_err:
                            import traceback
                            print(f"[SCAN] LOI entry attempt {_attempt}/{MAX_ENTRY_RETRIES}: {_entry_err}")
                            print(traceback.format_exc())
                            if _attempt < MAX_ENTRY_RETRIES:
                                print(f"[SCAN] Thu lai sau {RETRY_DELAY}s...")
                                time.sleep(RETRY_DELAY)
                            else:
                                print(f"[SCAN] SKIP entry sau {MAX_ENTRY_RETRIES} lan that: {e.title[:60]}")

                    if not _saved:
                        # Da het retry, ghi nhan title de khong quet lai trong vong nay
                        try:
                            existing_titles_set.add(e.title)
                            existing_titles_lower.append(e.title.lower().strip())
                        except Exception:
                            pass

                # [V6.1 FIX] Ghi DB 1 lan duy nhat sau khi quet xong tat ca entries
                if new_count > 0:
                    save_db(db)
                    print(f"[SCAN] Ket qua: {new_count} tin moi (tong DB: {len(db)}) — da luu DB")
                else:
                    print(f"[SCAN] Ket qua: 0 tin moi (tong DB: {len(db)})")

        except Exception as err:
            import traceback
            print(f"[SCAN] LOI NGHIEM TRONG: {err}")
            print(traceback.format_exc())
            current_task = f"SCAN ERROR: {str(err)[:50]}"

        # ── 2. GOI AI CHAM DIEM ──────────────────────────────────────
        # [M5-LOCK DA XOA] Bot cham tin lien tuc bat ky luc nao.
        # Toi da SCORE_PER_CYCLE tin/vong, sau do quay lai scan RSS.
        # ── [PERM_ERROR QUEUE] Danh dau tin loi vinh vien (retry >= 3) ─────
        # Thay vi FAILED (skip han), dung PERM_ERROR de bot quay lai cham sau
        # khi het tin WAITING/ERROR moi. Tin PERM_ERROR van trong session hom nay
        # -> sang ngay moi cleanup xoa theo cutoff nhu binh thuong.
        # ─────────────────────────────────────────────────────────────────────
        needs_save = False
        for i in range(len(db)):
            retries = db[i].get('retry', 0)
            if retries >= 3 and db[i].get('status') not in ['DONE', 'FAILED', 'PERM_ERROR']:
                db[i].update({
                    'status':  'PERM_ERROR',
                    'summary': f"Loi vinh vien (503/server busy) — se retry sau khi het tin moi",
                    'diem':    5.0,
                })
                needs_save = True
                print(f"[PERM-ERR] Danh dau PERM_ERROR: {db[i]['title'][:60]}")

        # ── BUILD PENDING LIST — Chi lay WAITING/ERROR (retry < 3) ──────────
        pending = sorted(
            [i for i, n in enumerate(db)
             if n.get('status') in ['WAITING', 'ERROR'] and n.get('retry', 0) < 3],
            # [FIX] Uu tien: tin MOI NHAT truoc (PRIMARY); fetch_mode chi la tiebreaker
            # khi cung timestamp (full/grounded truoc, title_only sau).
            # Truoc day: fetch_mode la PRIMARY → tin cu co full content cham truoc
            # tin moi hon co title_only → sat voi yeu cau cua nguoi dung.
            key=lambda i: (
                -db[i].get('timestamp', 0),                                         # moi nhat truoc
                1 if db[i].get('fetch_mode', 'title_only') == 'title_only' else 0, # full content bonus
            ),
        )

        # ── [PERM_ERROR RETRY] Neu het tin moi, quay lai cham tin PERM_ERROR ──
        # Uu tien: WAITING/ERROR (tin moi) LUON duoc xu ly truoc.
        # Chi xu ly PERM_ERROR khi pending == [] (khong co tin moi nao cho cham).
        # Sap xep PERM_ERROR theo tin MOI NHAT truoc (timestamp giam dan).
        # Neu dang cham PERM_ERROR ma co tin moi xuat hien -> phat hien qua
        # _perm_error_new_news_check() truoc moi tin, quay ve pending chinh.
        # ─────────────────────────────────────────────────────────────────────
        _perm_error_queue = []
        _processing_perm_error = False
        if not pending:
            _perm_error_queue = sorted(
                [i for i, n in enumerate(db) if n.get('status') == 'PERM_ERROR'],
                key=lambda i: -db[i].get('timestamp', 0),   # moi nhat truoc
            )
            if _perm_error_queue:
                _processing_perm_error = True
                print(f"[PERM-ERR] Het tin moi — bat dau retry {len(_perm_error_queue)} "
                      f"tin PERM_ERROR (moi nhat truoc)")

        # Chon batch can xu ly: uu tien pending (tin moi), sau do perm_error
        _active_queue   = pending if pending else _perm_error_queue

        # [AUTO - CROSS-INSTANCE CLAIM] Loai bo nhung tin dang duoc instance
        # KIA (PC hoac ALWAYSDATA — nguoc voi BOT_ENV cua chinh minh) claim va
        # con "tuoi" — tranh ca 2 instance cung cham trung 1 tin khi PC vua
        # bat len giua luc cloud dang xu ly (xem PROCESSING_CLAIM_STALE_S).

        # [PC EMPTY-CLAIMS TRIGGER] Neu claims trong (cloud vua wipe sau khi upload
        # xong) -> PC pull GitLab ngay lap tuc de thay items DONE, khong cho 120s.
        # Min cooldown 30s tranh over-pull trong truong hop nhieu vong lien tiep.
        if not IS_CLOUD and GITLAB_TOKEN and _active_queue:
            try:
                _pre_claims = pull_processing_claims()
                if not _pre_claims:  # Claims rong = cloud vua xong + wipe
                    _now_ec = time.time()
                    if _now_ec - _last_pc_pull_ts >= 30:
                        print("[PC-PULL] Claims rong — cloud vua finish/wipe → pull GitLab ngay!")
                        db = gitlab_pull_db(db, _now_ec)
                        _last_pc_pull_ts = _now_ec
                        save_db(db)
                        # Re-build pending sau khi pull (DB da co items DONE moi)
                        pending = sorted(
                            [i for i, n in enumerate(db)
                             if n.get('status') in ['WAITING', 'ERROR'] and n.get('retry', 0) < 3],
                            key=lambda i: (
                                1 if db[i].get('fetch_mode', 'title_only') == 'title_only' else 0,
                                -db[i].get('timestamp', 0)
                            ),
                        )
                        _active_queue = pending if pending else _perm_error_queue
            except Exception as _ec_err:
                pass  # Loi nho, bo qua, filter van chay binh thuong

        _active_queue = filter_out_claimed_by_other_instance(_active_queue, db)

        # [FIX FALLBACK] Dung _combined_slots_available() thay vi chi
        # key_manager.total_slots_available() — neu khong, khi model chinh
        # het RPD toan bo thi batch_size = 0 va vong lap ben duoi khong
        # bao gio chay, du model du phong van con nguyen quota.
        slots_available = _combined_slots_available()
        # [SCORE_PER_CYCLE] Gioi han so tin cham moi vong de dam bao RSS
        # duoc quet lai sau moi ~30s, khong bi ket cham ca batch lon.
        batch_size = min(len(_active_queue), max(1, slots_available), SCORE_PER_CYCLE)
        # [IS_CLOUD] Cap batch=1: processing_claims.json chi giu 1 tin moi luc.
        # Tranh PC bi block nhieu tin 1 luc khi cloud dang xu ly; on cloud 503
        # chi can handoff 1 tin roi PC nhan ngay.
        if IS_CLOUD and batch_size > 1:
            batch_size = 1

        # [AUTO QUIET HOURS] Sau khung gio dem khuya (mac dinh 02:00-07:00
        # VN), TAM DUNG hoan toan viec goi AI cham diem (batch_size ep ve
        # 0) de tiet kiem quota/tai nguyen — RSS scan O TREN (da chay xong
        # truoc doan nay trong cung vong lap) KHONG bi anh huong, tin moi
        # van duoc ghi nhan vao DB o dang WAITING/title_only binh thuong,
        # se duoc cham BU ngay khi het gio quiet (khong bi mat tin).
        _in_quiet_hours  = _is_ai_quiet_hours_now()
        _in_weekend      = _is_market_weekend()
        _in_pause        = _in_quiet_hours or _in_weekend
        if _in_pause:
            _now_vn_str  = datetime.now(tz=_VN_TZ).strftime("%H:%M")
            _pause_label = (
                f"WEEKEND ({datetime.now(tz=_VN_TZ).strftime('%A')}) — thi truong dong cua"
                if _in_weekend
                else f"QUIET HOURS ({AI_QUIET_START_HOUR_VN:02d}:00-{AI_QUIET_END_HOUR_VN:02d}:00 VN)"
            )
            print(f"[PAUSE] {_now_vn_str} VN | {_pause_label} "
                  f"— tam dung AI cham diem ({len(_active_queue)} tin dang cho).")
            set_task(f"PAUSE: {_pause_label} — {len(_active_queue)} tin cho")
            batch_size = 0
        _in_quiet_hours = _in_pause  # Alias cho cac check phia duoi (giu tuong thich)

        if _processing_perm_error:
            set_task(f"RETRY PERM_ERROR {min(batch_size, slots_available)}/{len(_perm_error_queue)} | slots={slots_available}")
        elif not _in_quiet_hours:
            set_task(f"PROCESSING {min(batch_size, slots_available)}/{len(pending)} pending | slots={slots_available}")

        # [AUTO - CROSS-INSTANCE CLAIM] Bao cho instance kia (PC/ALWAYSDATA)
        # biet cac tin trong batch nay dang duoc CHINH MINH xu ly — de instance
        # kia loai chung ra khoi batch cua no (xem filter_out_claimed_by_other_instance
        # o tren). Claim ca batch 1 lan (khong claim tung tin rieng le) de
        # giam so lan goi GitLab API.
        _batch_titles = [db[i]['title'] for i in _active_queue[:batch_size]]
        if IS_CRON_MODE and batch_size > 0:
            _cron_score_attempts[0] += 1
        if _batch_titles:
            try:
                _claims_now = pull_processing_claims()
                for _t in _batch_titles:
                    _claims_now[_t] = {"by": BOT_ENV, "ts": time.time()}
                push_processing_claims(_claims_now)
            except Exception as _claim_err:
                print(f"[CLAIM] Loi claim batch (khong chan xu ly): {_claim_err}")

        # [PRE-BATCH PULL] Pull DB tu GitLab truoc khi bat dau scoring batch.
        # Muc dich: lay _cached_gather ma cloud da luu sau 503 handoff —
        # tranh PC search lai tu dau (local DB chua co cache, chi GitLab moi co).
        # [RETRY x3] Neu pull loi (mang, GitLab rate limit...) → thu lai 2s x 3 lan
        # truoc khi dung DB local. Dam bao 1 loi tam thoi khong mat cache.
        # [FIX ORDER] Dung list (co thu tu) thay vi set de giu nguyen thu tu sort.
        if batch_size > 0 and GITLAB_TOKEN and GITLAB_PROJECT_ID:
            # Luu thu tu CHINH XAC cua queue (list, khong phai set — set mat thu tu)
            _prebatch_title_order = [db[k]['title'] for k in _active_queue]
            _prebatch_titles_set  = set(_prebatch_title_order)  # cho O(1) lookup
            _prebatch_pull_ok = False
            for _pb_attempt in range(3):
                try:
                    db = gitlab_pull_db(db, time.time())
                    save_db(db)
                    # Remap queue: tim lai index moi theo title, GIU NGUYEN THU TU CU
                    _title_to_idx = {
                        n.get('title', ''): j for j, n in enumerate(db)
                        if n.get('title') in _prebatch_titles_set
                    }
                    _active_queue = [
                        _title_to_idx[t] for t in _prebatch_title_order  # list → thu tu giu nguyen
                        if t in _title_to_idx
                    ]
                    if not _active_queue:
                        # Fallback an toan: scan lai toan bo de lay queue
                        _active_queue = sorted(
                            [j for j, n in enumerate(db)
                             if n.get('status') in ['WAITING', 'ERROR']
                             and n.get('title') in _prebatch_titles_set],
                            key=lambda j: -db[j].get('timestamp', 0),
                        )
                    _prebatch_pull_ok = True
                    break  # pull thanh cong, thoat retry
                except Exception as _prebatch_err:
                    if _pb_attempt < 2:
                        print(f"[PRE-BATCH] Lan {_pb_attempt+1} loi: {_prebatch_err} "
                              f"— doi 2s roi thu lai...")
                        time.sleep(2)
                    else:
                        print(f"[PRE-BATCH] Het 3 lan thu ({_prebatch_err}) "
                              f"— dung DB local, co the thieu 503-cache")

        for idx, i in enumerate(_active_queue[:batch_size]):
            # [FIX FALLBACK] Tuong tu tren — check ca slots model du phong
            # khi model chinh da het RPD toan bo, tranh dung batch oan.
            slots_now = _combined_slots_available()
            if slots_now <= 0:
                print(f"[RATE] Batch tam dung: tat ca key (ca model chinh & du phong) het slot")
                break

            # [M5-LOCK DA XOA] Bot cham lien tuc, khong con bi chan boi M5 window.
            # Key rotation + RPM window trong acquire_next() tu xu ly rate limit.

            # ── [PERM_ERROR CHECK] Truoc moi tin PERM_ERROR: check co tin moi chua ──
            # Neu co tin WAITING/ERROR moi xuat hien trong luc dang xu ly PERM_ERROR
            # -> Dung lai, quay ve xu ly tin moi ngay (PERM_ERROR xu ly sau).
            # Neu Gemini dang xu ly tin PERM_ERROR nay: cho xong roi moi check.
            # (check nay chi chay TRUOC khi bat dau goi Gemini)
            if _processing_perm_error and idx > 0:
                _fresh_waiting = [
                    n for n in db
                    if n.get('status') in ['WAITING', 'ERROR'] and n.get('retry', 0) < 3
                ]
                if _fresh_waiting:
                    print(f"[PERM-ERR] Phat hien {len(_fresh_waiting)} tin moi WAITING/ERROR "
                          f"— tam dung PERM_ERROR, uu tien tin moi truoc")
                    save_db(db)
                    break   # Thoat loop, vong lap chinh se xu ly tin moi o vong ke tiep

            title         = db[i]['title']
            source_domain = db[i].get('source_domain', '')
            fetch_mode    = 'title_only'
            content       = title   # placeholder V6 — Gemini tu search

            if _processing_perm_error:
                # Reset retry cua PERM_ERROR de Gemini xu ly nhu binh thuong.
                # Doc retries TRUOC khi reset (de log), nhung cac xu ly loi sau
                # nay se dung db[i].get('retry', 0) truc tiep (sau reset = 0).
                _retries_old = db[i].get('retry', 0)
                db[i]['retry'] = 0
                db[i]['status'] = 'WAITING'
                db[i]['summary'] = f"PERM_ERROR retry ({idx+1}/{len(_perm_error_queue)})..."
                print(f"[PERM-ERR] Bat dau retry [{idx+1}/{len(_perm_error_queue)}] "
                      f"(retry_cu={_retries_old}): {title[:60]}")
            else:
                db[i]['summary'] = f"AI dang xu ly ({idx+1}/{batch_size})..."

            # [FIX] Doc retries SAU khi da reset (neu PERM_ERROR da reset ve 0).
            # Dam bao moi xu ly loi ben duoi dung gia tri chinh xac.
            retries = db[i].get('retry', 0)

            save_db(db)
            display(db)

            _score_label = f"PERM_ERROR retry {idx+1}/{len(_perm_error_queue)}" if _processing_perm_error else f"AI GROUNDING {idx+1}/{batch_size}"
            set_task(f"{_score_label}: {title[:40]}...")
            print(f"[SCORE] grounding mode | {title[:60]}")

            # ── [WORK TIMER] Ghi nhan thoi diem bat dau xu ly tin nay ──────
            _work_start_t = time.time()

            # ── GOI AI — TU DAY AI DANG LAM VIEC ──────────────────────────
            # M5 lock co the kich hoat trong khi AI dang chay.
            # Khong ngat — de AI tra ve hoan toan.
            # [GROQ ROUTER] call_ai_priority() tu quyet dinh Groq hay Gemini
            # tuy BOT_ENV (xem docstring cua ham) — cung return contract nhu cu.
            #
            # [AUTO PHASE2 HARD TIMEOUT] Truoc day goi truc tiep (blocking) —
            # neu call_ai_priority() bi treo that su, CA vong lap chinh (RSS
            # scan + cham tin khac) dong bang theo, vi day la 1 thread duy
            # nhat. Gio: chay qua _ai_call_executor + future.result(timeout=...)
            # de CUONG CHE gioi han PHASE2_HARD_TIMEOUT_S (mac dinh 900s = 15
            # phut). Qua han -> BO CUOC CHO (khong huy duoc thread, no chay
            # ngam), danh dau tin ERROR de retry vong sau, rồi TIEP TUC ngay
            # sang tin ke tiep trong batch/RSS — khong con dung ca vong lap.
            #
            # cached_gather: neu tin nay tung bi treo o Buoc 2 (cham diem) lan
            # truoc nhung Buoc 1 (gom du lieu) da xong, dung lai noi dung do —
            # khoi phai search lai tu dau.
            _cached_gather = db[i].get('_cached_gather')
            # [503-CACHE] _cached_gather da duoc lay tu PRE-BATCH PULL o tren.
            # Neu khong co (cloud chua sync xong khi PC pull), se search binh thuong.
            # Khong can quick-pull rieng tung item vi PRE-BATCH PULL da lo step nay.

            _gather_sink   = {}   # [AUTO] Buoc 1 se ghi vao day NGAY khi xong,
                                  # doc duoc ngay ca khi Buoc 2 dang treo.

            raw = None
            try:
                _ai_future = _ai_call_executor.submit(
                    call_ai_priority,
                    title=title,
                    content=content,
                    fetch_mode=fetch_mode,
                    db=db,
                    current_timestamp=db[i].get('timestamp', time.time()),
                    cached_gather=_cached_gather,
                    _gather_out=_gather_sink,
                )
                raw = _ai_future.result(timeout=PHASE2_HARD_TIMEOUT_S)
            except _cf.TimeoutError:
                _gemini_elapsed = time.time() - _work_start_t
                _to_status = 'PERM_ERROR' if _processing_perm_error else 'ERROR'
                _had_gather = bool(_gather_sink.get('gathered_text'))
                print(f"[HARD-TIMEOUT] AI treo qua {PHASE2_HARD_TIMEOUT_S}s (Buoc 2) "
                      f"— BO CUOC CHO, danh dau {_to_status} de retry vong sau"
                      f"{' (DA CACHE noi dung Buoc 1)' if _had_gather else ''}: {title[:50]}")
                if _had_gather:
                    # [AUTO CACHE] Buoc 1 xong truoc khi Buoc 2 bi treo -> luu lai,
                    # lan cham sau se bo qua search, chi can goi lai Buoc 2.
                    db[i]['_cached_gather'] = _gather_sink
                if _processing_perm_error:
                    db[i].update({
                        'status':  'PERM_ERROR',
                        'retry':   0,
                        'summary': f"PERM_ERROR treo qua {PHASE2_HARD_TIMEOUT_S}s (Buoc 2) — se retry sau"
                    })
                else:
                    db[i].update({
                        'status':  'ERROR',
                        'retry':   retries + 1,
                        'summary': f"AI treo qua {PHASE2_HARD_TIMEOUT_S}s (Buoc 2) — retry sau"
                    })
                save_db(db)
                needs_save = False
                # [KHAC BIET SO VOI TRUOC] KHONG break — tiep tuc ngay sang tin
                # ke tiep trong batch (RSS/tin moi khac), dung bo cuoc ca vong.
                continue
            _gemini_elapsed = time.time() - _work_start_t

            # ── [TIMEOUT CHECK - SOFT/POST-HOC] Cham nhung van < 15 phut ─────
            # [FIX] Chi coi la timeout that su khi KHONG co ket qua (raw rong/None).
            # Neu raw da co ket qua hop le (vi du bi cham do 503 retry lien tiep
            # ben trong call_gemini_priority nhung cuoi cung van thanh cong),
            # KHONG vut bo cong suc da lam — bo qua timeout, xu ly ket qua binh thuong
            # o khoi ben duoi (van dung batch sau khi luu xong, khong lam lai tu dau).
            if _gemini_elapsed > AI_WORK_TIMEOUT and not raw:
                _to_status = 'PERM_ERROR' if _processing_perm_error else 'ERROR'
                print(f"[TIMEOUT] Gemini mat {_gemini_elapsed:.0f}s > {AI_WORK_TIMEOUT}s "
                      f"(khong co ket qua) — danh dau {_to_status} retry: {title[:50]}")
                if _processing_perm_error:
                    # PERM_ERROR timeout: giu nguyen PERM_ERROR, reset retry ve 0
                    # de vong sau co the thu lai ma khong bi escalate sai
                    db[i].update({
                        'status':  'PERM_ERROR',
                        'retry':   0,
                        'summary': f"PERM_ERROR timeout ({_gemini_elapsed:.0f}s) — se retry sau"
                    })
                else:
                    db[i].update({
                        'status':  'ERROR',
                        'retry':   retries + 1,
                        'summary': f"AI timeout ({_gemini_elapsed:.0f}s) — retry sau"
                    })
                save_db(db)
                needs_save = False
                print(f"[TIMEOUT] Dung batch de reset trang thai.")
                break
            elif _gemini_elapsed > AI_WORK_TIMEOUT and raw:
                print(f"[TIMEOUT-SKIP] Gemini mat {_gemini_elapsed:.0f}s > {AI_WORK_TIMEOUT}s "
                      f"nhung DA CO ket qua thanh cong — bo qua timeout, luu ket qua binh thuong: {title[:50]}")

            # ── XU LY KET QUA GEMINI ───────────────────────────────────────
            if raw:
                try:
                    res = json.loads(raw)
                    actual_mode       = res.pop('fetch_mode_actual', 'title_only')
                    grounded_content  = res.pop('grounded_content', '')
                    grounded_sources  = res.pop('grounded_sources', [])
                    grounded_queries  = res.pop('grounded_queries', [])

                    update_dict = {
                        'diem':       float(res['diem']),
                        'summary':    res['summary'],
                        'status':     'DONE',
                        'retry':      0,
                        'fetch_mode': actual_mode,
                    }

                    # Luu full_content = noi dung AI doc duoc qua grounding
                    if grounded_content and actual_mode in ('grounded', 'grounded_sim'):
                        # [FIX] Sanitize: strip HTML/CSS co the loc vao noi dung
                        _san = re.sub(r'<style[^>]*>.*?</style>', '', grounded_content, flags=re.DOTALL|re.IGNORECASE)
                        _san = re.sub(r'<script[^>]*>.*?</script>', '', _san, flags=re.DOTALL|re.IGNORECASE)
                        _san = re.sub(r'<[^>]+>', '', _san).strip()
                        if len(_san) >= 50 or len(grounded_content) <= 50:
                            if _san != grounded_content:
                                print(f"[SANITIZE] Strip HTML/CSS: {len(grounded_content)} -> {len(_san)} chars")
                            grounded_content = _san
                        char_count = len(grounded_content)
                        if char_count <= MAX_CONTENT_CHARS:
                            final_content = grounded_content
                            print(f"[SAVE] full_content luu thang: {char_count} chars | mode={actual_mode}")
                        else:
                            # Compress — AI van dang lam viec, cho den khi xong
                            print(f"[COMPRESS] Noi dung qua dai ({char_count} chars)"
                                  f" — AI tiep tuc compress, M5 lock se doi...")
                            _compress_key, _compress_idx = key_manager.acquire_next()

                            # ── Cap nhat trang thai cho file truoc khi compress ──
                            db[i]['summary'] = f"AI compress noi dung ({char_count} chars)..."
                            save_db(db)

                            final_content = _compress_content_via_gemini(
                                grounded_content, title, _compress_key
                            )
                            _total_elapsed = time.time() - _work_start_t
                            print(f"[SAVE] full_content sau compress: {char_count} -> "
                                  f"{len(final_content)} chars | tong={_total_elapsed:.0f}s")

                            # ── [TIMEOUT CHECK] Sau compress ─────────────────────
                            # [FIX] Chi timeout that su khi compress KHONG cho ra noi
                            # dung (final_content rong/None). Neu da co final_content
                            # (compress thanh cong, du cham), bo qua timeout va luu
                            # ket qua binh thuong — tranh mat cong da cham + compress.
                            if _total_elapsed > AI_WORK_TIMEOUT and not final_content:
                                _to_status2 = 'PERM_ERROR' if _processing_perm_error else 'ERROR'
                                print(f"[TIMEOUT] Tong thoi gian xu ly {_total_elapsed:.0f}s > "
                                      f"{AI_WORK_TIMEOUT}s sau compress (khong co ket qua) — {_to_status2} retry: {title[:50]}")
                                if _processing_perm_error:
                                    db[i].update({
                                        'status':  'PERM_ERROR',
                                        'retry':   0,
                                        'summary': f"PERM_ERROR timeout sau compress ({_total_elapsed:.0f}s)"
                                    })
                                else:
                                    db[i].update({
                                        'status':  'ERROR',
                                        'retry':   retries + 1,
                                        'summary': f"AI timeout sau compress ({_total_elapsed:.0f}s) — retry sau"
                                    })
                                save_db(db)
                                needs_save = False
                                print(f"[TIMEOUT] Dung batch de reset.")
                                break
                            elif _total_elapsed > AI_WORK_TIMEOUT and final_content:
                                print(f"[TIMEOUT-SKIP] Tong thoi gian {_total_elapsed:.0f}s > "
                                      f"{AI_WORK_TIMEOUT}s nhung DA CO ket qua compress — bo qua timeout: {title[:50]}")

                        # [CLOUD BANDWIDTH SAVE] Tren Render: chi luu tom tat ngan
                        # (toi da CLOUD_CONTENT_MAX_CHARS) thay vi full content de
                        # tiet kiem bang thong GitLab upload. PC luu full content.
                        if IS_CLOUD and final_content and len(final_content) > CLOUD_CONTENT_MAX_CHARS:
                            # Truncate + cat tai ranh tu (tranh cat giua tu)
                            _saved = final_content[:CLOUD_CONTENT_MAX_CHARS].rsplit(' ', 1)[0] + '...'
                            print(f"[CLOUD-SAVE] Truncate content: {len(final_content)} -> {len(_saved)} chars (max={CLOUD_CONTENT_MAX_CHARS})")
                            update_dict['full_content']       = _saved
                            update_dict['_content_truncated'] = True   # Flag: PC co the upgrade neu can
                            update_dict['_content_full_len']  = len(final_content)  # Luu do dai goc
                        else:
                            update_dict['full_content']       = final_content
                            update_dict['_content_truncated'] = False  # Ro rang: khong truncate
                    else:
                        # grounded_content rong: AI khong tim thay bai hoac title_only
                        # full_content de trong — khong ghi de placeholder title cu
                        print(f"[SAVE] grounded_content rong (mode={actual_mode}) "
                              f"— khong co noi dung de luu, giu title placeholder")

                    if grounded_sources:
                        update_dict['grounded_sources'] = grounded_sources
                    if grounded_queries:
                        update_dict['grounded_queries'] = grounded_queries

                    # ── LUU KET QUA HOAN CHINH ───────────────────────────────
                    db[i].update(update_dict)
                    # [AUTO CACHE CLEANUP] Tin da cham xong (DONE) — xoa noi
                    # dung Buoc 1 da cache tu lan treo truoc (neu co), khong
                    # can giu nua, tranh DB phinh to voi du lieu khong dung den.
                    db[i].pop('_cached_gather', None)
                    save_db(db)
                    needs_save = False
                    _ok_label = "PERM-ERR-OK" if _processing_perm_error else "OK"
                    print(f"[{_ok_label}] [{idx+1}/{batch_size}] diem={res['diem']} "
                          f"mode={actual_mode} elapsed={_gemini_elapsed:.0f}s | {title[:50]}")
                    # [CRON] Dem so tin da cham thanh cong
                    if IS_CRON_MODE:
                        _cron_items_done[0] += 1
                        print(f"[CRON] Tin DONE: {_cron_items_done[0]}/{CRON_MAX_ITEMS}")

                except Exception as e:
                    import traceback
                    print(f"[SCORE] Loi parse ket qua: {e}")
                    print(traceback.format_exc())
                    if _processing_perm_error:
                        # PERM_ERROR parse fail: giu nguyen PERM_ERROR, reset retry ve 0
                        db[i].update({
                            'status':  'PERM_ERROR',
                            'retry':   0,
                            'summary': f"PERM_ERROR parse JSON loi — se retry sau"
                        })
                    else:
                        db[i].update({
                            'status':  'ERROR',
                            'retry':   retries + 1,
                            'summary': f"Loi parse JSON (Retry {retries + 1})"
                        })
                    save_db(db)
                    needs_save = False
            else:
                # Gemini khong tra ve ket qua (503/server busy hoac loi khac).
                # [IS_CLOUD 503 HANDOFF] Neu cloud thoat som do 503 streak=1:
                # - Reset ve WAITING (retry=0) de PC nhan tin nay o vong ke tiep.
                # - Cache Phase 1 data (_cached_gather) de PC khong search lai.
                # - Sync DB len GitLab NGAY de PC thay duoc tin WAITING.
                _is_503_handoff = _gather_sink.get('is_503_handoff', False)
                if IS_CLOUD and _is_503_handoff:
                    db[i].update({
                        'status':  'WAITING',
                        'retry':   0,
                        'summary': 'Cloud 503 — cho PC xu ly',
                    })
                    # Luu Phase 1 (gathered_text) de PC tai su dung, bo qua search
                    _phase1_cache = {k: v for k, v in _gather_sink.items()
                                     if k != 'is_503_handoff'}
                    if _phase1_cache.get('gathered_text'):
                        db[i]['_cached_gather'] = _phase1_cache
                    save_db(db)
                    # Sync GitLab NGAY — dam bao PC thay tin WAITING truoc khi cloud idle
                    try:
                        gitlab_sync_db(db, force=True)  # force: 503-handoff, phai sync ngay
                    except Exception as _503_sync_err:
                        print(f"[503-HANDOFF] Loi sync GitLab: {_503_sync_err}")
                    print(f"[503-HANDOFF] Reset WAITING + cache Phase1 "
                          f"({len(_phase1_cache.get('gathered_text',''))}c) "
                          f"+ sync GitLab: {title[:50]}")
                    needs_save = False
                # [FIX] Neu dang xu ly PERM_ERROR: giu nguyen PERM_ERROR, reset retry=0
                elif _processing_perm_error:
                    db[i].update({
                        'status':  'PERM_ERROR',
                        'retry':   0,
                        'summary': f"PERM_ERROR Gemini loi — se retry sau (503/server busy)"
                    })
                    print(f"[PERM-ERR] Gemini loi khi retry PERM_ERROR "
                          f"[{idx+1}/{len(_perm_error_queue)}] — giu PERM_ERROR, thu lai sau")
                    save_db(db)
                    needs_save = False
                else:
                    db[i].update({
                        'status':  'ERROR',
                        'retry':   retries + 1,
                        'summary': f"Gemini loi (Retry {retries + 1})"
                    })
                    save_db(db)
                    needs_save = False

            # [INTER-ITEM PAUSE] Nghỉ ngắn 3-5s giữa các tin để tránh burst RPM/TPM.
            # Chỉ pause khi còn tin tiếp theo trong batch (không pause sau tin cuối).
            if idx < len(_active_queue[:batch_size]) - 1:
                _pause = random.uniform(3.0, 5.0)
                print(f"[PAUSE] Nghi {_pause:.1f}s giua cac tin (tranh burst RPM/TPM)...")
                _interruptible_sleep(_pause)

            # ── [GATE 3] Kiem tra tin moi SAU MOI TIN PERM_ERROR ──────────
            # Sau khi cham xong 1 tin PERM_ERROR va da luu ket qua:
            # kiem tra lan cuoi co tin WAITING/ERROR moi khong.
            # Neu co -> thoat, vong ke tiep uu tien tin moi.
            if _processing_perm_error:
                _fresh_after = [
                    n for n in db
                    if n.get('status') in ['WAITING', 'ERROR'] and n.get('retry', 0) < 3
                ]
                if _fresh_after:
                    print(f"[PERM-ERR] Sau khi cham xong tin PERM_ERROR [{idx+1}]: "
                          f"phat hien {len(_fresh_after)} tin moi — chuyen sang tin moi")
                    save_db(db)
                    break

        # [AUTO - CROSS-INSTANCE CLAIM] Batch da xu ly xong.
        # [FIX RACE] KHONG xoa (pop) claim sau khi score xong.
        # Neu pop ngay, PC thay claim rong -> item van WAITING trong local DB -> PC score lai -> ghi de.
        # Fix: UPDATE claim voi ts moi (= now) + done=True.
        # Claim song them ~17 phut (PROCESSING_CLAIM_STALE_S = PHASE2_HARD_TIMEOUT_S+120).
        # Trong thoi gian do, PC se thay claim van 'tuoi' cua instance khac -> skip.
        # Sau khi PC sync GitLab va thay item DONE, claim tu het han (stale) -> OK.
        if _batch_titles:
            try:
                _claims_now = pull_processing_claims()
                for _t in _batch_titles:
                    # Update: lam moi ts de claim tiep tuc 'tuoi' them STALE_S giay
                    _claims_now[_t] = {
                        "by":   BOT_ENV,
                        "ts":   time.time(),
                        "done": True,   # da cham xong, chu khong phai dang xu ly
                    }
                push_processing_claims(_claims_now)
                print(f"[CLAIM] Refresh claim (done=True) cho {len(_batch_titles)} tin "
                      f"— giu song {PROCESSING_CLAIM_STALE_S}s tranh PC re-score")
            except Exception as _release_err:
                print(f"[CLAIM] Loi refresh claim (khong chan xu ly, se tu het han sau "
                      f"{PROCESSING_CLAIM_STALE_S}s): {_release_err}")

        if needs_save:
            save_db(db)

        current_task = "GUARDIAN ACTIVE"

        # --- [DB AUTO-CLEANUP v2] Don tin KHONG PHAI HOM NAY (VN timezone) dinh ky ---
        # Self-healing: moi Exception ben trong _cleanup_old_news da duoc xu ly noi bo.
        # Lop ngoay nay chi xu ly loi SAVE va loi hoàn toan bat ngo (paranoia guard).
        try:
            global _last_db_cleanup
            _cleanup_elapsed = time.time() - _last_db_cleanup
            if _cleanup_elapsed >= _DB_CLEANUP_INTERVAL:
                # Dat TRUOC khi goi: neu cleanup crash, van doi du _DB_CLEANUP_INTERVAL
                # truoc khi thu lai, tranh busy-loop loi lien tuc.
                _last_db_cleanup = time.time()
                _db_before = len(db)
                db, _dropped = _cleanup_old_news(db)
                if _dropped > 0:
                    _save_ok = save_db(db)
                    if _save_ok:
                        print(f"[CLEANUP] Luu DB OK sau khi don {_dropped} entry "
                              f"({_db_before} -> {len(db)} tin)")
                    else:
                        # save_db that bai — reload lai tu disk de tranh mat du lieu
                        print(f"[CLEANUP] CANH BAO: save_db that bai sau cleanup "
                              f"— reload DB tu disk de phuc hoi")
                        try:
                            with open(DB_FILE, 'r', encoding='utf-8') as _f:
                                _disk_db = json.load(_f)
                            if isinstance(_disk_db, list) and len(_disk_db) > 0:
                                db = _disk_db
                                print(f"[CLEANUP] Reload tu disk OK: {len(db)} tin")
                            else:
                                print(f"[CLEANUP] Disk DB rong/loi — giu DB trong RAM")
                        except Exception as _reload_err:
                            print(f"[CLEANUP] Reload disk that bai: {_reload_err} "
                                  f"— giu DB trong RAM, tiep tuc chay")
            else:
                _next_cleanup = _DB_CLEANUP_INTERVAL - _cleanup_elapsed
                _next_ts      = time.time() + _next_cleanup
                _next_vn_str  = datetime.fromtimestamp(_next_ts, tz=_VN_TZ).strftime('%H:%M:%S')
                print(f"[CLEANUP] Skip — cleanup ke tiep luc ~{_next_vn_str} VN "
                      f"(con {_next_cleanup:.0f}s)")
        except Exception as _cl_err:
            # Paranoia guard: xu ly loi hoan toan bat ngo ngoai _cleanup_old_news
            import traceback as _cl_tb
            print(f"[CLEANUP] LOI NGOAI DU KIEN: {_cl_err}")
            print(_cl_tb.format_exc())
            print(f"[CLEANUP] SELF-HEAL: giu nguyen DB ({len(db)} tin), tiep tuc chay")

        # --- [GITLAB SYNC] Luu DB len GitLab sau moi vong xu ly ---
        try:
            gitlab_sync_db(db)  # Read-Merge-Write: giu DONE cua ca cloud lan PC
            # [IS_CLOUD WIPE] Sau khi DB da upload xong -> xoa claims.
            # Tin hieu cho PC: "claims rong = tao vua xong, hay pull GitLab di".
            # PC se thay claims rong -> pull ngay -> thay item DONE -> khong re-score.
            if IS_CLOUD:
                try:
                    push_processing_claims({})
                except Exception:
                    pass  # Loi nho, khong can bao cao
        except Exception as _gl_err:
            print(f"[GITLAB] Loi sync: {_gl_err}")

        # --- [PC PERIODIC PULL] PC keo DB moi tu GitLab moi 2 phut ---
        # Dam bao PC thay items da duoc cloud cham (DONE) — tranh re-score
        # sau khi claim het han (PROCESSING_CLAIM_STALE_S = ~17 phut).
        # Merge logic: DONE > ERROR > WAITING — an toan, khong mat tin local.
        if not IS_CLOUD and GITLAB_TOKEN:
            _now_pull = time.time()
            if _now_pull - _last_pc_pull_ts >= PC_PULL_INTERVAL:
                try:
                    _db_before_pull = len(db)
                    db = gitlab_pull_db(db, _now_pull)
                    _last_pc_pull_ts = _now_pull
                    # [RPD PC SYNC] Dong thoi voi DB pull: sync RPD tu GitLab
                    # (bao gom ca counts cua cloud neu cloud dang cham song song).
                    try:
                        _rpd_sync_all_from_gitlab()
                    except Exception:
                        pass
                    _done_gained = sum(
                        1 for n in db
                        if n.get('status') == 'DONE'
                    ) - sum(
                        1 for n in db[:_db_before_pull]
                        if n.get('status') == 'DONE'
                    )
                    print(f"[PC-PULL] Sync GitLab OK: {_db_before_pull} -> {len(db)} tin")
                    save_db(db)
                except Exception as _pp_err:
                    print(f"[PC-PULL] Loi pull GitLab: {_pp_err} — giu DB local")

        # --- [CLOUD BACKUP] Ghi backup cuon chieu len GitLab (chi tren cloud) ---
        # Chi ghi sau _CLOUD_BACKUP_INTERVAL giay (mac dinh 180s = 3 phut),
        # dam bao neu cloud restart bat ngo, INIT co the keo lai ban gan nhat.
        # cloud_backup_save() tu kiem tra BOT_ENV va interval ben trong — goi vo dieu kien.
        try:
            cloud_backup_save(db)
        except Exception as _rbak_err:
            print(f"[CLOUD-BACKUP] Loi save: {_rbak_err}")

        # --- [PC HEARTBEAT] Gui tin hieu PC dang chay len GitLab ---
        try:
            send_pc_heartbeat()
        except Exception as _hb_err:
            print(f"[HEARTBEAT] Loi: {_hb_err}")

        # --- [CLOUD PERIODIC CHECK] Cloud kiem tra PC heartbeat dinh ky ---
        # [FIX] Goi TRUOC display() de _pc_alive_cache duoc cap nhat truoc khi in.
        # Dam bao display() biet dung trang thai PC -> an tin khi cloud idle.
        # [FIX BUG 2] Goi truoc va sau sleep de cloud phat hien PC bat/tat kip thoi.
        try:
            periodic_cloud_check()
        except SystemExit:
            raise
        except Exception as _pc_err:
            print(f"[CLOUD-CHECK] Loi: {_pc_err}")

        display(db)

        # [SNAPSHOT] Luu trang thai bot + _cleaned_titles moi vong lap.
        # StateSnapshotter tu throttle ben trong (chi ghi khi da qua INTERVAL_S=300s).
        # Dam bao neu crash + GitLab loi dong thoi, blacklist van con trong /tmp snapshot.
        try:
            self_heal.snapshotter.save({
                'api_calls':     api_calls,
                'total_scraped': total_scraped,
                'session_elite': session_elite,
            })
        except Exception:
            pass

        # [RPD-SYNC] Upload trang thai RPD cuoi moi vong lap — khong phu thuoc vao
        # viec co tin nao duoc cham thanh cong hay khong.
        # Dam bao instance cloud/PC luon doc duoc day_count chinh xac, kha
        # quan trong khi mot instance idle nhieu vong (khong co tin moi) nhung
        # van can biet count cua instance kia de tranh goi du RPD.
        try:
            rpd_save_current()          # model chinh
            rpd_save_current("lite")    # [MODEL DU PHONG] model du phong
        except Exception:
            pass

        # ── [SLEEP] Ngu giua cac vong quet ──────────────────────────────────
        # PC: 15s / Cloud: 30s / CRON: skip (thoat ngay sau moi vong)
        if IS_CRON_MODE:
            # [CRON] Kiem tra exit sau moi vong xu ly (khong ngu giua cac vong)
            if _cron_should_exit():
                break
            if batch_size == 0:
                print("[CRON] Khong con tin can cham (queue trong / pause) — thoat cron run ngay.", flush=True)
                break
            # Ngu ngan de tranh busy-loop khi chua du tin
            _interruptible_sleep(5)
        else:
            _loop_sleep = 15 if not IS_CLOUD else 30
            print(f"[SLEEP] Ngu {_loop_sleep}s truoc vong quet tiep theo...")
            _interruptible_sleep(_loop_sleep)

        # [FIX BUG 2] Check lan 2 SAU KHI THUC DAY — phat hien PC bat len trong luc ngu
        try:
            periodic_cloud_check()
        except SystemExit:
            raise
        except Exception as _pc_err2:
            print(f"[CLOUD-CHECK] Loi sau sleep: {_pc_err2}")

    # ── [CRON FINAL SYNC] Dong bo du lieu truoc khi cron run ket thuc ────────
    if IS_CRON_MODE:
        print("[CRON] *** HOAN THANH CRON RUN — dang dong bo du lieu... ***", flush=True)
        try:
            gitlab_sync_db(db, force=True)
            print("[CRON] DB sync OK", flush=True)
        except Exception as _cron_db_err:
            print(f"[CRON] DB sync loi: {_cron_db_err}")
        try:
            rpd_save_current()          # model chinh
            rpd_save_current('lite')    # model du phong
            print("[CRON] RPD save OK", flush=True)
        except Exception as _cron_rpd_err:
            print(f"[CRON] RPD save loi: {_cron_rpd_err}")
        try:
            cloud_backup_save(db)
            print("[CRON] Cloud backup OK", flush=True)
        except Exception as _cron_bk_err:
            print(f"[CRON] Cloud backup loi: {_cron_bk_err}")
        _cron_total = time.time() - _cron_run_start
        print(f"[CRON] *** CRON RUN KET THUC: {_cron_items_done[0]} tin "
              f"| {_cron_total:.0f}s ***", flush=True)
        return   # main() ket thuc — _immortal_run() se thoat (khong loop lai)


def _immortal_run():
    """
    ╔══════════════════════════════════════════════════════════════════╗
    ║          [IMMORTAL WRAPPER] — Co che bat tu toan dien            ║
    ╠══════════════════════════════════════════════════════════════════╣
    ║  Hoat dong tren CA PC lan cloud. Giu nguyen moi logic hien co. ║
    ║                                                                  ║
    ║  Chien luoc:                                                     ║
    ║  - main() crash bat cu ly do nao -> bat, log, cho, chay lai      ║
    ║  - Exponential backoff: 10s -> 20s -> 40s ... cap tai 300s       ║
    ║  - Anti crash-loop: max MAX_CRASHES_IN_WINDOW lan trong          ║
    ║    CRASH_WINDOW_S giay -> dung han, tranh OOM / ban bai key      ║
    ║  - KeyboardInterrupt / SystemExit(0) -> thoat sach khong restart ║
    ║  - SystemExit(khac 0) -> coi la crash, restart lai               ║
    ║  - Ghi timestamp + ly do moi lan crash vao log de debug          ║
    ╚══════════════════════════════════════════════════════════════════╝
    """
    import datetime as _dt

    # ── Tham so chong crash-loop ─────────────────────────────────────
    MAX_CRASHES_IN_WINDOW = 10          # Max crash truoc khi tu bo
    CRASH_WINDOW_S        = 600         # Cua so tinh crash: 10 phut
    BASE_RESTART_DELAY_S  = 10          # Delay dau tien sau crash
    MAX_RESTART_DELAY_S   = 300         # Cap toi da: 5 phut
    FAST_CRASH_THRESHOLD_S = 30         # Crash trong < 30s = "crash nhanh"
    # Neu FAST_CRASH lien tiep: tang delay nhanh hon
    FAST_CRASH_MAX        = 3           # Sau 3 fast-crash lien tiep: delay max

    _crash_times   = []                 # Danh sach timestamp moi lan crash
    _restart_delay = BASE_RESTART_DELAY_S
    _fast_crash_streak = 0              # So lan fast-crash lien tiep
    _total_crashes = 0

    _bot_env = BOT_ENV
    print(f"\n{'='*65}", flush=True)
    print(f"[IMMORTAL] Bot bat tu khoi dong — env={_bot_env}", flush=True)
    print(f"[IMMORTAL] Anti crash-loop: max {MAX_CRASHES_IN_WINDOW} crash/{CRASH_WINDOW_S}s", flush=True)
    print(f"[IMMORTAL] Restart delay: {BASE_RESTART_DELAY_S}s .. {MAX_RESTART_DELAY_S}s (exponential)", flush=True)
    print(f"{'='*65}\n", flush=True)

    while True:
        _start_ts = time.time()
        _start_str = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[IMMORTAL] >>> Khoi chay main() luc {_start_str} "
              f"(crash truoc do: {_total_crashes}) <<<", flush=True)

        try:
            main()
            # main() thoat binh thuong (chi xay ra trong TEST_MODE hoac shutdown chu dong)
            # [CRON] IS_CRON_MODE: main() return sau 1 cron run — khong restart
            if IS_CRON_MODE:
                print(f"[IMMORTAL] IS_CRON_MODE — cron run xong, thoat process.", flush=True)
                return   # Thoat han, KHONG chay lai
            print(f"[IMMORTAL] main() ket thuc binh thuong — bot thoat.", flush=True)
            break   # Thoat vong lap bat tu

        except KeyboardInterrupt:
            # Nguoi dung bam Ctrl+C — thoat sach, KHONG restart
            print(f"\n[IMMORTAL] KeyboardInterrupt — dang tat bot (khong restart)...", flush=True)
            break

        except SystemExit as _se:
            _code = _se.code
            if _code in (0, None):
                # Exit(0): shutdown chu dong (vd: cloud stop service)
                print(f"[IMMORTAL] SystemExit(0) — thoat sach theo lenh.", flush=True)
                break
            else:
                # Exit(khac 0): co the la loi nghiem trong — van restart
                _elapsed = time.time() - _start_ts
                _total_crashes += 1
                print(f"[IMMORTAL] SystemExit({_code}) sau {_elapsed:.0f}s "
                      f"— treat as crash, restart...", flush=True)
                # Fallthrough xuong xu ly crash ben duoi
                _do_crash_restart = True

        except Exception as _crash_exc:
            _elapsed = time.time() - _start_ts
            _total_crashes += 1
            _now_str = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _exc_name = type(_crash_exc).__name__

            # ── Log crash ro rang ────────────────────────────────────
            print(f"\n{'!'*65}", flush=True)
            print(f"[IMMORTAL] !!! CRASH #{_total_crashes} luc {_now_str} "
                  f"sau {_elapsed:.0f}s chay !!!", flush=True)
            print(f"[IMMORTAL] Loi: {_exc_name}: {str(_crash_exc)[:200]}", flush=True)
            try:
                import traceback as _tb
                _tb.print_exc()
            except Exception:
                pass
            print(f"{'!'*65}\n", flush=True)

            _do_crash_restart = True

        else:
            _do_crash_restart = False

        # ── Xu ly crash-loop va restart ──────────────────────────────
        if not _do_crash_restart:
            break   # thoat sach

        # Dọn sach resources truoc khi restart
        try:
            _quit_selenium_driver()
        except Exception:
            pass

        # Kiem tra crash-loop: xoa entry cu qua CRASH_WINDOW_S
        _now_ts = time.time()
        _crash_times.append(_now_ts)
        _crash_times = [t for t in _crash_times if t >= _now_ts - CRASH_WINDOW_S]

        if len(_crash_times) >= MAX_CRASHES_IN_WINDOW:
            # Crash qua nhieu lan trong cua so thoi gian — dung lai
            print(f"[IMMORTAL] !!! CRASH-LOOP PHAT HIEN !!!", flush=True)
            print(f"[IMMORTAL] Da crash {len(_crash_times)} lan trong {CRASH_WINDOW_S}s.", flush=True)
            print(f"[IMMORTAL] DUNG restart de tranh OOM / bi ban API key.", flush=True)
            print(f"[IMMORTAL] Vui long kiem tra log va fix bug truoc khi chay lai.", flush=True)
            break

        # ── Tinh restart delay theo toc do crash ─────────────────────
        _elapsed = time.time() - _start_ts
        if _elapsed < FAST_CRASH_THRESHOLD_S:
            # Crash nhanh: tang delay nhanh de tranh spin
            _fast_crash_streak += 1
            if _fast_crash_streak >= FAST_CRASH_MAX:
                _restart_delay = MAX_RESTART_DELAY_S
                print(f"[IMMORTAL] {_fast_crash_streak} fast-crash lien tiep "
                      f"— delay toi da {MAX_RESTART_DELAY_S}s", flush=True)
            else:
                _restart_delay = min(_restart_delay * 3, MAX_RESTART_DELAY_S)
        else:
            # Crash sau khi chay duoc mot luc — reset streak, backoff nhe
            _fast_crash_streak = 0
            _restart_delay = min(_restart_delay * 2, MAX_RESTART_DELAY_S)

        # Tren cloud: delay ngan hon (alwaysdata da co restart rieng, chu yeu tranh spam log)
        _effective_delay = _restart_delay if _bot_env == 'PC' else min(_restart_delay, 60)

        print(f"[IMMORTAL] Restart sau {_effective_delay}s "
              f"(crash #{_total_crashes}, streak={_fast_crash_streak}, "
              f"trong_window={len(_crash_times)}/{MAX_CRASHES_IN_WINDOW})...", flush=True)

        # Interruptible sleep: Ctrl+C van thoat duoc trong luc cho
        try:
            time.sleep(_effective_delay)
        except KeyboardInterrupt:
            print(f"[IMMORTAL] KeyboardInterrupt trong khi cho restart — thoat.", flush=True)
            break

        # Reset delay ve base sau khi nghi du
        _restart_delay = BASE_RESTART_DELAY_S

        # Reset global shutdown flag neu co (tranh bot tu tu sau restart)
        global _shutdown_requested
        try:
            _shutdown_requested = False
        except Exception:
            pass


if __name__ == "__main__":
    try:
        _immortal_run()
    except KeyboardInterrupt:
        print("[MAIN] Ctrl+C — thoat.", flush=True)
    finally:
        # Cleanup lan cuoi — dam bao chay du cho du thoat bang cach nao
        try:
            _quit_selenium_driver()
        except Exception:
            pass
        try:
            on_pc_shutdown()   # _shutdown_done flag dam bao chi chay 1 lan
        except Exception:
            pass
        print("[MAIN] Bot da thoat hoan toan.", flush=True)
